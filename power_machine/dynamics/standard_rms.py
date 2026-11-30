"""RMS entry point for a model.json with an explicit native_controls map."""
import cmath
from copy import deepcopy
import json
import math
from pathlib import Path

import numpy as np

from power_machine import elements
from power_machine.loadflow import _scenario, run_loadflow

from .converters import StaticGeneratorRMS
from .external_grid import ExternalGridRMS
from .loads import BusLoadStep, RMSLoad
from .measurements import phasor_frequency_hz
from .native_registry import STANDARD_CONTROL_SLOTS, standard_controller
from .network import DynamicNetwork
from .oltc import OLTCBank
from .runner import RMSRunner
from .solver import DAESolver
from .standard_devices import NativeSynchronousControls, WECCPVControls
from .synchronous import SynchronousMachine


def has_native_rms(model):
    return "native_rms" in model or ("native_controls" in model and not model.get("_dynamic_dir"))


def native_loadflow_settings(model, scenario=None, options=None):
    profile = model.get("native_rms", {})
    if not isinstance(profile, dict):
        raise ValueError("native_rms must be an object")
    defaults = profile.get("scenario", {})
    configured_options = profile.get("loadflow_options", {})
    if not isinstance(defaults, dict) or not isinstance(configured_options, dict):
        raise ValueError("native_rms scenario and loadflow_options must be objects")
    scenario = scenario or {}
    changes = {field: {**defaults.get(field, {}), **scenario.get(field, {})}
               for field in defaults.keys() | scenario.keys()}
    return changes, {**model["meta"].get("loadflow_profile", {}),
                     "tolerance_pu": 1e-10, **configured_options, **(options or {})}


