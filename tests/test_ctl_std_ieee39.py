"""Native-control tests on the distributed MATPOWER case39 network."""
import csv
import json
from pathlib import Path

import numpy as np
import pytest

from power_machine.dynamics.events import Event
from power_machine.dynamics.standard_rms import NativeRMSRunner


def ieee39_model(ieee39):
    """Public LF, published classical H/Xd', and explicit synthetic higher-order data."""
    model = ieee39.to_model()
    filename = Path(__file__).resolve().parents[1]/"power_machine/cases/ieee39/dynamic_data.json"
    data = json.loads(filename.read_text(encoding="utf-8"))
    dynamic = {row["object_id"]: row for row in data["machines"]}
    buses = {bus["id"]: bus for bus in model["buses"]}
    for gen in model["gens"]:
        row = dynamic[gen["id"]]
        ratio = 10.0  # Synthetic equipment base of 1000 MVA.
        xd_prime = row["xd_prime_system_pu"]*ratio
        xd_sub = 0.7*xd_prime
        gen["type_params"].update(sgn=1000.0, ugn=buses[gen["bus"]]["un_kv"],
            cosn=1.0, iturbo=0, isat=0, xd=1.8, xds=xd_prime, xdss=xd_sub,
            xq=1.6, xqss=0.8*xd_prime, xl=min(0.12, 0.5*xd_sub), xrl=0.0, xrlq=0.0,
            rstr=0.0, tds0=6.0, tdss0=0.05, tqss0=0.08, dpu=0.0,
            dkd=1.0, tag=2*row["h_system_s"]/ratio)
    return model


def load_native(tmp_path, model, *, events=(), monitored=()):
    path = tmp_path/"model.json"
    path.write_text(json.dumps(model), encoding="utf-8")
    rms = NativeRMSRunner(path, events=events, monitored=monitored, dt_s=0.001)
    assert rms.equilibrium_report["max_residual"] < 1e-8
    return rms


def electromechanical_mode(matrix, speed_index, *, target=None):
    eigenvalues, right = np.linalg.eig(matrix)
    left = np.linalg.inv(right)
    participation = np.abs(right[speed_index, :]*left[:, speed_index])
    candidates = np.flatnonzero((2*np.pi*0.2 < eigenvalues.imag) & (eigenvalues.imag < 2*np.pi*3))
    if target is None:
        index = candidates[np.argmax(participation[candidates])]
    else:
        index = min(candidates, key=lambda k: abs(eigenvalues[k]-target))
    return eigenvalues[index], participation[index]


def test_ieee39_ac1a_pss2b_damps_electromechanical_mode(ieee39, tmp_path):
    model = ieee39_model(ieee39)
    gid = "G30"
    model["native_controls"] = {gid: {"avr": {"model": "AC1A", "parameters": {
        "Ka": 30.0, "Kf": 0.04, "Te": 0.6, "Vrmax": 9.0}}}}
    off = load_native(tmp_path, model)
    device = next(d for d in off.devices if d.object_id == gid)
    index = off.devices.index(device)
    speed = off.solver.x_slices[index].start+device.generator.n_states-2
    initial, part0 = electromechanical_mode(off.linearize(), speed)
    model["native_controls"][gid]["pss"] = {"model": "PSS2B", "parameters": {
        "Ks1": 8.0, "T1": 0.26, "T2": 0.04, "T3": 0.26, "T4": 0.04,
        "T8": 0.2, "T9": 0.12, "M": 5, "N": 1}}
    on = load_native(tmp_path, model, events=[Event(0.1, "avr_dvref", gid, 0.002)],
                     monitored=[f"{device.relative_path}|s:Vst|p.u."])
    stabilized, part1 = electromechanical_mode(on.linearize(), speed, target=initial)
    damping = [-z.real/abs(z) for z in (initial, stabilized)]
    print(f"IEEE 39 {gid}: eig {initial:.8g} -> {stabilized:.8g}, "
          f"damping {damping[0]:.8g} -> {damping[1]:.8g}, "
          f"participation {part0:.6g} -> {part1:.6g}, "
          f"residual {off.equilibrium_report['max_residual']:.3g}/{on.equilibrium_report['max_residual']:.3g}")
    assert part0 > 0.05 and part1 > 0.05
    assert abs(stabilized.imag-initial.imag) < 0.2*initial.imag
    assert stabilized.real < initial.real-0.02
    assert damping[1] > damping[0]+0.005
    result = on.run(end_s=0.24, output=tmp_path/"pss")
    assert result["completed"], result["failure"]
    with (tmp_path/"pss/signals.csv").open(newline="", encoding="utf-8") as stream:
        signal = f"{device.relative_path}|s:Vst|p.u."
        rows = list(csv.DictReader(stream))
    assert max(abs(float(row[signal])) for row in rows if float(row["time|b:tnow|s"]) > 0.1) > 1e-5


