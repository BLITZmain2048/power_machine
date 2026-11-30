"""Analytical and hybrid tests for the public native control models."""
import math

import numpy as np
from numpy.polynomial import Polynomial as Poly
import pytest

from power_machine.dynamics.avr_ac import AC1A, AC4A, rectifier_factor
from power_machine.dynamics.native_registry import STANDARD_CONTROL_MODELS
from power_machine.dynamics.protection_vf import VFROCOF
from power_machine.dynamics.pss_native import PSS2B
from power_machine.dynamics.wecc_standard import REGC_A, REEC_B


def step_response(numerator, denominator, times):
    """Inverse Laplace transform of G(s)/s for the tests' distinct poles."""
    step_den = denominator*Poly([0, 1])
    poles = step_den.roots()
    residues = numerator(poles)/step_den.deriv()(poles)
    return np.real(np.exp(np.outer(times, poles))@residues)


def simulate_step(model, x, inputs, output, dt, sample_times):
    def rhs(state):
        return model.evaluate(0.0, state, inputs)[1]

    samples = []
    last_step = 0
    for time in sample_times:
        step = round(time/dt)
        for _ in range(step-last_step):
            a = rhs(x)
            b = rhs(x+dt*a/2)
            c = rhs(x+dt*b/2)
            d = rhs(x+dt*c)
            x = x+dt*(a+2*b+2*c+d)/6
        samples.append(model.evaluate(time, x, inputs)[0][output])
        last_step = step
    return np.array(samples)


def test_standard_native_registry():
    models = [AC1A, AC4A, PSS2B, REGC_A, REEC_B, VFROCOF]
    for name, cls in zip(("AC1A", "AC4A", "PSS2B", "REGC_A", "REEC_B", "V_F_ROCOF"), models):
        assert STANDARD_CONTROL_MODELS[name] is cls
        with pytest.raises(ValueError, match="unknown"):
            cls(name, name, {"missing_name": 1})


def test_ac1a_step_and_gain_including_rate_feedback():
    parameters = dict(Ka=12.0, Ta=0.04, Tb=0.18, Tc=0.05, Ke=1.3, Te=0.31,
                      Kf=0.08, Tf=0.6, Kd=0.0, Kc=0.0, Se1=0.0, Se2=0.0)
    model = AC1A("avr", "avr", parameters)
    x, u = model.initialize(dict(Efd=1.4, Vt=1.0, Ifd=0.8))
    y, dx = model.evaluate(0, x, u)
    assert y["Efd"] == pytest.approx(1.4)
    assert max(abs(dx)) < 1e-8
    size = 0.002
    u["dVref"] = size
    p = model.parameters
    numer = p["Ka"]*Poly([1, p["Tc"]])*Poly([1, p["Tf"]])
    denom = (Poly([1, p["Ta"]])*Poly([1, p["Tb"]])*Poly([1, p["Tf"]])*Poly([p["Ke"], p["Te"]])
             +p["Ka"]*p["Ke"]*Poly([1, p["Tc"]])*Poly([0, p["Kf"]]))
    times = [0.02, 0.08, 0.3, 1.0, 4.0, 24.0]
    observed = (simulate_step(model, x, u, "Efd", 0.002, times)-1.4)/size
    np.testing.assert_allclose(observed, step_response(numer, denom, times), atol=2e-6, rtol=0)
    assert observed[-1] == pytest.approx(p["Ka"]/p["Ke"], rel=1e-4)


