"""WECC second-generation PV converter and electrical controls."""
import math

import numpy as np

from .standard_blocks import Ports, StandardControl, clip, lag, non_windup


def _ramp_fraction(value, start, end):
    return clip((value-start)/(end-start), 0.0, 1.0)


class REGC_A(StandardControl):
    """WECC REMTF PV specification (Sep 2012), §§3.2–3.5 Fig. 2.

    Uses the Jan 2014 Second Generation Wind Turbine Model Specification
    §3.2 Fig. 3-1 and Appendix A network interface. The HV correction is
    algebraic in terminal voltage for the Newton residual. Iqcmd and Iq
    are positive for Q injection; the phasor current uses Ip - j*Iq.
    """

    defaults = dict(Tg=0.02, Tfltr=0.02, Lvplsw=1, Lvpl1=1.22, Zerox=0.4, Brkpt=0.9,
                    rrpwr=10.0, Volim=1.2, Iolim=-1.3, Khv=0.7, lvpnt0=0.4, lvpnt1=0.8,
                    Iqrmax=999.0, Iqrmin=-999.0)
    ir = Ports(("Vt", "Ipcmd", "Iqcmd", "Qgen0"), ("Ip", "Iq"))
    state_names = ("Ip_lag", "Iq_lag", "Vlvpl")
    n_states = len(state_names)

    def __init__(self, object_id, relative_path, parameters=None):
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if (p["Tg"] <= 0 or min(p["Tfltr"], p["Khv"], p["Lvpl1"]) < 0
                or p["Volim"] <= 0 or p["Iolim"] > 0 or p["Lvplsw"] not in (0, 1)
                or p["rrpwr"] <= 0 or not p["Iqrmin"] <= 0 <= p["Iqrmax"]
                or not 0 <= p["Zerox"] < p["Brkpt"] or not 0 <= p["lvpnt0"] < p["lvpnt1"]):
            raise ValueError(f"{relative_path}: invalid REGC_A parameters or limits")

    def active_limit(self, v_filtered):
        p = self.parameters
        return (p["Lvpl1"]*_ramp_fraction(v_filtered, p["Zerox"], p["Brkpt"])
                if p["Lvplsw"] else math.inf)

    def currents(self, x, vt):
        p = self.parameters
        ip, iq, vf = x
        lvpl = self.active_limit(vf if p["Tfltr"] else vt)
        ip = clip(ip, 0.0, lvpl)*_ramp_fraction(vt, p["lvpnt0"], p["lvpnt1"])
        q_correction = p["Khv"]*max(vt-p["Volim"], 0.0)
        if vt > 0:
            iq = max(vt*iq-q_correction, p["Iolim"])/vt
        return ip, iq

    def evaluate(self, t, x, u, *, mode=None):
        p = self.parameters
        ip, iq, vf = x
        vt = u["Vt"]
        filtered, dv = lag(vt, vf, p["Tfltr"])
        limit = self.active_limit(filtered)
        dp = non_windup(ip, min((u["Ipcmd"]-ip)/p["Tg"], p["rrpwr"]), 0.0, limit, mode)
        # The figure defines rate limits for electrical quadrature current -Iq.
        dq = (u["Iqcmd"]-iq)/p["Tg"]
        q_initial = u["Qgen0"]
        if q_initial > 0:
            dq = max(dq, -p["Iqrmax"])
        elif q_initial < 0:
            dq = min(dq, -p["Iqrmin"])
        out_p, out_q = self.currents(x, vt)
        return {"Ip": out_p, "Iq": out_q}, np.array([dp, dq, dv])

    def initialize(self, known):
        vt, ip, iq = (float(known[k]) for k in ("Vt", "Ip", "Iq"))
        p = self.parameters
        if (vt <= 0 or vt < p["lvpnt1"] or (p["Khv"] and vt > p["Volim"])
                or not 0 <= ip <= self.active_limit(vt) or iq*vt < p["Iolim"]):
            raise ValueError(f"{self.relative_path}: load flow outside the REGC_A normal current envelope")
        u = dict(Vt=vt, Ipcmd=ip, Iqcmd=iq, Qgen0=vt*iq)
        return self.equilibrium(np.array([ip, iq, vt]), u)

    def project_state(self, x, vt):
        ip, iq, vf = x
        return np.array([clip(ip, 0.0, self.active_limit(vf if self.parameters["Tfltr"] else vt)),
                         iq, vf])

    def limit_modes(self, x, vt):
        return x[0] <= 0.0, x[0] >= self.active_limit(x[2] if self.parameters["Tfltr"] else vt)


