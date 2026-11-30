"""Accepted-time and network checks for the native tap changer."""

import csv
import json
import math

import numpy as np
import pytest

from power_machine.dynamics.events import Event
from power_machine.dynamics.oltc import DEFAULTS, TapTimer
from power_machine.dynamics.standard_rms import NativeRMSRunner
from power_machine.lf_controls import execute_request


def timer(**overrides):
    return TapTimer(1.0, {**DEFAULTS, "deadband_pu": .01, "t1_s": 2.0,
                         "t2_s": .75, **overrides})


def test_definite_clock_repeats_and_resets_on_band_or_reversal():
    clock = timer()
    clock.observe(0., 1., 1.)
    assert clock.deadline() is None
    clock.observe(1., .95, .95)
    assert clock.deadline() == 3.
    clock.observe(2., .96, .96)
    assert not clock.ready(2.)
    clock.observe(3., .96, .96)
    assert clock.ready(3.)
    clock.finish(moved=True)
    clock.observe(3., .97, .97)
    assert clock.deadline() == 3.75
    clock.observe(3.5, 1.005, 1.005)
    assert clock.deadline() is None and clock.elapsed_s == 0.
    clock.observe(4., .98, .98)
    assert clock.deadline() == 6.
    clock.observe(4.5, 1.05, 1.05)
    assert clock.deadline() == 6.5


def test_inverse_clock_accumulates_error_then_starts_mechanical_delay():
    clock = timer(delay="inverse", mechanical_s=.3, block_below_pu=.7)
    clock.observe(0., .98, .98)
    assert clock.deadline() == pytest.approx(1.)
    clock.observe(.5, .96, .96)
    # Half the initial requirement is accumulated at 2 DB, then 4 DB.
    assert clock.deadline() == pytest.approx(.75)
    clock.observe(.75, .96, .96)
    assert not clock.ready(.75)
    assert clock.deadline() == pytest.approx(1.05)
    clock.observe(.9, .6, .6)
    assert clock.status == "low_voltage_block" and clock.deadline() is None
    clock.observe(1., .96, .96)
    assert clock.deadline() == pytest.approx(1.5)
    clock.observe(1.5, .96, .96)
    assert not clock.ready(1.5)
    clock.observe(1.8, .96, .96)
    assert clock.ready(1.8)
    clock.finish(moved=True)
    clock.observe(1.8, .97, .97)
    assert clock.deadline() == pytest.approx(2.55)


def test_voltage_filter_preserves_state_on_jump():
    clock = timer(filter_s=.5)
    clock.observe(1., 1., 1.)
    clock.observe(1., .8, .8)
    assert clock.voltage_pu == 1.0
    clock.observe(1.5, .8, .8)
    assert clock.voltage_pu == pytest.approx(.8 + .2 / math.e)
    assert clock.deadline() == pytest.approx(3.5)


def network_model(*, side=0, three=False, automatic=1, target=1.0):
    buses = [dict(id=bid, name=bid, path=bid, un_kv=110.) for bid in ("H", "L")]
    model = {
        "meta": {"s_base_mva": 100., "f_nom_hz": 50.},
        "buses": buses, "branches": [], "branches3": [],
        "gens": [dict(id="grid", path="grid", name="grid", bus="H", ref=True, mode="constv",
                      class_="ElmXnet", v_set_pu=1.,
                      params=dict(bustp="SL", phiini=0., snss=10000., rntxn=0., tag=200., cmax=1.1),
                      units={"snss": "MVA", "phiini": "deg", "tag": "s"})],
        "loads": [dict(id="load", path="load", name="load", bus="L",
                       params=dict(plini=15., qlini=4., scale0=1.))],
        "switches": [], "shunts": [],
        "native_controls": {"$oltc": {"defaults": {"t1_s": .39, "t2_s": .26}}},
    }
    model["gens"][0]["class"] = model["gens"][0].pop("class_")
    model["loads"][0]["class"] = "ElmLod"
    branch = {"id": "T", "name": "T", "path": "T", "controlled_bus_id": "L",
              "params": {"ntrcn": automatic, "usetp": target}}
    if not three:
        branch.update({"class": "ElmTr2", "bus_from": "H", "bus_to": "L"})
        branch["params"]["nntap"] = 0
        branch["type_params"] = dict(strn=100., utrn_h=110., utrn_l=110., uktr=18.,
            pcutr=0., curmg=0., pfe=0., nt2ag=0, tap_side=side, phitr=0.,
            nntap0=0, ntpmn=-3, ntpmx=3, dutap=2.)
        model["branches"].append(branch)
    else:
        buses.append(dict(id="M", name="M", path="M", un_kv=110.))
        branch.update({"class": "ElmTr3", "bus_hv": "H", "bus_mv": "M", "bus_lv": "L"})
        branch["params"]["n3tap_l"] = 0
        tp = {"n3tp0_l": 0, "n3tmn_l": -3, "n3tmx_l": 3, "du3tp_l": 2.,
              "curm3": 0., "pfe": 0.}
        for winding in "hml":
            for field, value in (("strn3_", 100.), ("utrn3_", 110.), ("uktr3_", 18.),
                                 ("pcut3_", 0.), ("nt3ag_", 0)):
                tp[field+winding] = value
        branch["type_params"] = tp
        model["branches3"].append(branch)
    return model, branch


