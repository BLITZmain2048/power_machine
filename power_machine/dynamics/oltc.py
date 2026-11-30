"""Discrete on-load tap control for the native RMS network."""

from dataclasses import dataclass
import cmath
import math

import numpy as np

from power_machine.loadflow import _stamp
from .checkpoint import RuntimeCheckpoint
from .errors import coded_error
from .solver import SolverConvergenceError


TIME_EPS = 1e-12
DEFAULTS = {
    "deadband_pu": None,
    "t1_s": 30.0,
    "t2_s": 10.0,
    "mechanical_s": 0.0,
    "filter_s": 0.0,
    "delay": "definite",
    "block_below_pu": 0.0,
    "ldc_r_pu": 0.0,
    "ldc_x_pu": 0.0,
}
EXPORTED = {
    "deadband_pu": ("deadband_pu", "DB"),
    "t1_s": ("t1_s", "T1"),
    "t2_s": ("t2_s", "T2"),
    "mechanical_s": ("mechanical_s", "Tm"),
    "filter_s": ("filter_s", "Tf"),
    "block_below_pu": ("block_below_pu", "Vblock"),
    "delay": ("delay",),
    "ldc_r_pu": ("ldc_r_pu",),
    "ldc_x_pu": ("ldc_x_pu",),
}


def _invalid(message):
    return coded_error(ValueError, "invalid_oltc_configuration", message)


def _number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _invalid(f"{name} must be a finite number")
    return float(value)


@dataclass(frozen=True)
class TapChannel:
    """Electrical fields for one position and one winding."""

    field: str
    side: int
    minimum: int
    maximum: int
    neutral: int
    step: float
    phase_rad: float

    def ratio(self, position):
        """Return the magnitude of the complex winding multiplier."""
        return abs(1 + (position - self.neutral) * self.step * cmath.exp(1j * self.phase_rad))


def _available_channels(branch):
    """Use the same winding and position interpretation as the branch stamp."""
    tp = branch.get("type_params", {})
    params = branch.get("params", {})
    three = branch["class"] == "ElmTr3"
    specs = []
    for suffix in ("", "2", "3") if three else ("", "2"):
        if suffix and not tp.get("itapch" + suffix):
            continue
        main = tp.get("tap_side")
        side = tp.get("tap_side" + suffix) if three or not suffix else (
            1 - main if main in (0, 1) else None)
        # The two-winding stamp places its second channel opposite the first.
        if not three and suffix and tp.get("tap_side2") not in (None, side):
            continue
        specs.append(("nntap" + suffix, side,
                      tuple(key + suffix for key in ("ntpmn", "ntpmx", "nntap0", "dutap", "phitr"))))
    if three:
        for side, letter in enumerate("hml"):
            specs.append(("n3tap_" + letter, side,
                          tuple(key + letter for key in ("n3tmn_", "n3tmx_", "n3tp0_", "du3tp_", "ph3tr_"))))
    for field, side, (minimum, maximum, neutral, step, phase) in specs:
        if side not in range(3 if three else 2) or field not in params:
            continue
        raw = (params[field], tp.get(minimum), tp.get(maximum), tp.get(neutral), tp.get(step))
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in raw):
            continue
        pos, lo, hi, zero, spacing = map(float, raw)
        if not all(v.is_integer() for v in (pos, lo, hi, zero)) or not lo <= pos <= hi:
            continue
        if spacing == 0 or lo == hi:
            continue
        angle = tp.get(phase, 0.0 if field.startswith("n3tap_") else None)
        channel = TapChannel(field, int(side), int(lo), int(hi), int(zero),
                             spacing / 100, math.radians(_number(angle, phase)))
        # An integral position at the zero of the winding ratio is invalid.
        nearest = min(max(round(zero - math.cos(channel.phase_rad) / channel.step), lo), hi)
        if channel.ratio(nearest) <= 1e-12:
            raise _invalid(f"{branch['id']}: {field} can produce a zero tap ratio")
        yield channel