class REEC_B(StandardControl):
    """WECC REMTF PV specification (Sep 2012), §§3.2–3.5 Fig. 3.

    Uses the original constant current circle. Local PF uses a signed
    power factor angle, Q uses Qext in power units, and pure V control
    uses Qext in voltage units (the Vflag=0, Qflag=1 path in Fig. 3).
    """

    defaults = dict(PfFlag=0, Vflag=0, Qflag=0, Pqflag=0, Trv=0.02, Tp=0.02,
                    Vdip=0.90, Vup=1.10, Vref0=0.0, dbd1=-0.05, dbd2=0.05, Kqv=2.0,
                    Iqh1=1.0, Iql1=-1.0, Qmin=-0.5, Qmax=0.5, Vmin=0.85, Vmax=1.15,
                    Kqp=1.0, Kqi=5.0, Kvp=1.0, Kvi=10.0, Tiq=0.02, Tpord=0.02,
                    Pmin=0.0, Pmax=1.0, dPmin=-999.0, dPmax=999.0, Imax=1.2)
    ir = Ports(("Vt", "Pe", "Qgen", "Pref", "Qext", "pfaref", "Vref0"), ("Ipcmd", "Iqcmd"))
    state_names = ("Vt_filt", "Pe_filt", "Pord", "Iq_lag", "Qint", "Vint")
    n_states = len(state_names)

    def __init__(self, object_id, relative_path, parameters=None):
        super().__init__(object_id, relative_path, parameters)
        p = self.parameters
        if (any(p[k] not in (0, 1) for k in ("PfFlag", "Vflag", "Qflag", "Pqflag"))
                or min(p["Trv"], p["Tp"], p["Kqv"], p["Kqp"], p["Kqi"], p["Kvp"], p["Kvi"],
                       p["Vref0"]) < 0
                or min(p["Tpord"], p["Tiq"], p["Imax"]) <= 0
                or not 0 <= p["Vdip"] < p["Vup"] or not p["dbd1"] <= 0 <= p["dbd2"]
                or not p["Iql1"] <= 0 <= p["Iqh1"] or p["Qmin"] >= p["Qmax"]
                or not 0 < p["Vmin"] < p["Vmax"] or not 0 <= p["Pmin"] < p["Pmax"]
                or not p["dPmin"] <= 0 <= p["dPmax"]):
            raise ValueError(f"{relative_path}: invalid REEC_B parameters or limits")
        if p["PfFlag"] and p["Qflag"]:
            raise ValueError(f"{relative_path}: local PF requires Qflag=0")

    def voltage_dip(self, vt):
        p = self.parameters
        return vt < p["Vdip"] or vt > p["Vup"]

    def limit_currents(self, ip, iq):
        p = self.parameters
        radius = p["Imax"]
        if p["Pqflag"]:
            ip = clip(ip, 0.0, radius)
            iqmax = math.sqrt(max(0.0, (radius-ip)*(radius+ip)))
            return ip, clip(iq, -iqmax, iqmax), radius, iqmax
        iq = clip(iq, -radius, radius)
        ipmax = math.sqrt(max(0.0, (radius-iq)*(radius+iq)))
        return clip(ip, 0.0, ipmax), iq, ipmax, radius

    def evaluate(self, t, x, u, *, dip=None, mode=None):
        p = self.parameters
        vf, pef, power, iq_lag, qint, vint = x
        vt, dv = lag(u["Vt"], vf, p["Trv"])
        pe, dpe = lag(u["Pe"], pef, p["Tp"])
        denom = max(vt, 0.01)
        if dip is None:
            dip = self.voltage_dip(u["Vt"])
        err_inj = u["Vref0"]-vt
        iqinj = (clip(p["Kqv"]*(err_inj-clip(err_inj, p["dbd1"], p["dbd2"])),
                      p["Iql1"], p["Iqh1"]) if dip else 0.0)
        demand = pe*math.tan(u["pfaref"]) if p["PfFlag"] else u["Qext"]
        dp = clip((u["Pref"]-power)/p["Tpord"], p["dPmin"], p["dPmax"])
        dp = non_windup(power, dp, p["Pmin"], p["Pmax"], mode)
        active = clip(power, p["Pmin"], p["Pmax"])/denom
        dq = d_qint = d_vint = 0.0
        if p["Qflag"]:
            vref = demand
            if p["Vflag"]:
                q_error = clip(demand, p["Qmin"], p["Qmax"])-u["Qgen"]
                vref = qint+p["Kqp"]*q_error
                d_qint = non_windup(vref, p["Kqi"]*q_error, p["Vmin"], p["Vmax"])
            v_error = clip(vref, p["Vmin"], p["Vmax"])-vt
            reactive = vint+p["Kvp"]*v_error
            _, _, _, available = self.limit_currents(active, 0.0)
            d_vint = non_windup(reactive, p["Kvi"]*v_error, -available, available)
            d_qint = non_windup(reactive, d_qint, -available, available)
            reactive = clip(reactive, -available, available)
        else:
            reactive = iq_lag
            dq = (demand/denom-iq_lag)/p["Tiq"]
        ip, iq, ipmax, iqmax = self.limit_currents(active, reactive+iqinj)
        return ({"Ipcmd": ip, "Iqcmd": iq, "Ipmax": ipmax, "Iqmax": iqmax,
                 "Iqmin": -iqmax, "Iqinj": iqinj, "Voltage_dip": float(dip), "Vt_filt": vt},
                np.array([dv, dpe, *([0.0]*4 if dip else (dp, dq, d_qint, d_vint))]))

    def initialize(self, known):
        p = self.parameters
        vt, power, q = (float(known[k]) for k in ("Vt", "Pe", "Qgen"))
        if (not math.isfinite(vt) or self.voltage_dip(vt) or vt <= 0.01
                or not p["Pmin"] <= power <= p["Pmax"]
                or math.hypot(power, q) > p["Imax"]*vt+1e-12):
            raise ValueError(f"{self.relative_path}: load flow outside the REEC_B normal current envelope")
        if (p["PfFlag"] and power == 0 and q != 0
                or p["Qflag"] and not p["Vmin"] <= vt <= p["Vmax"]
                or p["Qflag"] and p["Vflag"] and not p["Qmin"] <= q <= p["Qmax"]):
            raise ValueError(f"{self.relative_path}: load flow incompatible with the REEC_B mode")
        voltage_only = p["Qflag"] and not p["Vflag"]
        u = dict(Vt=vt, Pe=power, Qgen=q, Pref=power, Qext=vt if voltage_only else q,
                 pfaref=math.atan2(q, power), Vref0=p["Vref0"] or vt)
        for name in ("Pref", "Qext", "pfaref", "Vref0"):
            if name in known:
                u[name] = float(known[name])
        if not all(map(math.isfinite, u.values())) or abs(u["pfaref"]) > math.pi/2:
            raise ValueError(f"{self.relative_path}: invalid REEC_B references")
        state = np.array([vt, power, power, q/vt, vt, q/vt])
        result, _ = self.evaluate(0.0, state, u)
        if abs(result["Ipcmd"]-power/vt) > 1e-10 or abs(result["Iqcmd"]-q/vt) > 1e-10:
            raise ValueError(f"{self.relative_path}: cannot recover load-flow current")
        return self.equilibrium(state, u)

    def project_state(self, x):
        p = self.parameters
        x = x.copy()
        x[2] = clip(x[2], p["Pmin"], p["Pmax"])
        return x

    def limit_modes(self, x):
        return x[2] <= self.parameters["Pmin"], x[2] >= self.parameters["Pmax"]