def test_ac1a_saturation_rectification_and_anti_windup():
    avr = AC1A("a", "a", dict(Ka=20.0, Vrmin=-1, Vrmax=5, Kd=0.15))
    p = avr.parameters
    assert avr.saturation_drop(p["E1"])/p["E1"] == pytest.approx(p["Se1"])
    assert avr.saturation_drop(p["E2"])/p["E2"] == pytest.approx(p["Se2"])
    for loading, expected in [(0.1, 1-0.1/math.sqrt(3)), (0.6, math.sqrt(0.39)),
                              (0.9, 0.1*math.sqrt(3)), (1.01, 0.0), (-0.1, 1.0)]:
        assert rectifier_factor(loading) == pytest.approx(expected)
    for loading in [0.1, 0.6, 0.9]:
        ve = 2.0
        efd = ve*rectifier_factor(loading)
        x, u = avr.initialize(dict(Efd=efd, Vt=1.0, Ifd=ve*loading/p["Kc"]))
        assert x[3] == pytest.approx(ve, rel=1e-12)
        assert max(abs(avr.evaluate(0, x, u)[1])) < 1e-8
    x, u = avr.initialize(dict(Efd=1.2, Vt=1.0, Ifd=0.8))
    with pytest.raises(ValueError, match="outside Vr limits"):
        avr.initialize(dict(Efd=10.0, Vt=1.0, Ifd=0.8))
    upper = avr.project_state(np.array([*x[:2], 50.0, *x[3:]]))
    lower = avr.project_state(np.array([*x[:2], -50.0, -20.0, x[4]]))
    assert upper[2] == 5.0 and lower[2] == -1.0 and lower[3] == 0.0
    assert avr.evaluate(0, upper, u | {"dVref": 1.0})[1][2] == 0.0
    assert avr.evaluate(0, upper, u | {"dVref": -1.0})[1][2] < 0.0
    y, dlow = avr.evaluate(0, lower, u | {"dVref": -1.0})
    assert dlow[2] == dlow[3] == y["Efd"] == 0.0
    assert avr.evaluate(0, lower, u | {"dVref": 1.0})[1][2] > 0.0


def test_ac4a_step_gain_commutation_and_input_output_limits():
    model = AC4A("a", "a", dict(Ka=15.0, Ta=0.1, Kc=0.25, Vrmax=2.2,
                                Vrmin=-0.5, Vimin=-0.07, Vimax=0.1))
    x, u = model.initialize(dict(Efd=0.9, Vt=1.0, Ifd=1.0))
    p = model.parameters
    assert max(abs(model.evaluate(0, x, u)[1])) < 1e-8
    times = np.array([0.01, 0.1, 0.4, 2.0])
    step = 0.002
    y = simulate_step(model, x, u | {"dVref": step}, "Efd", 0.001, times)
    np.testing.assert_allclose((y-0.9)/step, p["Ka"]*(1-np.exp(-times/p["Ta"])), atol=1e-7)
    assert (y[-1]-0.9)/step == pytest.approx(p["Ka"], abs=1e-6)
    for value, bound in [(10.0, p["Vimax"]), (-10.0, p["Vimin"])]:
        _, derivative = model.evaluate(0, x, u | {"dVref": value})
        assert derivative[2] == pytest.approx((p["Ka"]*bound-x[2])/p["Ta"])
    high = model.project_state(np.r_[x[:2], 100.0], u)
    low = model.project_state(np.r_[x[:2], -100.0], u)
    assert high[2] == pytest.approx(2.2-0.25)
    assert low[2] == -0.5
    # Increasing current moves the ceiling immediately, then projection
    # prevents stored windup when it releases.
    y, delta = model.evaluate(0, high, u | {"dVref": 1.0, "Ifd": 4.0})
    assert y["Efd"] == pytest.approx(1.2)
    assert delta[2] < 0  # With these Vi limits the AVR is already driving inward.
    y, delta = model.evaluate(0, low, u | {"dVref": -1.0})
    assert y["Efd"] == -0.5 and delta[2] == 0.0
    assert model.evaluate(0, low, u | {"dVref": 1.0})[1][2] > 0


@pytest.mark.parametrize("port", ["Vs1", "Vs2"])
def test_pss2b_two_input_steps_and_zero_dc_gain(port):
    model = PSS2B("p", "p", dict(Ks1=1.4, Ks2=0.23, Ks3=1.0, M=1, N=1,
        Tw1=0.4, Tw2=0.7, Tw3=0.55, Tw4=0.0, T6=0.11, T7=0.9,
        T8=0.08, T9=0.21, T1=0.2, T2=0.045, T3=0.12, T4=0.07, T10=0.17, T11=0.13))
    x, u = model.initialize(dict(Vs1=0.0, Vs2=0.8))
    y, dx = model.evaluate(0, x, u)
    assert y["Vst"] == 0.0 and max(abs(dx)) < 1e-8
    p = model.parameters
    lead = Poly([1, p["T8"]])
    lag = Poly([1, p["T9"]])
    if port == "Vs1":
        numerator = lead*Poly([0, p["Tw1"]])*Poly([0, p["Tw2"]])
        denominator = lag*Poly([1, p["Tw1"]])*Poly([1, p["Tw2"]])*Poly([1, p["T6"]])
    else:
        numerator = p["Ks2"]*(p["Ks3"]*lead-lag)*Poly([0, p["Tw3"]])
        denominator = lag*Poly([1, p["Tw3"]])*Poly([1, p["T7"]])
    numerator = p["Ks1"]*numerator*Poly([1, p["T1"]])*Poly([1, p["T3"]])*Poly([1, p["T10"]])
    denominator = denominator*Poly([1, p["T2"]])*Poly([1, p["T4"]])*Poly([1, p["T11"]])
    times = [0., 0.02, 0.1, 0.3, 1.2, 4., 12.]
    step = 0.001
    observed = simulate_step(model, x, u | {port: u[port]+step}, "Vst", 0.004, times)/step
    np.testing.assert_allclose(observed, step_response(numerator, denominator, times), atol=1e-6, rtol=0)
    assert abs(observed[-1]) < 1e-6


