"""Continuous block conventions shared by the standard native controls."""
from dataclasses import dataclass
from collections.abc import Mapping
import math
from types import MappingProxyType

import numpy as np


@dataclass(frozen=True)
class Ports:
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]


def clip(value, lower, upper):
    return min(max(value, lower), upper)


def lag(value, state, tau):
    return (state, (value-state)/tau) if tau else (value, 0.0)


def lead_lag(value, state, lead, delay):
    filtered, rate = lag(value, state, delay)
    return filtered+lead*rate, rate


def non_windup(value, rate, lower, upper, mode=None):
    """Use an accepted limit branch during an implicit integration step."""
    at_low, at_high = mode if mode is not None else (value <= lower, value >= upper)
    if (at_low and rate < 0) or (at_high and rate > 0):
        return 0.0
    return rate


class StandardControl:
    """Native model port contract: named parameters, pure trial evaluation."""

    defaults = {}

    def __init__(self, object_id, relative_path, parameters=None):
        self.object_id, self.relative_path = object_id, relative_path
        if parameters is None:
            parameters = {}
        if not isinstance(parameters, Mapping):
            raise ValueError(f"{relative_path}: expected named parameters")
        unknown = parameters.keys() - self.defaults.keys()
        if unknown:
            raise ValueError(f"{relative_path}: unknown parameters {sorted(unknown)}")
        values = {}
        for key, value in (self.defaults | dict(parameters)).items():
            if not isinstance(value, (int, float, np.integer, np.floating)) or isinstance(value, bool) or not math.isfinite(value):
                raise ValueError(f"{relative_path}: {key} must be a finite number")
            values[key] = float(value)
        self.parameters = MappingProxyType(values)

    def equilibrium(self, state, inputs):
        outputs, derivative = self.evaluate(0.0, state, inputs)
        if (not all(map(math.isfinite, outputs.values()))
                or not np.isfinite(derivative).all()
                or max(abs(derivative), default=0.0) >= 1e-8):
            raise ValueError(f"{self.relative_path}: no equilibrium with these references and limits")
        return state, inputs

    def accept_step(self, t, state, inputs):
        return self.evaluate(t, state, inputs)

    def next_event_time(self, after_s):
        return None
