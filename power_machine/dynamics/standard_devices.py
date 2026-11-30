"""Native controlled machines and WECC current sources for the RMS DAE."""
import math

import numpy as np

from .native_registry import standard_controller


class NativeSynchronousControls:
    """Combine native AVR, PSS and optional IEEE governor with a synchronous machine."""

    n_alg = 0

    def __init__(self, generator, machine, configuration):
        self.generator = machine
        self.object_id, self.relative_path, self.bus_id = machine.object_id, machine.relative_path, machine.bus_id
        self.discrete_state = {}
        self.avr = standard_controller(generator, configuration, "avr")
        self.pss = standard_controller(generator, configuration, "pss",
                                       inertia_s=machine.circuit.tag_s*machine.circuit.cosn/2)
        governor = configuration.get("governor", {})
        bases = {"pgn_mw": machine.sgn_mva*machine.circuit.cosn}
        if isinstance(governor, dict) and governor.get("model") == "TGOV1":
            bases.update(sn_mva=machine.sgn_mva, f_nom_hz=machine.omega_nom/(2*math.pi))
        self.governor = standard_controller(generator, configuration, "governor", **bases)
        if self.pss is not None and self.avr is None:
            raise ValueError(f"{self.relative_path}: PSS2B requires an AVR")
        start = machine.n_states
        self.slices = {}
        for control in (self.avr, self.pss, self.governor):
            if control:
                self.slices[control] = slice(start, start+control.n_states)
                start += control.n_states
        self.n_states = start
        if not self.slices:
            self.jacobian_local = machine.jacobian_local
        self.avr_inputs, self.governor_inputs = {}, {}
        self._avr_modes = None

    def set_reference_frequency(self, speed_pu):
        self.generator.fref = float(speed_pu)

    def _measure(self, xm, v):
        machine = self.generator
        data = machine.outputs(xm, v)
        voltage = abs(v)*machine.bus_un_kv/machine.ugn_kv
        if hasattr(self.avr, "measure_voltage"):
            current = machine.current_injection(xm, v)*machine.s_base_mva/(machine.sgn_mva*machine.n_units)
            voltage = self.avr.measure_voltage(v, current)
        return dict(Vt=voltage,
                    Ifd=data["ie"], Vs1=data["xspeed"]-1.0,
                    Vs2=data["P1_mw"]/(machine.sgn_mva*machine.n_units),
                    w=data["xspeed"])

    def init(self, v, power_mva):
        xm = self.generator.init(v, power_mva)
        measure = self._measure(xm, v)
        xa = xp = xg = np.empty(0)
        vs = 0.0
        if self.pss:
            xp, u = self.pss.initialize(measure)
            vs = self.pss.evaluate(0.0, xp, u)[0]["Vst"]
        if self.avr:
            xa, self.avr_inputs = self.avr.initialize({**measure, "Efd": self.generator.ve, "Vs": vs})
        if self.governor:
            xg, self.governor_inputs = self.governor.initialize({"pm": self.generator.pt, "dw": 0.0})
        return np.r_[xm, xa, xp, xg]

    def _control_signals(self, t, x, v):
        xm = x[:self.generator.n_states]
        measured = self._measure(xm, v)
        vs = 0.0
        efd, pm = self.generator.ve, self.generator.pt
        da = dp = dg = np.empty(0)
        if self.pss:
            result, dp = self.pss.evaluate(t, x[self.slices[self.pss]], measured)
            vs = result["Vst"]
        if self.avr:
            u = {**self.avr_inputs, **measured, "Vs": vs}
            modes = {"mode": self._avr_modes} if hasattr(self.avr, "limit_modes") else {}
            result, da = self.avr.evaluate(t, x[self.slices[self.avr]], u, **modes)
            efd = result["Efd"]
        if self.governor:
            u = {**self.governor_inputs, "w": measured["w"]}
            result, dg = self.governor.evaluate(t, x[self.slices[self.governor]], u)
            pm = result["pm"]
        return {"ve": efd, "pt": pm, "Vst": vs, "Ifd": measured["Ifd"],
                "xspeed": measured["w"]}, (da, dp, dg)

    def f(self, t, x, z, v):
        if not self.slices:
            return self.generator.f(t, x, z, v)
        signals, derivatives = self._control_signals(t, x, v)
        # The machine reads ve/pt as ports. Keep algebraic probes side-effect free.
        machine = self.generator
        saved = machine.ve, machine.pt
        machine.ve, machine.pt = signals["ve"], signals["pt"]
        try:
            return np.concatenate((machine.f(t, x[:machine.n_states], z, v), *derivatives))
        finally:
            machine.ve, machine.pt = saved

    def g(self, t, x, z, v):
        return np.empty(0)

    def current_injection(self, x, v):
        return self.generator.current_injection(x[:self.generator.n_states], v)

    def outputs(self, t, x, v):
        return self._control_signals(t, x, v)[0]

    def accept_step(self, t, x, v):
        changed = False
        if self.avr:
            part = x[self.slices[self.avr]]
            if hasattr(self.avr, "limit_modes"):
                measured = self._measure(x[:self.generator.n_states], v)
                part[:] = self.avr.project_state(part, measured)
                mode = self.avr.limit_modes(part, measured["Ifd"])
                changed = self._avr_modes is not None and self._avr_modes != mode
                self._avr_modes = mode
            else:
                part[:] = self.avr.project_state(part)
        if self.governor:
            part = x[self.slices[self.governor]]
            part[:] = self.governor.project_state(part)
        return changed

    def active_limit_signature(self):
        return self._avr_modes

    def events(self):
        return ()