def test_pss2b_input_and_output_limits_and_inertia_scaling():
    default = PSS2B("p", "p", inertia_s=4.0)
    assert default.parameters["Ks2"] == default.parameters["T7"]/8
    model = PSS2B("p", "p", dict(Ks1=2.0, M=0, N=0, T6=0, Vs1min=-0.06, Vs1max=0.05,
                                  Vs2min=0.0, Vs2max=0.9, Vst_min=-0.03, Vst_max=0.03))
    x, u = model.initialize(dict(Vs1=0.0, Vs2=0.5))
    for port, limits in [("Vs1", (-0.06, 0.05)), ("Vs2", (0.0, 0.9))]:
        for value, limit in zip((-20.0, 20.0), limits):
            result, derivative = model.evaluate(0, x, u | {port: value})
            expected, bounded = model.evaluate(0, x, u | {port: limit})
            assert result == expected
            np.testing.assert_array_equal(derivative, bounded)
    assert model.evaluate(0, x, u | {"Vs1": 1.0})[0]["Vst"] == 0.03
    assert model.evaluate(0, x, u | {"Vs1": -1.0})[0]["Vst"] == -0.03


def test_regc_linear_response_and_lvpl_lvcm_hvrcl_rates():
    model = REGC_A("g", "g", dict(Tg=0.1, Tfltr=0.04, rrpwr=2.0, Iqrmax=3,
                                 Iqrmin=-4, Iolim=-0.2))
    x, u = model.initialize(dict(Vt=1.0, Ip=0.6, Iq=0.2))
    assert max(abs(model.evaluate(0, x, u)[1])) < 1e-8
    times = np.array([0., 0.01, 0.1, 0.3, 2.])
    expected = 0.05*(1-np.exp(-times/0.1))
    for port, signal in [("Ipcmd", "Ip"), ("Iqcmd", "Iq")]:
        observed = simulate_step(model, x, u | {port: u[port]+0.05}, signal, 0.001, times)
        np.testing.assert_allclose(observed-u[port], expected, atol=1e-9)
        assert (observed[-1]-u[port])/0.05 == pytest.approx(1.0)
    _, rates = model.evaluate(0, x, u | {"Ipcmd": 2.0, "Iqcmd": -3.0})
    assert rates[:2] == pytest.approx([2.0, -3.0])
    _, rates = model.evaluate(0, x, u | {"Iqcmd": 3.0, "Qgen0": -0.2})
    assert rates[1] == 4.0
    _, rates = model.evaluate(0, x, u | {"Iqcmd": 3.0, "Qgen0": 0.0})
    assert rates[1] == pytest.approx(28.0)
    assert model.active_limit(0.2) == 0.0
    assert model.active_limit(0.65) == pytest.approx(0.61)
    assert model.active_limit(1.3) == pytest.approx(1.22)
    assert model.currents([1.0, 0.2, 0.65], 0.6)[0] == pytest.approx(0.305)
    assert model.currents([1.0, 0.2, 0.65], 0.3)[0] == 0.0
    assert model.project_state([1.0, 0.2, 0.4], 0.7)[0] == 0.0
    assert model.currents([0.6, 0.2, 1.0], 1.3)[1] == pytest.approx(0.2-0.7*0.1/1.3)
    assert model.currents([0.6, -0.18, 1.0], 1.7)[1] == pytest.approx(-0.2/1.7)