class TapTimer:
    """First and repeat delays, driven by accepted voltage observations."""

    def __init__(self, target, settings):
        self.target = target
        self.settings = settings
        self.time_s = None
        self.input_pu = None
        self.voltage_pu = None
        self.direction = 0
        self.progress = self.elapsed_s = self.rate = 0.0
        self.repeat = False
        self.mechanical_due_s = None
        self.held_at = None
        self.status = "idle"

    def observe(self, time_s, raw_pu, input_pu, *, available=True):
        """Update the filter and timing only at an accepted time or jump side."""
        h = 0.0 if self.time_s is None else time_s - self.time_s
        tf = self.settings["filter_s"]
        if self.voltage_pu is None or tf == 0.0:
            self.voltage_pu = input_pu
        elif h > 0.0:
            # Exact first-order response to the linear input between samples.
            a = h / tf
            weight = -math.expm1(-a)
            ramp = a * (0.5 - a / 6) if a < 1e-5 else 1 - weight / a
            self.voltage_pu += (self.input_pu - self.voltage_pu) * weight + (input_pu - self.input_pu) * ramp
        self.time_s, self.input_pu = time_s, input_pu
        error = self.target - self.voltage_pu
        band = self.settings["deadband_pu"]
        allowed = available and raw_pu > self.settings["block_below_pu"]
        direction = (1 if error > 0 else -1) if allowed and abs(error) > band + 1e-12 else 0

        if not direction or direction != self.direction:
            self.progress = self.elapsed_s = 0.0
            self.repeat = False
            self.mechanical_due_s = self.held_at = None
        elif self.held_at is None and self.mechanical_due_s is None:
            self.progress = min(1.0, self.progress + self.rate * h)
            self.elapsed_s += h
        if self.held_at is not None and abs(input_pu - self.held_at) >= 1e-5:
            self.held_at = None
        self.direction = direction
        self.rate = 0.0
        if not allowed:
            self.status = "unavailable" if not available else "low_voltage_block"
        elif not direction:
            self.status = "in_band"
        elif self.held_at is not None:
            self.status = "held"
        elif self.mechanical_due_s is not None:
            self.status = "mechanical"
        else:
            self.status = "repeat_delay" if self.repeat else "initial_delay"
            if self.repeat:
                self.rate = 1 / self.settings["t2_s"]
            else:
                multiplier = abs(error) / band if self.settings["delay"] == "inverse" else 1.0
                self.rate = multiplier / self.settings["t1_s"]

    def deadline(self):
        """Next clock boundary extrapolated with the current pickup rate."""
        if self.mechanical_due_s is not None:
            return self.mechanical_due_s
        if self.rate:
            return self.time_s + (1.0 - self.progress) / self.rate
        return None

    def ready(self, now):
        """Return whether a step can be attempted now, starting travel if needed."""
        due = self.deadline()
        if due is None or due > now + TIME_EPS:
            return False
        if self.mechanical_due_s is None and self.settings["mechanical_s"] > 0:
            self.mechanical_due_s = now + self.settings["mechanical_s"]
            self.status = "mechanical"
            return False
        return True

    def finish(self, *, moved):
        """Clear the elapsed time and arm repeat delay or hold at this voltage."""
        self.progress = self.elapsed_s = self.rate = 0.0
        self.mechanical_due_s = None
        if moved:
            self.repeat = True
        else:
            self.held_at = self.input_pu
            self.status = "held"


