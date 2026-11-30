"""Named native ports for the existing continuous IEEE PSS2B realization."""
from dataclasses import asdict
import math

from .pss2b import PSS2B as _ContinuousPSS2B, PSS2BParameters
from .standard_blocks import Ports, StandardControl, clip


class PSS2B(StandardControl):
    """IEEE 421.5-2016 §9.4–9.5, Fig. 32 with the PSS2B blocks.

    Original diagram: IEEE 421.5-2005 §8.2 Fig. 8-2. For the equivalent
    mechanical-power input set Ks2=T7/(2H), Ks3=1, Tw1=Tw3, Tw2=T7,
    Tw4=T6=0. Then the sum entering the ramp-tracking filter represents
    W1*T7/(2H)/(1+s*T7) times (2H*s*Vs1 + Vs2), using the linear swing
    equation without damping and electrical losses. This is the filtered
    equivalent mechanical power, with no free-running integrator pole.
    Vs1 is speed deviation and Vs2 is generated electrical power, both
    on the machine bases.
    """

    ir = Ports(("Vs1", "Vs2"), ("Vst",))
    defaults = asdict(PSS2BParameters(T6=0.0, T7=2.0, M=5)) | {
        "Vs1min": -99.0, "Vs1max": 99.0, "Vs2min": -99.0, "Vs2max": 99.0,
    }

    def __init__(self, object_id, relative_path, parameters=None, *, inertia_s=None):
        parameters = dict(parameters or {})
        if "Ks2" not in parameters and inertia_s is not None:
            parameters["Ks2"] = parameters.get("T7", self.defaults["T7"])/(2*inertia_s)
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if p["Vs1min"] >= p["Vs1max"] or p["Vs2min"] >= p["Vs2max"]:
            raise ValueError(f"{relative_path}: reversed input limits")
        kwargs = {k: p[k] for k in PSS2BParameters.__dataclass_fields__}
        for order in ("M", "N"):
            if not kwargs[order].is_integer():
                raise ValueError(f"{relative_path}: PSS2B {order} must be an integer")
            kwargs[order] = int(kwargs[order])
        self._core = _ContinuousPSS2B(PSS2BParameters(**kwargs))
        self.n_states = self._core.n_states
        self.state_names = (
            "wash_speed1", "wash_speed2", "speed_lag", "wash_power1", "wash_power2", "power_lag",
            *(f"ramp{i+1}" for i in range(len(self._core.ramp))),
            "phase1", "phase2", "phase3",
        )

    def _limited_inputs(self, inputs):
        p = self.parameters
        values = tuple(float(inputs[name]) for name in self.ir.inputs)
        if not all(map(math.isfinite, values)):
            raise ValueError(f"{self.relative_path}: PSS2B inputs must be finite")
        return tuple(clip(value, p[name+"min"], p[name+"max"])
                     for name, value in zip(self.ir.inputs, values))

    def initialize(self, known):
        inputs = {name: float(known[name]) for name in self.ir.inputs}
        state = self._core.init(*self._limited_inputs(inputs))
        return self.equilibrium(state, inputs)

    def evaluate(self, t, x, u):
        output, derivative = self._core.evaluate(x, *self._limited_inputs(u))
        return {"Vst": output}, derivative
