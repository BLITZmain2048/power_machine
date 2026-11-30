"""Simplified excitation and incremental steam-turbine governor."""

import math

import numpy as np


class SEXS:
    """Lead-lag compensator and exciter with non-windup field limits."""

    n_states = 2

    def __init__(self, object_id, relative_path, parameters):
        self.object_id = object_id
        self.relative_path = relative_path
        p = {"Xc": 0.0, **parameters}
        self.gain, self.ratio, self.tb, self.te, self.emin, self.emax, self.xc = (
            float(p[key]) for key in ("K", "ratio", "TB", "TE", "Emin", "Emax", "Xc")
        )
        if not (all(math.isfinite(float(value)) for value in p.values())
                and min(self.gain, self.tb, self.te) > 0
                and 0 <= self.ratio <= 1 and self.emin < self.emax):
            raise ValueError(f"{relative_path}: invalid SEXS parameters")

    def measure_voltage(self, voltage, machine_current):
        """Measure terminal voltage with current on the aggregate machine MVA base."""
        return abs(voltage + 1j * self.xc * machine_current)

    def initialize(self, known):
        field = float(known["Efd"])
        if not self.emin <= field <= self.emax:
            raise ValueError(f"{self.relative_path}: initial field voltage outside SEXS limits")
        error = field / self.gain
        return np.array([error, field]), {
            "Vref": known["Vt"] + error - known.get("Vs", 0.0), "dVref": 0.0,
        }

    def evaluate(self, t, state, inputs):
        lag, field = state
        error = inputs["Vref"] + inputs.get("dVref", 0.0) + inputs.get("Vs", 0.0) - inputs["Vt"]
        lead = lag + self.ratio * (error - lag)
        rate = (self.gain * lead - field) / self.te
        if (field <= self.emin and rate < 0) or (field >= self.emax and rate > 0):
            rate = 0.0
        return {"Efd": float(field)}, np.array([(error - lag) / self.tb, rate])

    def project_state(self, state):
        lag, field = state
        return np.array([lag, min(self.emax, max(self.emin, field))])


class TGOV1:
    """Incremental governor on Sn with mechanical output on Pgn."""

    n_states = 2

    def __init__(self, object_id, relative_path, parameters, *, pgn_mw, sn_mva, f_nom_hz):
        self.object_id = object_id
        self.relative_path = relative_path
        p = {"deadband_mhz": 0.0, **parameters}
        self.droop, self.t1, t2, self.t3, deadband, self.limit = (
            float(p[key]) for key in ("R", "T1", "T2", "T3", "deadband_mhz", "increment_limit_pu")
        )
        if not (all(math.isfinite(float(value)) for value in (*p.values(), pgn_mw, sn_mva, f_nom_hz))
                and min(self.droop, self.t1, self.t3, self.limit, pgn_mw, sn_mva, f_nom_hz) > 0
                and 0 <= t2 <= self.t3 and deadband >= 0):
            raise ValueError(f"{relative_path}: invalid TGOV1 parameters or bases")
        self.ratio = t2 / self.t3
        self.deadband = deadband / (1000.0 * f_nom_hz)
        self.base_ratio = sn_mva / pgn_mw

    def initialize(self, known):
        return np.zeros(2), {"pm0": float(known["pm"]), "wref": 1.0}

    def evaluate(self, t, state, inputs):
        valve, lag = state
        speed_error = inputs["w"] - inputs["wref"]
        outside = math.copysign(max(abs(speed_error) - self.deadband, 0.0), speed_error)
        demand = min(self.limit, max(-self.limit, -outside / self.droop))
        pm = inputs["pm0"] + self.base_ratio * (self.ratio * valve + (1 - self.ratio) * lag)
        return {"pm": float(pm)}, np.array([(demand - valve) / self.t1, (valve - lag) / self.t3])

    def project_state(self, state):
        return state