@pytest.mark.parametrize("flags", [{}, {"PfFlag": 1}, {"Qflag": 1}, {"Qflag": 1, "Vflag": 1}])
def test_reec_modes_equilibrium_and_transfer(flags):
    model = REEC_B("r", "r", dict(Tiq=0.12, Tpord=0.2, Tp=0.16, **flags))
    x, u = model.initialize(dict(Vt=1.01, Pe=0.65, Qgen=0.18))
    y, dx = model.evaluate(0, x, u)
    assert max(abs(dx)) < 1e-8
    assert [y["Ipcmd"], y["Iqcmd"]] == pytest.approx([0.65/1.01, 0.18/1.01])
    times = np.array([0.02, 0.12, 0.4, 3.0])
    delta = 0.06
    expected = delta/1.01*(1-np.exp(-times/0.2))
    observed = simulate_step(model, x, u | {"Pref": u["Pref"]+delta}, "Ipcmd", 0.002, times)
    np.testing.assert_allclose(observed-y["Ipcmd"], expected, atol=1e-9)
    if not flags:
        observed = simulate_step(model, x, u | {"Qext": u["Qext"]+delta}, "Iqcmd", 0.002, times)
        expected = delta/1.01*(1-np.exp(-times/0.12))
        np.testing.assert_allclose(observed-y["Iqcmd"], expected, atol=1e-9)
        assert (observed[-1]-y["Iqcmd"])/delta == pytest.approx(1/1.01)
    if flags.get("PfFlag"):
        observed = simulate_step(model, x, u | {"Pe": u["Pe"]+delta}, "Iqcmd", 0.002, times)
        numerator = Poly([math.tan(u["pfaref"])/u["Vt"]])
        denominator = Poly([1.0, 0.12])*Poly([1.0, 0.16])
        np.testing.assert_allclose(observed-y["Iqcmd"], delta*step_response(numerator, denominator, times), atol=1e-9)


@pytest.mark.parametrize("priority", [0, 1])
def test_reec_capability_dip_freeze_and_power_anti_windup(priority):
    model = REEC_B("r", "r", dict(Pqflag=priority, Imax=1.0, Iqh1=.3, Iql1=-.2,
                                 Kqv=3, dPmax=.8, dPmin=-.7))
    x, u = model.initialize(dict(Vt=1.0, Pe=0.6, Qgen=0.2))
    for q in (-0.8, 0.8):
        ip, iq, ipmax, iqmax = model.limit_currents(0.8, q)
        assert (ip, abs(iq), ipmax, iqmax) == pytest.approx(
            (0.8, 0.6, 1, 0.6) if priority else (0.6, 0.8, 0.6, 1))
        assert math.hypot(ip, iq) == pytest.approx(1.0)
    assert model.limit_currents(-3, 0.1)[0] == 0.0
    assert model.limit_currents(20, 20)[priority] in (0.0, 1.0)
    for vt, injection in ((0.4, 0.3), (1.6, -0.2)):
        trial = x.copy()
        trial[0] = vt
        y, dx = model.evaluate(0, trial, u | {"Vt": vt, "Pref": 2.0, "Qext": 1.0})
        assert y["Voltage_dip"] and y["Iqinj"] == injection
        np.testing.assert_array_equal(dx[2:], 0)
    for power, ramp in [(20, 0.8), (-20, -0.7)]:
        assert model.evaluate(0, x, u | {"Pref": power})[1][2] == ramp
        at_limit = x.copy()
        at_limit[2] = power
        at_limit = model.project_state(at_limit)
        assert model.evaluate(0, at_limit, u | {"Pref": power})[1][2] == 0.0
        assert model.evaluate(0, at_limit, u)[1][2]*power < 0


def test_reec_voltage_pi_limits_and_recovery():
    model = REEC_B("r", "r", dict(Qflag=1, Vflag=1, Pqflag=1, Imax=0.8,
                                 Qmin=-0.3, Qmax=0.3, Vmin=0.95, Vmax=1.05))
    x, u = model.initialize(dict(Vt=1.0, Pe=0.75, Qgen=0.1))
    for sign in (-1, 1):
        at_limit = x.copy()
        at_limit[4] = 1+sign*.05
        at_limit[5] = sign*.8
        y, dx = model.evaluate(0, at_limit, u | {"Qext": 4*sign, "Qgen": 0.0})
        expected, dx2 = model.evaluate(0, at_limit, u | {"Qext": .3*sign, "Qgen": 0.0})
        assert (y, dx.tolist()) == (expected, dx2.tolist())
        assert y["Iqcmd"] == pytest.approx(sign*y["Iqmax"])
        assert dx[4] == dx[5] == 0.0
        recovering, recovery_dx = model.evaluate(0, at_limit, u | {"Qext": -4*sign})
        assert recovery_dx[5]*sign < 0 and recovering["Voltage_dip"] == 0.0