class TapControl:
    """Bind one timer and its voltage measurement to a transformer channel."""

    def __init__(self, branch, group, buses, defaults, parameters):
        self.branch, self.group = branch, group
        self.object_id = branch["id"]
        self.path = branch.get("path") or branch.get("relative_path") or self.object_id
        fields = parameters.keys() - DEFAULTS.keys() - {"bus_id", "target_pu", "channel"}
        if fields:
            raise _invalid(f"Unknown OLTC parameters: {sorted(fields)}")
        channels = list(_available_channels(branch))
        if "channel" in parameters:
            channels = [c for c in channels if c.field == parameters["channel"]]
        if len(channels) != 1:
            raise _invalid("One unambiguous tap channel with position, step and bounds is required")
        self.channel = channels[0]
        self.terminals = tuple(branch[k] for k in (
            ("bus_from", "bus_to") if group == "branches" else ("bus_hv", "bus_mv", "bus_lv")))
        params = branch["params"]
        self.bus_id = parameters.get("bus_id", branch.get("controlled_bus_id"))
        if not isinstance(self.bus_id, str) or self.bus_id not in buses:
            raise _invalid("An explicit controlled bus ID is required")
        target = _number(parameters.get("target_pu", params.get("usetp")), "target_pu")
        self.settings = {**DEFAULTS, **defaults}
        self.sources = {key: "global_default" if key in defaults else "assumed_default" for key in DEFAULTS}
        for key, names in EXPORTED.items():
            for name in names:
                if params.get(name) is not None:
                    self.settings[key] = params[name]
                    self.sources[key] = f"params.{name}"
                    break
        for key in parameters.keys() & DEFAULTS.keys():
            self.settings[key] = parameters[key]
            self.sources[key] = "transformer_override"
        if self.settings["deadband_pu"] is None:
            self.settings["deadband_pu"] = 0.6 * abs(self.channel.step)
            self.sources["deadband_pu"] = "0.6_times_tap_step"
        if self.settings["delay"] not in ("definite", "inverse"):
            raise _invalid("OLTC delay must be definite or inverse")
        for key in self.settings.keys() - {"delay"}:
            self.settings[key] = _number(self.settings[key], key)
        if (target <= 0 or min(self.settings[k] for k in
                ("deadband_pu", "t1_s", "t2_s")) <= 0 or min(self.settings[k] for k in
                ("mechanical_s", "filter_s", "block_below_pu")) < 0):
            raise _invalid("OLTC target, band and electrical delays must be positive, with nonnegative filter, travel and block threshold")
        self.ldc = complex(self.settings["ldc_r_pu"], self.settings["ldc_x_pu"])
        if self.ldc and self.terminals.count(self.bus_id) != 1:
            raise _invalid("Line drop compensation requires a unique local transformer terminal")
        self.timer = TapTimer(target, self.settings)
        self.initial_position = self.position

    @property
    def position(self):
        """Current integer tap position in the RMS runtime network."""
        return int(self.branch["params"][self.channel.field])

    def measurement(self, network, buses, state, *, compensate=True):
        """Return raw and compensated voltage magnitudes in system p.u."""
        i = network.node_index.get(network.bus_to_node.get(self.bus_id))
        voltage = complex(state.v[i]) if i is not None else 0j
        if self.ldc and compensate and i is not None:
            _, _, stamp = _stamp(self.branch, buses, network.s_base_mva)
            terminals = [network.index_of_bus(bid) for bid in self.terminals]
            outgoing = -(stamp @ state.v[terminals])[self.terminals.index(self.bus_id)]
            return abs(voltage), abs(voltage - self.ldc * outgoing)
        return abs(voltage), abs(voltage)

    def observe(self, network, buses, state):
        active = (self.object_id in network.topology["active"][self.group]
                  and self.bus_id in network.bus_to_node
                  and self.bus_id not in network.deenergized_bus_ids)
        if active:
            # Remote regulation stays within the energized island of the branch.
            island = network.topology["node_to_island"]
            active = island[network.bus_to_node[self.bus_id]] == island[network.bus_to_node[self.terminals[0]]]
        raw, measured = self.measurement(network, buses, state, compensate=active)
        self.timer.observe(state.t, raw, measured, available=active)

    def signals(self):
        """Return position, winding multiplier, filtered voltage and timer channels."""
        return {
            f"{self.path}|s:tap_position|1": self.position,
            f"{self.path}|s:tap_ratio|1": self.channel.ratio(self.position),
            f"{self.path}|s:tap_voltage|p.u.": self.timer.voltage_pu,
            f"{self.path}|s:tap_timer|s": self.timer.elapsed_s,
        }

    def summary(self):
        return {"object_id": self.object_id, "channel": self.channel.field,
                "winding": ("hv", "mv", "lv")[self.channel.side] if self.group == "branches3"
                else ("hv", "lv")[self.channel.side],
                "bus_id": self.bus_id, "target_pu": self.timer.target,
                "initial_position": self.initial_position, "position": self.position,
                "minimum": self.channel.minimum, "maximum": self.channel.maximum,
                "ratio": self.channel.ratio(self.position), "voltage_pu": self.timer.voltage_pu,
                "timer_s": self.timer.elapsed_s, "status": self.timer.status,
                "parameters": self.settings, "parameter_sources": self.sources}