def pv_case(ieee39, *, trip_delay=None):
    model = ieee39_model(ieee39)
    pv = {"id": "PV16", "name": "PV16", "class": "ElmGenstat", "path": "PV16",
          "bus": "B16", "ref": False, "outserv": 0, "mode": "constq",
          "params": {"sgn": 100.0, "ngnum": 1, "iSimModel": 1, "av_mode": "constq",
                     "pgini": 70.0, "qgini": 12.0},
          "p_mw": 70.0, "q_mvar": 12.0}
    model["gens"].append(pv)
    controls = {"regc": {"model": "REGC_A", "parameters": {"rrpwr": 3.0}},
                "reec": {"model": "REEC_B", "parameters": {"Kqv": 2.5}}}
    if trip_delay is not None:
        controls["protection"] = {"model": "V_F_ROCOF", "parameters": {
            "voltage_low": [{"threshold": 0.75, "delay_s": trip_delay}]}}
    model["native_controls"] = {"PV16": controls}
    return model


@pytest.mark.parametrize("fault_x,delay,trip_time,band", [
    (0.014, 0.2, None, (0.35, 0.65)),
    (0.005, 0.0735, 1.0735, (0.1, 0.35)),
])
def test_ieee39_pv16_voltage_dip_and_relay(ieee39, tmp_path, fault_x, delay, trip_time, band):
    model = pv_case(ieee39, trip_delay=delay)
    vkey = next(b["path"] for b in model["buses"] if b["id"] == "B16")+"|m:u|p.u."
    pkey, qkey = "PV16|m:P:bus1|MW", "PV16|m:Q:bus1|Mvar"
    keys = [vkey, pkey, qkey, "PV16|s:Ip|p.u.", "PV16|s:Iq|p.u.",
            "PV16|s:Ipmax|p.u.", "PV16|s:Iqcmd|p.u.", "PV16|s:Ipcmd|p.u.",
            "PV16|s:Voltage_dip|p.u.", "PV16|s:trip|1"]
    rms = load_native(tmp_path, model, events=[Event(1., "fault_apply", "B16", fault_x*1j),
                    Event(1.15, "fault_clear", "B16")], monitored=keys)
    report = rms.run(end_s=1.65, output=tmp_path/"pv")
    assert report["completed"], report["failure"]
    with (tmp_path/"pv/signals.csv").open(newline="", encoding="utf-8") as stream:
        rows = [{key: float(value) for key, value in row.items()} for row in csv.DictReader(stream)]
    assert rows[0][pkey] == pytest.approx(70.0)
    assert rows[0][qkey] == pytest.approx(12.0)
    fault = [row for row in rows if 1.01 <= row["time|b:tnow|s"] < 1.15]
    minimum = min(row[vkey] for row in fault)
    q_peak = max(row[qkey] for row in fault)
    p_min = min(row[pkey] for row in fault)
    print(f"IEEE 39 PV16 Xfault={fault_x} delay={delay}: Vmin={minimum:.7g}, Pmin={p_min:.7g} MW, "
          f"Qmax={q_peak:.7g} Mvar, final P={rows[-1][pkey]:.7g} MW, "
          f"final Q={rows[-1][qkey]:.7g} Mvar, trips={report['protection_trips']}, "
          f"residual={rms.equilibrium_report['max_residual']:.3g}")
    assert band[0] < minimum < band[1]
    assert q_peak > 15.0
    assert p_min < 45.0
    assert all(row["PV16|s:Voltage_dip|p.u."] == 1.0 for row in fault)
    assert max(np.hypot(row["PV16|s:Ipcmd|p.u."], row["PV16|s:Iqcmd|p.u."])
               for row in rows) <= 1.2+1e-12
    if trip_time is None:
        assert not report["protection_trips"]
        assert rows[-1][pkey] == pytest.approx(70.0, abs=1.0)
    else:
        trip, = report["protection_trips"]
        assert trip["cause"] == "voltage_low[0]"
        assert trip["time_s"] == pytest.approx(trip_time, abs=1e-12)
        assert rows[-1][pkey] == rows[-1][qkey] == 0.0
        assert report["disconnected_devices"][0]["object_id"] == "PV16"


