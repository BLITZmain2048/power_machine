"""Native IEEE alternator-rectifier excitation controls."""
import math

import numpy as np

from .standard_blocks import Ports, StandardControl, clip, lag, lead_lag, non_windup


_SQRT3 = math.sqrt(3.0)
_MODE12 = _SQRT3 / 4


def rectifier_factor(in_pu):
    """IEEE 421.5-2016 Annex D Fig. D.2, with continuous breakpoint constants."""
    if in_pu <= _MODE12:
        return 1.0-max(in_pu, 0.0)/_SQRT3
    if in_pu <= 0.75:
        return math.sqrt(0.75-in_pu**2)
    return _SQRT3*max(1.0-in_pu, 0.0)


def _bridge_voltage(ve, loading):
    return ve*rectifier_factor(loading/ve) if ve > 0 else 0.0


def _bridge_inverse(efd, loading):
    """Invert the three conducting modes for strictly positive Efd."""
    v12 = loading/_MODE12
    if efd >= _bridge_voltage(v12, loading):
        return efd+loading/_SQRT3
    v23 = loading/0.75
    if efd >= _bridge_voltage(v23, loading):
        return math.hypot(efd, loading)/math.sqrt(0.75)
    return loading+efd/_SQRT3


class _ACRegulator(StandardControl):
    ir = Ports(("dVref", "Vref", "Vt", "Vs", "Ifd"), ("Efd",))
    defaults = dict(Tr=0.0, Ka=100.0, Ta=0.02, Tb=0.0, Tc=0.0,
                    Kc=0.1, Vrmin=-5.0, Vrmax=6.0)

    def __init__(self, object_id, relative_path, parameters=None):
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if (min(p["Tr"], p["Ta"], p["Tb"], p["Tc"], p["Kc"]) < 0
                or p["Ka"] <= 0 or p["Vrmin"] >= p["Vrmax"]
                or (p["Tc"] > 0 and p["Tb"] == 0)):
            raise ValueError(f"{relative_path}: invalid regulator constants or limits")

    def _initial_error(self, known, vr):
        vt = float(known["Vt"])
        inputs = {"Vt": vt, "Ifd": float(known["Ifd"]),
                  "Vs": float(known.get("Vs", 0.0)), "dVref": float(known.get("dVref", 0.0))}
        error = vr/self.parameters["Ka"]
        inputs["Vref"] = float(known.get("Vref", vt+error-inputs["Vs"]-inputs["dVref"]))
        if vt < 0 or not all(map(math.isfinite, inputs.values())):
            raise ValueError(f"{self.relative_path}: invalid terminal or reference values")
        return inputs, error

    def _regulator(self, vm_state, ll_state, vr_state, u, lower, upper, feedback=0.0,
                   vi_min=-math.inf, vi_max=math.inf, mode=None):
        p = self.parameters
        vm, dvm = lag(u["Vt"], vm_state, p["Tr"])
        error = clip(u["Vref"]+u["dVref"]+u["Vs"]-vm-feedback, vi_min, vi_max)
        shaped, dll = lead_lag(error, ll_state, p["Tc"], p["Tb"])
        vr, dvr = lag(p["Ka"]*shaped, vr_state, p["Ta"])
        return clip(vr, lower, upper), dvm, dll, non_windup(vr, dvr, lower, upper, mode)

    def limit_modes(self, x, ifd):
        p = self.parameters
        return (x[2] <= p["Vrmin"], x[2] >= self._upper(ifd))

    def _upper(self, ifd):
        return self.parameters["Vrmax"]