class NativeRMSRunner(RMSRunner):
    """Assemble native devices from a solved flow and run the shared RMS loop.

    The native document uses native_controls keyed by generator or transformer
    ID and an optional global $oltc profile. RMS events and time-series
    outputs use the regular RMSRunner contract.
    """

    def __init__(self, model_path, *, events=(), monitored=None, dt_s=0.001, tstart=0.0,
                 scenario=None, loadflow_options=None, linear_solver="compatibility", retry_steps=False,
                 min_step_s=1e-6, max_step_retries=12):
        from power_machine.study import default_monitored, load_model

        self.root = None if isinstance(model_path, dict) else Path(model_path)
        self.model = deepcopy(model_path) if self.root is None else load_model(self.root)
        self.case = "native-controls"
        self.start_s = float(tstart)
        self.reference_report = {"tstop_s": self.start_s+10.0}
        self.override_warnings, self.coverage, self.dsl_coverage = [], [], []
        self.ref_post_event_steps = False
        self.external_signals = True
        self.events = sorted(events, key=lambda e: e.time_s)
        if not math.isfinite(self.start_s) or any(not math.isfinite(e.time_s) or e.time_s < self.start_s
                                                   for e in self.events):
            raise ValueError("Native RMS events must be finite and at or after tstart")
        self.monitored = set(default_monitored(self.model) if monitored is None else monitored)
        self._used = False
        p = self.model["meta"]
        self.s_base_mva, self.f_nom_hz = float(p["s_base_mva"]), float(p["f_nom_hz"])
        if not math.isfinite(self.f_nom_hz) or self.f_nom_hz <= 0:
            raise ValueError("Native RMS requires a positive nominal frequency")
        changes, lf_options = native_loadflow_settings(self.model, scenario, loadflow_options)
        lf = run_loadflow(self.model, scenario=changes, options=lf_options)
        if not lf["converged"] or len(lf["islands"]) != 1:
            raise ValueError("Native RMS requires one solved load-flow island")
        self.lf_v = {b["id"]: cmath.rect(b["u_pu"], math.radians(b["angle_deg"]))
                     for b in lf["buses"] if b["status"] == "resuelto"}
        self.initial_values = {g["id"]: complex(g["p_mw"], g["q_mvar"])
                               for g in lf["gens"] if g["status"] == "resuelto"}
        self.model = _scenario(self.model, changes)
        for bus in self.model["buses"]:
            if bus["id"] not in self.lf_v:
                bus["outserv"] = 1
        self.buses = {bus["id"]: bus for bus in self.model["buses"]}
        self.network = DynamicNetwork(self.model, self.lf_v)
        self._tap_branches = {row["id"]: row for group in ("branches", "branches3")
                              for row in self.model.get(group, [])
                              if row["class"] in ("ElmTr2", "ElmTr3")}
        configuration = self.model.get("native_controls", {})
        allowed = set(self._tap_branches) | {g["id"] for g in self.model["gens"]} | {"$oltc"}
        if not isinstance(configuration, dict) or configuration.keys() - allowed:
            raise ValueError("native_controls requires generator or transformer IDs or $oltc")
        self.oltc = OLTCBank(self.network, self.buses, configuration)
        self.devices, self.loads, self.protection = [], {}, {}
        self.bus_load_steps = {}
        self._load_frequency_samples = {}
        self._protection_samples = {}
        self._phasor_rebase_time = None
        self.protection_trips = []
        self._build_devices(lf["islands"][0]["reference_gen"])
        for bid in dict.fromkeys(e.target_id for e in self.events if e.kind == "bus_load_step"):
            if bid not in self.lf_v:
                raise ValueError(f"Bus load step requires an energized bus: {bid}")
            oid = f"$bus_load_step:{bid}"
            device = BusLoadStep(oid, oid, bid, s_base_mva=self.s_base_mva)
            self.bus_load_steps[bid] = device
            self.devices.append(device)
            self.initial_values[oid] = 0j
        profile = self.model.get("native_rms", {})
        frame = profile.get("reference_frame", "rotor")
        if frame not in ("rotor", "nominal"):
            raise ValueError("native_rms reference_frame must be rotor or nominal")
        restart_euler = profile.get("restart_euler", False)
        self.solver = DAESolver(self.network, self.devices, step_s=dt_s, restart_euler=restart_euler,
                                atol=profile.get("atol", 1e-11), rtol=profile.get("rtol", 1e-9),
                                linear_solver=linear_solver,
                                retry_steps=retry_steps, min_step_s=min_step_s,
                                max_step_retries=max_step_retries)
        if self.solver.nx == 0:
            raise ValueError("Native RMS requires at least one dynamic device")
        self.reference_speed_index = self.reference_angle_index = None
        reference = lf["islands"][0]["reference_gen"]
        for device, xs in zip(self.devices, self.solver.x_slices):
            if device.object_id == reference:
                if isinstance(device, NativeSynchronousControls):
                    m = device.generator.n_states
                    self.reference_speed_index = xs.start+m-2
                    self.reference_angle_index = xs.start+m-1
                elif isinstance(device, ExternalGridRMS):
                    if device.n_states:
                        self.reference_speed_index = xs.start+1
                        self.reference_angle_index = xs.start
                else:
                    raise ValueError("Native RMS reference must be ElmSym or ElmXnet")
        # ElmXnet integrates its angle in the nominal frame.
        if frame == "rotor" and isinstance(
                next(d for d in self.devices if d.object_id == reference), NativeSynchronousControls):
            self.solver.reference_speed_index = self.reference_speed_index
        self.state, self.init_metrics = self.solver.initialize(self.lf_v, self.initial_values)
        self.state.t = self.start_s
        self._validate_initialization()
        self.oltc.observe(self.state)
        if monitored is None:
            self.monitored.update(key for control in self.oltc.controls for key in control.signals())
        for dev in self.devices:
            if dev.object_id in self.protection:
                self.protection[dev.object_id].initialize(abs(self.lf_v[dev.bus_id]), self.f_nom_hz)

    def _build_devices(self, reference_gen):
        configuration = self.model.get("native_controls", {})
        active = self.network.topology["active"]
        for gen in self.model["gens"]:
            gid = gen["id"]
            cfg = configuration.get(gid, {})
            if not isinstance(cfg, dict) or cfg.keys()-STANDARD_CONTROL_SLOTS.keys():
                raise ValueError(f"{gid}: invalid native_controls slots")
            if gid not in active["gens"]:
                continue
            bus_kv = self.buses[gen["bus"]]["un_kv"]
            if gen["class"] == "ElmSym":
                if cfg.keys() & {"regc", "reec"}:
                    raise ValueError(f"{gid}: WECC pair requires ElmGenstat")
                machine = SynchronousMachine(gen, bus_un_kv=bus_kv,
                    s_base_mva=self.s_base_mva, f_nom_hz=self.f_nom_hz)
                device = NativeSynchronousControls(gen, machine, cfg)
            elif gen["class"] == "ElmGenstat":
                if cfg.keys() & {"avr", "pss", "governor"}:
                    raise ValueError(f"{gid}: synchronous controls require ElmSym")
                port = StaticGeneratorRMS.from_model(gen, s_base_mva=self.s_base_mva)
                pair = cfg.keys() & {"regc", "reec"}
                if len(pair) == 1:
                    raise ValueError(f"{gid}: REGC_A and REEC_B must be configured together")
                if pair and port.constant_pq:
                    raise ValueError(f"{gid}: constant PQ cannot use WECC current controls")
                device = WECCPVControls(gen, port, cfg) if pair else port
            elif gen["class"] == "ElmXnet" and not cfg:
                device = ExternalGridRMS({**gen, "f_nom_hz": self.f_nom_hz},
                    bus_un_kv=bus_kv, s_base_mva=self.s_base_mva)
            else:
                raise ValueError(f"{gid}: unsupported generator or native control assignment")
            self.devices.append(device)
            if "protection" in cfg:
                if gid == reference_gen or gen.get("ref") or int(gen.get("params", {}).get("ip_ctrl", 0)) == 1:
                    raise ValueError(f"{gid}: protection cannot trip the RMS angular reference")
                self.protection[gid] = standard_controller(gen, cfg, "protection")
        for load in self.model["loads"]:
            if load["id"] in active["loads"]:
                device = RMSLoad.from_model(load, s_base_mva=self.s_base_mva)
                self.loads[device.object_id] = device
                self.devices.append(device)
                self.initial_values[device.object_id] = complex(*elements.load_pq_mw(load))
        self.frequency_loads = [d for d in self.loads.values() if d.frequency_filter_s is not None
                                and any(float(d.type_params.get(k, 0.0)) for k in ("kpf", "kqf"))]

    def _sample_load_frequency(self, state, *, restart=False):
        f_ref = (state.x[self.solver.reference_speed_index]
                 if self.solver.reference_speed_index is not None else 1.0)
        for load in self.frequency_loads:
            gid = load.object_id
            v = state.v[self.network.index_of_bus(load.bus_id)]
            t, old = self._load_frequency_samples.get(gid, (state.t, v))
            if not restart and self.solver.in_service[gid] and load.sample_frequency(
                    old, v, state.t - t, self.f_nom_hz, f_ref_pu=f_ref):
                self.solver._last_f = None
            self._load_frequency_samples[gid] = state.t, v

    def _validate_initialization(self):
        s = self.state
        at_lf = self.network.voltage_vector(self.lf_v)
        self.raw_initial_derivative, _, self.raw_initial_network_residual = self.solver._evaluate(
            s.t, s.x, s.z, at_lf)
        self.initial_derivative, _, self.initial_network_residual = self.solver._evaluate(
            s.t, s.x, s.z, s.v)
        dx = np.max(abs(self.initial_derivative), initial=0.0)
        kcl = np.max(abs(self.initial_network_residual), initial=0.0)
        if max(dx, kcl) >= 1e-8:
            raise ValueError(f"Native RMS load-flow equilibrium failed: dx={dx:.4g}, KCL={kcl:.4g}")
        self.initial_derivative_by_device = [
            {"object_id": d.object_id, "path": d.relative_path,
             "max_abs": float(np.max(abs(self.initial_derivative[xs]), initial=0.0))}
            for d, xs in zip(self.devices, self.solver.x_slices)]
        self.raw_initial_network_by_node = sorted((
            {"node_id": name, "abs_pu": abs(complex(self.raw_initial_network_residual[i],
                                                      self.raw_initial_network_residual[i+len(at_lf)]))}
            for i, name in enumerate(self.network.node_ids)), key=lambda row: -row["abs_pu"])
        self.equilibrium_report = {"max_residual": float(max(dx, kcl)), "iterations": 0}

    def _sample_protection(self, state, device, voltage):
        gid = device.object_id
        relay = self.protection[gid]
        last_t, last_v, frequency = self._protection_samples.get(gid, (state.t, voltage, self.f_nom_hz))
        threshold = relay.frequency_min_voltage_pu
        if abs(voltage) <= threshold or abs(voltage) < 1e-12:
            frequency = None
        elif state.t > last_t+1e-12 and self._phasor_rebase_time != state.t:
            if abs(last_v) > threshold and abs(last_v) >= 1e-12:
                ref = (state.x[self.reference_speed_index]
                       if self.solver.reference_speed_index is not None else 1.0)
                frequency = phasor_frequency_hz(last_v, voltage, state.t-last_t,
                                                 f_nom_hz=self.f_nom_hz, f_ref_pu=ref)
            else:
                frequency = None
        self._protection_samples[gid] = state.t, voltage, frequency
        if relay.accept_step(state.t, abs(voltage), frequency):
            return {"object_id": gid, "time_s": relay.trip_time_s, "cause": relay.trip_cause}
        return None

    def _accept_controls(self, state, *, initializing=False):
        changes, trips = False, []
        for device, xs in zip(self.devices, self.solver.x_slices):
            if not self.solver.in_service[device.object_id]:
                continue
            voltage = state.v[self.network.index_of_bus(device.bus_id)]
            if isinstance(device, (NativeSynchronousControls, WECCPVControls)):
                old = state.x[xs].copy()
                changes |= device.accept_step(state.t, state.x[xs], voltage)
                changes |= not np.array_equal(old, state.x[xs])
            if device.object_id in self.protection:
                event = self._sample_protection(state, device, voltage)
                if event:
                    trips.append(event)
        for trip in trips:
            self.solver.trip_generator(trip["object_id"])
            self.protection_trips.append(trip)
        self.oltc.observe(state)
        return changes or bool(trips)

    def _next_control_event(self, after_s):
        times = [relay.next_event_time(after_s) for gid, relay in self.protection.items()
                 if self.solver.in_service[gid]]
        times.append(self.oltc.next_deadline(after_s))
        return min((t for t in times if t is not None), default=None)

    def _network_control_due(self, time_s):
        return self.oltc.due(time_s)

    def _allow_pre_event_shortcut(self, state):
        return self.oltc.next_deadline(state.t) is None

    def _apply_network_controls(self, state):
        state, actions = self.oltc.apply(self.solver, state)
        for action in actions:
            self._tap_branches[action["object_id"]]["params"][action["channel"]] = action["to_position"]
        return state, actions

    def _accept_frequency(self, state, *, restart=False):
        frame = (cmath.exp(-1j*state.x[self.reference_angle_index])
                 if self.solver.reference_speed_index is not None else 1.0)
        ref = (float(state.x[self.reference_speed_index])
               if self.solver.reference_speed_index is not None else 1.0)
        voltages = self.network.bus_voltages(state.v)
        phasors = {bid: v*frame for bid, v in voltages.items()}
        self._frequency_history.accept(state.t, phasors, restart=restart, f_ref_pu=ref)
        if restart:
            self.oltc.observe(state)
            # Network switching changes the angle immediately. Rebase the
            # relay phasor at this same instant without differentiating the jump.
            for device in self.devices:
                gid = device.object_id
                if gid in self._protection_samples:
                    t, _, frequency = self._protection_samples[gid]
                    if abs(t-state.t) <= 1e-12:
                        self._protection_samples[gid] = t, voltages[device.bus_id], frequency

    def _apply(self, event):
        if event.kind == "bus_load_step":
            self.bus_load_steps[event.target_id].add_power(*event.value)
            self._phasor_rebase_time = event.time_s
            return
        reference_inputs = {"avr_dvref": ("avr_inputs", "dVref"),
                            "converter_pref": ("reec_inputs", "Pref"),
                            "converter_qext": ("reec_inputs", "Qext"),
                            "converter_pfaref": ("reec_inputs", "pfaref")}
        if event.kind not in reference_inputs:
            super()._apply(event)
            self._phasor_rebase_time = event.time_s
            return
        device = next((d for d in self.devices if d.object_id == event.target_id), None)
        attr, port = reference_inputs[event.kind]
        inputs = getattr(device, attr, {})
        value = float(event.value)
        if port not in inputs or not math.isfinite(value) or port == "pfaref" and abs(value) >= math.pi/2:
            raise ValueError(f"Invalid native control event: {event.kind} on {event.target_id}")
        inputs[port] = value

    def _signals(self, state, previous):
        if self.reference_angle_index is None:
            angle_channels = {key for key in self.monitored if key.endswith("|m:phiu|deg")}
            original = self.monitored
            self.monitored = original-angle_channels
            try:
                signals = super()._signals(state, previous)
            finally:
                self.monitored = original
            for bid, v in self.network.bus_voltages(state.v).items():
                channel = f"{self.buses[bid]['path']}|m:phiu|deg"
                if channel in angle_channels:
                    signals[channel] = math.degrees(cmath.phase(v)) if abs(v) >= 1e-12 else math.nan
        else:
            signals = super()._signals(state, previous)
        for device, xs in zip(self.devices, self.solver.x_slices):
            path = device.relative_path
            prefix = f"{path}|s:"
            if not any(k.startswith(prefix) for k in self.monitored):
                continue
            v = state.v[self.network.index_of_bus(device.bus_id)]
            if isinstance(device, (NativeSynchronousControls, WECCPVControls)):
                values = device.outputs(state.t, state.x[xs], v)
                if isinstance(device, WECCPVControls) and not self.solver.in_service[device.object_id]:
                    values.update(Ip=0.0, Iq=0.0)
                signals.update({f"{prefix}{k}|p.u.": value for k, value in values.items()
                                if f"{prefix}{k}|p.u." in self.monitored})
                if isinstance(device, NativeSynchronousControls) and f"{prefix}phi|deg" in self.monitored:
                    signals[f"{prefix}phi|deg"] = math.degrees(state.x[xs.start+device.generator.n_states-1])
            relay = self.protection.get(device.object_id)
            if relay is not None:
                sample = self._protection_samples.get(device.object_id)
                diagnostics = {"trip|1": float(relay.tripped),
                               "f_relay|Hz": sample[2] if sample else self.f_nom_hz,
                               "rocof|Hz/s": relay.rocof_hz_s}
                for suffix, value in diagnostics.items():
                    if f"{prefix}{suffix}" in self.monitored:
                        signals[f"{prefix}{suffix}"] = math.nan if value is None else value
        for control in self.oltc.controls:
            signals.update({key: value for key, value in control.signals().items()
                            if key in self.monitored})
        return signals

    def run(self, **options):
        from power_machine.resources import work_path

        if self._used:
            raise RuntimeError("Create another NativeRMSRunner to repeat the simulation")
        self._used = True
        output = options.get("output")
        out = Path(output) if output is not None else work_path("rms")/self.case
        report = super().run(**{**options, "output": out})
        report["protection_trips"] = self.protection_trips
        report["oltc"] = {"enabled": self.oltc.enabled, "moves": self.oltc.movements,
                          "controls": [control.summary() for control in self.oltc.controls],
                          "diagnostics": self.oltc.diagnostics}
        report["norton_frame"] = ("Synchronous rotor reference frame"
                                  if self.solver.reference_speed_index is not None else "Nominal frame")
        report["post_event_steps"] = "h after external events; h/2, 2h/3, h after native step transitions"
        report["restart_euler"] = self.solver.restart_euler
        report["validation_status"] = "Public model equations. Reference comparison pending."
        (out/"run_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        return report

    def linearize(self):
        """Continuous A with network algebraics eliminated at the LF equilibrium."""
        if self._used:
            raise RuntimeError("Linearize the native RMS equilibrium before applying events")
        s, solver = self.state, self.solver
        f, _, _ = solver._evaluate(s.t, s.x, s.z, s.v)
        j = solver._local_jacobian(s.t, s.x, s.z, s.v, old=s, h=2.0,
                                   f_old=f, method="trapezoidal")
        n = solver.nx
        return np.eye(n)-j[:n, :n]+j[:n, n:]@np.linalg.solve(j[n:, n:], j[n:, :n])
