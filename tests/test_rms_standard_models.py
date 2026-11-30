"""Synthetic tests for the self-contained native RMS document."""

import cmath
import json
import math

import numpy as np
import pytest

import power_machine as pm
from power_machine.dynamics.converters import StaticGeneratorRMS
from power_machine.dynamics.loads import RMSLoad
from power_machine.dynamics.native_registry import standard_controller
from power_machine.dynamics.standard_rms import NativeRMSRunner
from power_machine.loadflow import run_loadflow
from power_machine.study import SimEvent, SimOptions, Simulation, StudyCase, element_index, _translate_event
from test_ctl_oltc import network_model


def test_sexs_compensated_phasor_equilibrium_and_limits():
    g = {"id": "G", "path": "G"}
    parameters = dict(K=10, ratio=.2, TB=2, TE=.1, Emin=.2, Emax=2, Xc=.3)
    avr = standard_controller(g, {"avr": {"model": "SEXS", "parameters": parameters}}, "avr")
    measured = avr.measure_voltage(1+.1j, .5-.4j)
    assert measured == pytest.approx(abs(1.12+.25j))
    x, inputs = avr.initialize({"Vt": measured, "Efd": 1.1})
    result, rates = avr.evaluate(0., x, {**inputs, "Vt": measured})
    assert result["Efd"] == 1.1
    assert rates == pytest.approx([0, 0], abs=1e-12)
    for bound, error in ((2., -1.), (.2, 1.)):
        state = avr.project_state([x[0], bound-error])
        assert state[1] == bound
        _, rate = avr.evaluate(0., state, {**inputs, "Vt": measured+error})
        assert rate[1] == 0
    with pytest.raises(ValueError, match="outside SEXS limits"):
        avr.initialize({"Vt": 1., "Efd": 3.})


def test_tgov1_incremental_droop_deadband_limits_and_base():
    g = {"id": "G", "path": "G"}
    parameters = dict(R=.05, T1=.5, T2=.5, T3=2., deadband_mhz=25., increment_limit_pu=.07)
    gov = standard_controller(g, {"governor": {"model": "TGOV1", "parameters": parameters}},
                              "governor", pgn_mw=80, sn_mva=100, f_nom_hz=50)
    x, inputs = gov.initialize({"pm": .6})
    result, rates = gov.evaluate(0, x, {**inputs, "w": 1.0004})
    assert result["pm"] == .6
    assert rates == pytest.approx([0., 0.])
    for speed, expected in ((.9985, .04), (.99, .14), (1.01, -.14)):
        _, rates = gov.evaluate(0, x, {**inputs, "w": speed})
        assert rates == pytest.approx([expected, 0.])
    result, rates = gov.evaluate(0, np.array([.06, .02]), {**inputs, "w": 1.})
    assert result["pm"] == pytest.approx(.6 + 1.25*(.25*.06+.75*.02))
    assert rates == pytest.approx([-.12, .02])


def test_load_recovery_and_accepted_frequency_filter():
    load = RMSLoad("L", "L", "B", dict(loddy=100, cP=1, cQ=1, e_cP=2, e_cQ=1,
                                      pv_transient_gain=2, pv_recovery_s=.5,
                                      frequency_filter_s=.05, kpf=3, kqf=-2))
    state = load.init(1+0j, 30+10j)
    assert list(state) == [1.]
    v = .9+0j
    assert load.f(0, state, np.empty(0), v) == pytest.approx([-.2])
    speed = 1 + .2/50*(-math.expm1(-.02/.05))
    load.sample_frequency(1+0j, cmath.exp(2j*math.pi*.2*.02), .02, 50)
    assert load.frequency_pu == pytest.approx(speed)
    assert not load.sample_frequency(1+0j, 1j, 0., 50)
    power = (30*(.9**2*(1+3*(speed-1))-.2) + 1j*10*.9*(1-2*(speed-1)))
    assert load.consumed_power_mva(v, state) == pytest.approx(power)
    assert load.current_injection(state, v) == pytest.approx((-(power-(30+10j)*.9**2)/100/v).conjugate())
    assert load.consumed_power_mva(v, np.array([.9])).real > power.real


def test_static_pq_preserves_signed_power_at_different_voltages():
    gen = dict(id="S", path="S", bus="B", rms_model="constant_pq",
               params=dict(sgn=25, ngnum=2), **{"class": "ElmGenstat"})
    device = StaticGeneratorRMS.from_model(gen, s_base_mva=75)
    power = 23-6j
    state = device.init(.96+.03j, power)
    assert device.n_states == len(state) == 0
    for voltage in (.8+.3j, 1.12-.15j):
        assert 75*voltage*device.current_injection(state, voltage).conjugate() == pytest.approx(power)
    assert device.current_injection(state, 0j) == 0j
    with pytest.raises(ValueError, match="cannot use current"):
        StaticGeneratorRMS.from_model(gen, controlled=True)


def test_seeded_native_model_without_manifest_via_api_and_study(tmp_path):
    model, _ = network_model(automatic=0)
    model["schema"] = "power_machine-model-v1"
    for bus in model["buses"]:
        bus["class"] = "ElmTerm"
    flow = run_loadflow(model, options={"tolerance_pu": 1e-12})
    seed = {"buses": [{k: b[k] for k in ("id", "u_pu", "angle_deg")} for b in flow["buses"]]}
    model["native_rms"] = {"reference_frame": "nominal",
                           "loadflow_options": {"base_result": seed, "max_iter": 1}}
    assert not run_loadflow(model, options={"max_iter": 1})["converged"]
    path = tmp_path / "native.json"
    path.write_text(json.dumps(model), encoding="utf-8")
    events = [SimEvent(.01, "bus_load_step", "L", {"dp_mw": 5, "dq_mvar": 3}),
              SimEvent(.02, "bus_load_step", "L", {"dp_mw": -5})]
    run = pm.rms(pm.load_case(path), [e.to_dict() for e in events], t_end_s=.03, step_s=.005,
                 options=pm.RmsOptions(output=tmp_path/"api", monitored=("L|m:u|p.u.",)))
    assert run.status == "completed"
    assert len(run.summary["discontinuities"]) == 2
    channel = "L|m:u|p.u."
    samples = [float(r[channel]) for r in run.samples.records if float(r["time|b:tnow|s"]) == .01]
    assert len(samples) == 2 and samples[1] < samples[0]
    study = StudyCase(events=events, options=SimOptions(0, .03, .005))
    simulation = Simulation(tmp_path, study, model=model)
    assert simulation.initial_conditions()["network_residual_pu"] < 1e-8
    assert simulation.run(output_dir=tmp_path/"study")["completed"]
    runner = NativeRMSRunner(path, events=[_translate_event(e, element_index(model), 100.) for e in events],
                             dt_s=.005)
    runner.run(end_s=.03, output=tmp_path/"runner")
    assert runner.bus_load_steps["L"].power_mva == 3j