def run_case(tmp_path, model, *, events=(), end_s=1.6, step_s=.16):
    path = tmp_path / "model.json"
    path.write_text(json.dumps(model), encoding="utf-8")
    rms = NativeRMSRunner(path, events=events, dt_s=step_s)
    report = rms.run(end_s=end_s, output=tmp_path / "rms", output_every=7)
    assert report["completed"], report["failure"]
    assert json.loads(path.read_text(encoding="utf-8")) == model
    with (tmp_path / "rms/signals.csv").open(newline="", encoding="utf-8") as stream:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(stream)]
    return rms, report, rows


@pytest.mark.parametrize("side,three,sign", [(0, False, -1), (1, False, 1), (0, True, 1)])
def test_voltage_step_tap_times_limits_and_jump_sides(tmp_path, side, three, sign):
    model, branch = network_model(side=side, three=three)
    event = Event(.13, "load_step", "load", (0., 2500.))
    rms, report, rows = run_case(tmp_path, model, events=[event])
    moves = report["oltc"]["moves"]
    assert [m["time_s"] for m in moves] == pytest.approx([.52, .78, 1.04], abs=1e-12)
    assert [m["to_position"] for m in moves] == [sign, 2*sign, 3*sign]
    assert all(m["max_state_jump"] == 0 and m["max_algebraic_residual_pu"] < 1e-8 for m in moves)
    assert all(m["voltage_after_pu"] > m["voltage_before_pu"] for m in moves)
    assert report["oltc"]["controls"][0]["position"] == 3*sign
    assert any(d["code"] == "oltc_no_admissible_step" for d in report["oltc"]["diagnostics"])
    discontinuities = [e for e in report["discontinuities"] if "events" in e]
    assert len(discontinuities) == 3
    for event, move in zip(discontinuities, moves):
        before, after = (rows[event[key]] for key in ("before_index", "after_index"))
        assert before["time|b:tnow|s"] == after["time|b:tnow|s"] == move["time_s"]
        assert before["T|s:tap_timer|s"] == pytest.approx(.39 if move is moves[0] else .26)
        assert after["T|s:tap_timer|s"] == 0.
        assert before["T|s:tap_position|1"] == move["from_position"]
        assert after["T|s:tap_position|1"] == move["to_position"]
        assert after["T|s:tap_ratio|1"] == move["ratio"]
        assert after["T|s:tap_voltage|p.u."] == pytest.approx(move["voltage_after_pu"])
    assert rms.oltc.controls[0].position == 3*sign
    assert branch["params"][moves[0]["channel"]] == 0
    assert np.isfinite(rms.network.ybus).all()


@pytest.mark.parametrize("flag,enabled,block", [(0, True, 0.), (1, False, 0.), (1, True, .9)])
def test_inactive_and_low_voltage_hold_position(tmp_path, flag, enabled, block):
    model, _ = network_model(automatic=flag)
    profile = model["native_controls"]["$oltc"]
    profile.update(enabled=enabled)
    profile["defaults"]["block_below_pu"] = block
    _, report, rows = run_case(tmp_path, model, events=[Event(.13, "load_step", "load", (0., 2500.))])
    assert report["oltc"]["moves"] == []
    if block:
        assert report["oltc"]["controls"][0]["status"] == "low_voltage_block"
        assert rows[-1]["T|s:tap_position|1"] == 0
    else:
        assert report["oltc"]["controls"] == []


