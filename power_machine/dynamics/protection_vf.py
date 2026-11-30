"""Accepted-sample voltage, frequency and ROCOF generator protection."""
from collections import deque
import math


class VFROCOF:
    """Generic RMS definite-time relay.

    IEEE 1547-2018 §§6.4.1, 6.5.1 (Tables 11–13 and 18, Figs. H.7–H.10)
    motivates independently timed V/f stages. §6.5.2.5 Table 21
    specifies ROCOF ride-through and averaging, not a mandatory trip threshold.
    Chile CNE NTSyCS, Jan 2026 robustness annex Art. 3-11, uses endpoint
    difference over a window for its system analysis. Settings are explicit.
    """

    kinds = ("voltage_low", "voltage_high", "frequency_low", "frequency_high", "rocof")
    n_states = 0
    state_names = ()

    def __init__(self, object_id, relative_path, parameters=None):
        self.object_id, self.relative_path = object_id, relative_path
        p = dict(parameters or {})
        unknown = p.keys() - {*self.kinds, "rocof_window_s", "frequency_min_voltage_pu"}
        if unknown:
            raise ValueError(f"{relative_path}: unknown protection settings {sorted(unknown)}")
        self.rocof_window_s = float(p.get("rocof_window_s", 0.1))
        self.frequency_min_voltage_pu = float(p.get("frequency_min_voltage_pu", 0.3))
        if (not math.isfinite(self.rocof_window_s) or self.rocof_window_s < 0.1
                or not math.isfinite(self.frequency_min_voltage_pu) or self.frequency_min_voltage_pu < 0):
            raise ValueError(f"{relative_path}: invalid frequency gate or ROCOF window (<0.1 s)")
        self.stages = []
        for kind in self.kinds:
            for index, stage in enumerate(p.get(kind, ())):
                if set(stage) != {"threshold", "delay_s"}:
                    raise ValueError(f"{relative_path}: stages require threshold and delay_s")
                threshold, delay = float(stage["threshold"]), float(stage["delay_s"])
                if not math.isfinite(threshold) or not math.isfinite(delay) or threshold <= 0 or delay < 0:
                    raise ValueError(f"{relative_path}: invalid {kind} stage")
                self.stages.append((kind, index, threshold, delay))
        self.reset()

    def reset(self):
        self.deadlines = [None]*len(self.stages)
        self.trip_cause = self.trip_time_s = self.rocof_hz_s = None
        self._history = deque()
        self._last_time = None

    @property
    def tripped(self):
        return self.trip_cause is not None

    def _rocof(self, t, f_hz):
        history = self._history
        if f_hz is None:
            history.clear()
            return None
        if history and history[-1][0] == t:
            history[-1] = (t, f_hz)
        else:
            history.append((t, f_hz))
        edge = t-self.rocof_window_s
        while len(history) >= 2 and history[1][0] <= edge:
            history.popleft()
        first, f0 = history[0]
        if edge < first-1e-12 or len(history) < 2:
            return None
        second, f1 = history[1]
        earlier = f0+(f1-f0)*(edge-first)/(second-first)
        return (f_hz-earlier)/self.rocof_window_s

    def _pickups(self, voltage_pu, f_hz, rocof):
        for kind, index, threshold, delay in self.stages:
            if kind.startswith("voltage"):
                value = voltage_pu
            elif kind.startswith("frequency"):
                value = f_hz if voltage_pu > self.frequency_min_voltage_pu else None
            else:
                value = None if rocof is None else abs(rocof)
            pickup = value is not None and (value < threshold if kind.endswith("low") else value > threshold)
            yield kind, index, delay, pickup

    def initialize(self, voltage_pu, frequency_hz):
        if (not math.isfinite(voltage_pu) or voltage_pu <= 0
                or not math.isfinite(frequency_hz) or frequency_hz <= 0):
            raise ValueError(f"{self.relative_path}: invalid load-flow voltage or frequency")
        if any(row[-1] for row in self._pickups(voltage_pu, frequency_hz, 0.0)):
            raise ValueError(f"{self.relative_path}: protection already picked up at load flow")
        self.reset()

    def accept_step(self, t, voltage_pu, frequency_hz=None):
        """Commit a sample. Return True only on the first trip."""
        if (not math.isfinite(t) or not math.isfinite(voltage_pu) or voltage_pu < 0
                or (frequency_hz is not None and not math.isfinite(frequency_hz))):
            raise ValueError(f"{self.relative_path}: invalid protection sample")
        if self._last_time is not None and t < self._last_time:
            raise ValueError(f"{self.relative_path}: protection sample is out of time order")
        if self.tripped:
            return False
        self._last_time = t
        f = frequency_hz if voltage_pu > self.frequency_min_voltage_pu else None
        self.rocof_hz_s = self._rocof(t, f)
        expired = []
        for i, (kind, index, delay, pickup) in enumerate(self._pickups(voltage_pu, f, self.rocof_hz_s)):
            if not pickup:
                self.deadlines[i] = None
                continue
            if self.deadlines[i] is None:
                self.deadlines[i] = t+delay
            if t >= self.deadlines[i]-1e-12:
                expired.append((self.deadlines[i], i, kind, index))
        if not expired:
            return False
        _, _, kind, index = min(expired)
        self.trip_cause, self.trip_time_s = f"{kind}[{index}]", t
        return True

    def next_event_time(self, after_s):
        if self.tripped:
            return None
        return min((d for d in self.deadlines if d is not None and d > after_s+1e-12), default=None)