class WECCPVControls:
    """WECC pair attached to the mode-1 ElmGenstat port and its equipment base."""

    n_alg = 0

    def __init__(self, generator, port, configuration):
        self.object_id, self.relative_path, self.bus_id = port.object_id, port.relative_path, port.bus_id
        if port.mode != 1 or port.angle_delay or port.min_voltage_pu:
            raise ValueError(f"{self.relative_path}: WECC requires mode 1 with no extra port delay or voltage cutoff")
        self.network_scale = port.equipment_base_mva/port.s_base_mva
        self.equipment_base_mva = port.equipment_base_mva
        self.regc = standard_controller(generator, configuration, "regc")
        self.reec = standard_controller(generator, configuration, "reec")
        self.n_states = self.reec.n_states+self.regc.n_states
        self.discrete_state = {}
        self.reec_inputs, self.regc_inputs = {}, {}
        self._dip = self._reec_modes = self._regc_modes = None

    def init(self, v, power_mva):
        p = complex(power_mva)/self.equipment_base_mva
        vt = abs(v)
        xr, self.reec_inputs = self.reec.initialize(dict(Vt=vt, Pe=p.real, Qgen=p.imag))
        xg, self.regc_inputs = self.regc.initialize(dict(Vt=vt, Ip=p.real/vt, Iq=p.imag/vt))
        return np.r_[xr, xg]

    def current_injection(self, x, v):
        vt = abs(v)
        if vt < 1e-12:
            return 0j
        ip, iq = self.regc.currents(x[self.reec.n_states:], vt)
        return complex(ip, -iq)*(v/vt)*self.network_scale

    def _signals(self, t, x, v):
        nr = self.reec.n_states
        vt = abs(v)
        ip, iq = self.regc.currents(x[nr:], vt)
        reec, dr = self.reec.evaluate(t, x[:nr], {**self.reec_inputs,
                                                 "Vt": vt, "Pe": vt*ip, "Qgen": vt*iq},
                                      dip=self._dip, mode=self._reec_modes)
        regc, dg = self.regc.evaluate(t, x[nr:], {**self.regc_inputs, **reec, "Vt": vt},
                                      mode=self._regc_modes)
        return {**reec, **regc}, np.r_[dr, dg]

    def outputs(self, t, x, v):
        return self._signals(t, x, v)[0]

    def f(self, t, x, z, v):
        return self._signals(t, x, v)[1]

    def g(self, t, x, z, v):
        return np.empty(0)

    def accept_step(self, t, x, v):
        nr = self.reec.n_states
        vt = abs(v)
        previous = self.active_limit_signature()
        x[:nr] = self.reec.project_state(x[:nr])
        x[nr:] = self.regc.project_state(x[nr:], vt)
        self._dip = self.reec.voltage_dip(vt)
        self._reec_modes = self.reec.limit_modes(x[:nr])
        self._regc_modes = self.regc.limit_modes(x[nr:], vt)
        return previous[0] is not None and previous != self.active_limit_signature()

    def active_limit_signature(self):
        return self._dip, self._regc_modes, self._reec_modes

    def events(self):
        return ()