class AC1A(_ACRegulator):
    """IEEE 421.5-2016 §7.2, Figs. 8–9 with the AC1A connections.

    Original AC1A diagram: IEEE 421.5-2005 §6.1, Fig. 6-1.
    Open-circuit saturation follows Annex C.3 Fig. C.2 with a quadratic
    fit of Ve*Se. Rectification follows Fig. D.2. Regulator and exciter
    lower limit follow Annex E Figs. E.4 and E.2.
    """
    defaults = _ACRegulator.defaults | dict(Ke=1.0, Te=0.6, Kd=0.2, Kf=0.03, Tf=1.0,
                                            E1=3.0, Se1=0.05, E2=4.0, Se2=0.15)
    state_names = ("Vmeas", "Vlag", "Vr", "Ve", "Vfe_lag")
    n_states = len(state_names)

    def __init__(self, object_id, relative_path, parameters=None):
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if (p["Te"] <= 0 or min(p["Ke"], p["Kd"], p["Kf"], p["Tf"]) < 0
                or (p["Kf"] and not p["Tf"])):
            raise ValueError(f"{relative_path}: invalid rotating exciter or feedback constants")
        e1, e2, s1, s2 = (p[k] for k in ("E1", "E2", "Se1", "Se2"))
        if not (0 < e1 < e2 and 0 <= s1 <= s2 and (s1 < s2 or s2 == 0)):
            raise ValueError(f"{relative_path}: invalid saturation points")
        a = math.sqrt(e1*s1)
        slope = (math.sqrt(e2*s2)-a)/(e2-e1)
        self._knee = e1-a/slope if slope else 0.0
        self._gain = slope*slope
        if self._knee < -1e-10*e2:
            raise ValueError(f"{relative_path}: saturation points give a negative knee")

    def saturation_drop(self, ve):
        return self._gain*max(ve-self._knee, 0.0)**2

    def _vfe(self, ve, ifd):
        p = self.parameters
        return p["Ke"]*ve+self.saturation_drop(ve)+p["Kd"]*ifd

    def evaluate(self, t, x, u, mode=None):
        p = self.parameters
        vm, ll, vr_state, ve_state, vfe_lag = x
        ve = max(ve_state, 0.0)
        ifd = u["Ifd"]
        vfe = self._vfe(ve, ifd)
        vf, dlag = lag(vfe, vfe_lag, p["Tf"])
        vr, dvm, dll, dvr = self._regulator(
            vm, ll, vr_state, u, p["Vrmin"], p["Vrmax"],
            p["Kf"]*(vfe-vf)/p["Tf"] if p["Tf"] else 0.0,
            mode=mode[0] if mode is not None else None)
        dve = non_windup(ve_state, (vr-vfe)/p["Te"], 0.0, math.inf,
                         mode[1] if mode is not None else None)
        efd = _bridge_voltage(ve, p["Kc"]*max(ifd, 0.0))
        return {"Efd": efd}, np.array([dvm, dll, dvr, dve, dlag])

    def initialize(self, known):
        p = self.parameters
        efd, ifd = float(known["Efd"]), float(known["Ifd"])
        if not math.isfinite(efd) or efd < 0 or not math.isfinite(ifd):
            raise ValueError(f"{self.relative_path}: AC1A requires finite Ifd and nonnegative Efd")
        # For zero Efd the bridge is non-conducting. Choose the Ve=0 equilibrium.
        ve = _bridge_inverse(efd, p["Kc"]*max(ifd, 0.0)) if efd else 0.0
        vr = self._vfe(ve, ifd)
        if not p["Vrmin"] <= vr <= p["Vrmax"]:
            raise ValueError(f"{self.relative_path}: load-flow field voltage is outside Vr limits")
        u, error = self._initial_error(known, vr)
        return self.equilibrium(np.array([u["Vt"], error, vr, ve, vr]), u)

    def project_state(self, x, inputs=None):
        p = self.parameters
        vm, ll, vr, ve, vfe = x
        return np.array([vm, ll, clip(vr, p["Vrmin"], p["Vrmax"]), max(ve, 0.0), vfe])

    def limit_modes(self, x, ifd):
        return super().limit_modes(x, ifd), (x[3] <= 0.0, False)


class AC4A(_ACRegulator):
    """IEEE 421.5-2016 §7.8–7.9 Fig. 12 with AC4A connections.

    Original AC4A diagram: IEEE 421.5-2005 §6.4 Fig. 6-4. Mode 1
    commutation is represented by Vrmax - Kc*Ifd. Annex E Fig. E.4
    gives regulator non-windup. The independently regulated alternator
    is implicit in this model.
    """
    defaults = _ACRegulator.defaults | dict(Vimin=-0.1, Vimax=0.1)
    state_names = ("Vmeas", "Vlag", "Vr")
    n_states = len(state_names)

    def __init__(self, object_id, relative_path, parameters=None):
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if not p["Vimin"] < p["Vimax"]:
            raise ValueError(f"{relative_path}: reversed input voltage limits")

    def _upper(self, ifd):
        p = self.parameters
        return max(p["Vrmin"], p["Vrmax"]-p["Kc"]*ifd)

    def evaluate(self, t, x, u, mode=None):
        p = self.parameters
        efd, dvm, dll, dvr = self._regulator(
            *x, u, p["Vrmin"], self._upper(u["Ifd"]), vi_min=p["Vimin"], vi_max=p["Vimax"], mode=mode)
        return {"Efd": efd}, np.array([dvm, dll, dvr])

    def initialize(self, known):
        p = self.parameters
        efd = float(known["Efd"])
        if not p["Vrmin"] <= efd <= self._upper(float(known["Ifd"])):
            raise ValueError(f"{self.relative_path}: load-flow field voltage is outside Vr limits")
        u, error = self._initial_error(known, efd)
        if not p["Vimin"] <= error <= p["Vimax"]:
            raise ValueError(f"{self.relative_path}: load-flow voltage error is outside Vi limits")
        return self.equilibrium(np.array([u["Vt"], error, efd]), u)

    def project_state(self, x, inputs):
        vm, ll, vr = x
        return np.array([vm, ll, clip(vr, self.parameters["Vrmin"], self._upper(inputs["Ifd"]))])