class OLTCBank:
    """Build automatic controls and commit each tap change as a network event."""

    def __init__(self, network, buses, configuration):
        self.network, self.buses = network, buses
        global_config = configuration.get("$oltc", {})
        if not isinstance(global_config, dict) or global_config.keys() - {"enabled", "defaults"}:
            raise _invalid("native_controls.$oltc accepts enabled and defaults")
        self.enabled = global_config.get("enabled", True)
        defaults = global_config.get("defaults", {})
        if type(self.enabled) is not bool or not isinstance(defaults, dict) or defaults.keys() - DEFAULTS.keys():
            raise _invalid("Invalid global OLTC profile")
        self.controls = []
        self.diagnostics = []
        self.movements = []
        for group in ("branches", "branches3"):
            for branch in sorted(network.model.get(group, []), key=lambda row: row["id"]):
                if branch["class"] not in ("ElmTr2", "ElmTr3"):
                    continue
                key = branch["id"]
                explicit = key in configuration
                config = configuration.get(key, {})
                if explicit and (not isinstance(config, dict) or config.keys() != {"oltc"}):
                    raise _invalid(f"{key}: transformer native_controls accepts only oltc")
                settings = config.get("oltc", {})
                if (not isinstance(settings, dict)
                        or settings.keys() - {"model", "enabled", "parameters"}
                        or settings.get("model", "OLTC") != "OLTC"
                        or type(settings.get("enabled", True)) is not bool
                        or not isinstance(settings.get("parameters", {}), dict)):
                    raise _invalid(f"{key}: invalid OLTC slot")
                if not self.enabled or not settings.get("enabled", True):
                    continue
                if branch.get("params", {}).get("ntrcn") != 1 or branch.get("outserv"):
                    if explicit:
                        self.diagnostics.append({"object_id": key, "code": "oltc_inactive",
                                                 "message": "Automatic tap control or transformer is out of service"})
                    continue
                try:
                    control = TapControl(branch, group, buses, defaults, settings.get("parameters", {}))
                except ValueError as exc:
                    if explicit:
                        raise _invalid(f"{key}: {exc}") from exc
                    self.diagnostics.append({"object_id": key, "code": "oltc_missing_data",
                                             "message": str(exc)})
                    continue
                self.controls.append(control)
        self.controls.sort(key=lambda c: c.object_id)

    def observe(self, state):
        for control in self.controls:
            control.observe(self.network, self.buses, state)

    def next_deadline(self, after_s):
        due = (control.timer.deadline() for control in self.controls)
        return min((t for t in due if t is not None and t > after_s + TIME_EPS), default=None)

    def due(self, now):
        return any(t is not None and t <= now + TIME_EPS
                   for t in (control.timer.deadline() for control in self.controls))

    def apply(self, solver, state):
        """Commit eligible transitions in ID order and return the post-event state."""
        checkpoint = RuntimeCheckpoint(self, solver)
        movements = []
        try:
            self.observe(state)
            for control in self.controls:
                if not control.timer.ready(state.t):
                    continue
                state, record = self._move(control, solver, state)
                control.timer.finish(moved=record is not None)
                if record is not None:
                    movements.append(record)
                    self.observe(state)
        except Exception:
            checkpoint.restore()
            raise
        self.movements.extend(movements)
        return state, movements

    def _move(self, control, solver, state):
        position = control.position
        channel, timer = control.channel, control.timer
        candidates = [n for n in (position - 1, position + 1)
                      if channel.minimum <= n <= channel.maximum]
        before = timer.input_pu
        measured = timer.voltage_pu
        error = abs(timer.target - measured)
        checkpoint = RuntimeCheckpoint(solver, state)
        best = None
        failed = 0

        def solve_at(new):
            control.branch["params"][channel.field] = new
            self.network.rebuild()
            solver.refresh_network_indexes()
            return solver.solve_algebraic(state)[0]

        for new in candidates:
            try:
                trial = solve_at(new)
                raw, voltage = control.measurement(self.network, self.buses, trial)
                new_error = abs(timer.target - (measured + voltage - before))
                if (raw > control.settings["block_below_pu"] and new_error < error - 1e-12
                        and (best is None or new_error < best[0] - 1e-12)):
                    best = (new_error, new, voltage)
            except (SolverConvergenceError, FloatingPointError):
                failed += 1
            finally:
                checkpoint.restore()
        if best is None:
            self.diagnostics.append({"time_s": state.t, "object_id": control.object_id,
                                     "code": "oltc_no_admissible_step",
                                     "message": "No available tap improves the voltage error",
                                     "position": position, "failed_trials": failed})
            return state, None
        _, new, voltage = best
        try:
            result = solve_at(new)
            _, local, kcl = solver._evaluate(result.t, result.x, result.z, result.v)
            state_jump = float(np.max(abs(result.x - state.x), initial=0.0))
            residual = float(max(np.max(abs(local), initial=0.0), np.max(abs(kcl), initial=0.0)))
        except Exception:
            checkpoint.restore()
            raise
        return result, {"kind": "tap_change", "time_s": state.t,
                        "object_id": control.object_id, "channel": channel.field,
                        "from_position": position, "to_position": new, "ratio": channel.ratio(new),
                        "controlled_bus_id": control.bus_id, "voltage_before_pu": before,
                        "voltage_after_pu": voltage, "timer_s": timer.elapsed_s,
                        "max_state_jump": state_jump, "max_algebraic_residual_pu": residual}