@pytest.mark.parametrize("cascade", [False, True])
def test_reec_voltage_loops_against_closed_loop_transfer(cascade):
    p = dict(Qflag=1, Vflag=int(cascade), Trv=0.0, Kvp=0.8, Kvi=15, Kqp=0.23, Kqi=3)
    reec = REEC_B("r", "r", p)
    voltage0, q0, current0 = 1.0, 0.15, 0.15
    x, u = reec.initialize(dict(Vt=voltage0, Pe=0.6, Qgen=q0))
    # Linearized Thevenin sensitivity and a REGC current lag with inactive limits.
    tg, dv_diq, dq_diq = 0.1, 0.2, voltage0+0.2*current0

    class Loop:
        def evaluate(self, t, x, inputs):
            iq = x[-1]
            v = voltage0+dv_diq*(iq-current0)
            q = q0+dq_diq*(iq-current0)
            y, dx = reec.evaluate(t, x[:-1], inputs | {"Vt": v, "Qgen": q})
            return {"measured": q if cascade else v}, np.r_[dx, (y["Iqcmd"]-iq)/tg]

    s = Poly([0, 1])
    vi = Poly([p["Kvi"], p["Kvp"]])
    if cascade:
        qi = Poly([p["Kqi"], p["Kqp"]])
        num = dq_diq*vi*qi
        den = s*s*(1+tg*s)+vi*(dv_diq*s+dq_diq*qi)
    else:
        num = dv_diq*vi
        den = s*(1+tg*s)+num
    step = 0.001
    times = np.array([0.02, 0.12, 0.4, 1.0, 12.0])
    samples = simulate_step(Loop(), np.r_[x, current0], u | {"Qext": u["Qext"]+step},
                            "measured", 0.004, times)
    gain = (samples-(q0 if cascade else voltage0))/step
    np.testing.assert_allclose(gain, step_response(num, den, times), atol=1e-6, rtol=0)
    assert gain[-1] == pytest.approx(1.0, abs=1e-5)


@pytest.mark.parametrize("kind,threshold,normal,abnormal", [
    ("voltage_low", 0.85, (1.0, 60.0), (0.7, 60.0)),
    ("voltage_high", 1.12, (1.0, 60.0), (1.2, 60.0)),
    ("frequency_low", 59.5, (1.0, 60.0), (1.0, 59.0)),
    ("frequency_high", 60.5, (1.0, 60.0), (1.0, 61.0)),
])
def test_protection_pickup_dropout_time_and_latch(kind, threshold, normal, abnormal):
    model = VFROCOF("r", "r", {kind: [{"threshold": threshold, "delay_s": 0.0705}]})
    model.initialize(*normal)
    assert not model.accept_step(0.0, *normal)
    assert not model.accept_step(0.1, *abnormal)
    assert model.next_event_time(0.1) == pytest.approx(0.1705)
    assert not model.accept_step(0.17, *normal)
    assert model.next_event_time(0.17) is None
    assert not model.accept_step(0.2, *abnormal)
    assert model.accept_step(0.2705, *abnormal)
    assert model.tripped and model.trip_cause == kind+"[0]"
    assert model.trip_time_s == pytest.approx(0.2705)
    assert not model.accept_step(0.28, *normal) and model.tripped


def test_protection_rocof_window_interpolation_low_voltage_and_parallel_stages():
    model = VFROCOF("r", "r", {"rocof_window_s": .12, "rocof": [{"threshold": 1.5, "delay_s": .04}],
        "voltage_low": [{"threshold": .8, "delay_s": .4}, {"threshold": .25, "delay_s": 0.}]})
    model.initialize(1.0, 60.0)
    for t in (0., .03, .07, .1, .13):
        assert not model.accept_step(t, 1.0, 60.0-2*t)
    assert model.rocof_hz_s == pytest.approx(-2.0)
    assert model.next_event_time(.13) == pytest.approx(.17)
    assert not model.accept_step(.16, .28, 52.0)
    assert model.rocof_hz_s is None
    assert model.next_event_time(.16) == pytest.approx(.56)
    assert not model.accept_step(.17, 1.0, 60.0)
    assert model.next_event_time(.17) is None
    for t in (.21, .29, .31):
        assert not model.accept_step(t, 1.0, 60.0+2*(t-.17))
    assert model.rocof_hz_s == pytest.approx(2.0)
    assert model.accept_step(.35, 1.0, 60.36)
    assert model.trip_cause == "rocof[0]"
    model.reset()
    assert model.accept_step(.4, .22, 60.0)
    assert model.trip_cause == "voltage_low[1]"