def test_ac4a_native_saturation_and_release_with_fixed_grid(ieee39, tmp_path):
    machine = ieee39_model(ieee39)["gens"][0]
    machine.update(id="G2", path="G2", bus="B2", v_set_pu=1.0)
    machine["params"].update(pgini=300.0, qgini=0.0)
    grid = {"id": "grid", "name": "Grid", "path": "grid", "bus": "B1", "ref": True,
            "class": "ElmXnet", "mode": "constv", "v_set_pu": 1.0,
            "params": {"bustp": "SL", "phiini": 0.0, "snss": 5000.0, "rntxn": 0.1},
            "units": {"snss": "MVA", "phiini": "deg"}}
    kv = machine["type_params"]["ugn"]
    model = {
        "meta": {"s_base_mva": 100.0, "f_nom_hz": 60.0},
        "buses": [{"id": bus, "name": bus, "path": bus, "un_kv": kv} for bus in ("B1", "B2")],
        "gens": [grid, machine], "branches3": [], "loads": [], "shunts": [], "switches": [],
        "branches": [{"id": "line", "name": "Line", "path": "line", "class": "ElmSind",
                      "bus_from": "B1", "bus_to": "B2", "params": {"rrea": 1.0, "xrea": 60.0}}],
        "native_controls": {"G2": {"avr": {"model": "AC4A", "parameters": {
            "Ka": 20.0, "Ta": 0.02, "Vimin": -1.0, "Vimax": 1.0,
            "Vrmax": 2.2, "Vrmin": 0.5, "Kc": 0.1}}}},
    }
    ve, ifd = "G2|s:ve|p.u.", "G2|s:Ifd|p.u."
    phasor = "B2|m:phiu|deg"
    rms = load_native(tmp_path, model, monitored=[ve, ifd, phasor],
        events=[Event(.02, "avr_dvref", "G2", .30), Event(.13, "avr_dvref", "G2", -.30),
                Event(.24, "avr_dvref", "G2", .0)])
    result = rms.run(end_s=.29, output=tmp_path/"ac4a")
    assert result["completed"], result["failure"]
    with (tmp_path/"ac4a/signals.csv").open(newline="", encoding="utf-8") as stream:
        rows = [{key: float(value) for key, value in row.items()} for row in csv.DictReader(stream)]
    assert all(np.isfinite(row[phasor]) for row in rows)
    assert all(row[ve] >= .5 and row[ve]+.1*row[ifd] <= 2.2+1e-12 for row in rows)
    upper = [row for row in rows if .09 < row["time|b:tnow|s"] < .13]
    lower = [row for row in rows if .20 < row["time|b:tnow|s"] < .24]
    assert upper and lower
    assert all(row[ve]+.1*row[ifd] == pytest.approx(2.2, abs=1e-9) for row in upper)
    assert all(row[ve] == pytest.approx(.5, abs=1e-9) for row in lower)
    assert next(row[ve] for row in rows if row["time|b:tnow|s"] > .243) > .5