def test_recovery_at_deadline_cancels_then_restarts_initial_delay(tmp_path):
    model, _ = network_model()
    events = [Event(.13, "load_step", "load", (0., 2500.)),
              Event(.52, "load_step", "load", (0., -2500.)),
              Event(.66, "load_step", "load", (0., 2500.))]
    _, report, _ = run_case(tmp_path, model, events=events)
    assert report["oltc"]["moves"][0]["time_s"] == pytest.approx(1.05)


def test_final_position_matches_lf_control(tmp_path):
    model, _ = network_model(target=1.032)
    _, report, _ = run_case(tmp_path, model)
    c, = report["oltc"]["controls"]
    lf = execute_request({"module": "lf_controls", "snapshot": {"model": model},
        "input": {"controls": [{"key": "T:nntap", "deadband_pu": c["parameters"]["deadband_pu"]}]}})
    assert lf["payload"]["loop_converged"], lf["diagnostics"]
    assert c["position"] == lf["payload"]["controls"][0]["final"] != 0
    assert abs(c["voltage_pu"] - c["target_pu"]) <= c["parameters"]["deadband_pu"]


def test_exported_settings_precede_profile_and_explicit_override(tmp_path):
    model, branch = network_model(target=1.032)
    branch["params"].update(T1=.61, T2=.8, DB=.016)
    model["native_controls"]["T"] = {"oltc": {"model": "OLTC", "parameters": {"t2_s": .25}}}
    _, report, _ = run_case(tmp_path, model)
    c, = report["oltc"]["controls"]
    assert c["parameters"]["t1_s"] == .61 and c["parameters"]["deadband_pu"] == .016
    assert c["parameters"]["t2_s"] == .25
    assert report["oltc"]["moves"][0]["time_s"] == pytest.approx(.61)


def test_line_drop_uses_outgoing_current_on_controlled_terminal(tmp_path):
    model, branch = network_model()
    branch["params"]["usetp"] = .99
    model["native_controls"]["T"] = {"oltc": {"parameters": {"ldc_x_pu": .1}}}
    rms, report, rows = run_case(tmp_path, model, end_s=.1)
    control, = rms.oltc.controls
    voltage = rms.state.v[rms.network.index_of_bus("L")]
    current = (complex(15., 4.) / 100 / voltage).conjugate()
    assert rows[0]["T|s:tap_voltage|p.u."] == pytest.approx(abs(voltage - .1j*current))
    assert control.timer.voltage_pu < abs(voltage)
    assert report["oltc"]["moves"] == []


def test_secondary_channel_uses_other_winding(tmp_path):
    model, branch = network_model(target=1.032)
    branch["type_params"].update(itapch2=1, dutap2=2., tap_side2=1,
        nntap02=0, ntpmn2=-3, ntpmx2=3, phitr2=0.)
    branch["params"]["nntap2"] = 0
    model["native_controls"]["T"] = {"oltc": {"parameters": {"channel": "nntap2", "mechanical_s": .1}}}
    _, report, _ = run_case(tmp_path, model)
    control, = report["oltc"]["controls"]
    first = report["oltc"]["moves"][0]
    assert control["channel"] == "nntap2" and control["winding"] == "lv"
    assert first["to_position"] == 1 and first["ratio"] == 1.02
    assert first["time_s"] == pytest.approx(.49)


def test_failed_algebraic_trials_leave_original_network(tmp_path, monkeypatch):
    from power_machine.dynamics.solver import SolverConvergenceError

    model, branch = network_model(target=1.032)
    path = tmp_path / "model.json"
    path.write_text(json.dumps(model), encoding="utf-8")
    rms = NativeRMSRunner(path, dt_s=.16)
    original_ybus = rms.network.ybus.copy()
    revision = rms.network.revision
    original_solve = rms.solver.solve_algebraic

    def fail_trial(state):
        if rms.oltc.controls[0].position:
            raise SolverConvergenceError("Injected trial failure")
        return original_solve(state)

    monkeypatch.setattr(rms.solver, "solve_algebraic", fail_trial)
    report = rms.run(end_s=1.0, output=tmp_path / "rms")
    assert report["completed"]
    assert rms.network.revision == revision and np.array_equal(rms.network.ybus, original_ybus)
    assert rms.oltc.controls[0].position == branch["params"]["nntap"] == 0
    assert report["oltc"]["moves"] == []
    diagnostic, = report["oltc"]["diagnostics"]
    assert diagnostic["failed_trials"] == 2
