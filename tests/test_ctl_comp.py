"""Synthetic frame graphs, including operating points from bundled IEEE 39."""

import numpy as np
import pytest

from power_machine.benchmarks.ieee39_dynamics import ClassicalSystem
from power_machine.dynamics.frames import FrameAdapterRegistry, FrameError, NativeBlock

from test_frames import Synthetic


def test_grouped_wire_discards_only_members_without_consumers():
    s = Synthetic()
    root = s.frame("F", "u;ignored", "y")
    block = s.dsl("gain", "a", "b", [], ["b=2*a"])
    slot = s.slot("F", "gain", "a;skip", "b,missing")
    s.comp("C", "F", [slot], [block])
    s.wire("F", root, slot, sc=1)
    s.wire("F", slot, root, tc=2)
    frame = s.cat.compile_frame("C")
    assert frame.evaluate(0., [], {"u": .5})[0] == {"y": 1.}
    assert [(d.code, d.composite, d.element, d.port) for d in frame.diagnostics] == [
        ("unused_slot_input", "C", "gain", "skip"),
        ("unconsumed_wire", "C", "gain", "skip"),
    ]
    assert frame.diagnostics[1].wire == "F/w1"

    s.cat.attributes["F/w2"]["inodfrom"] = 1
    with pytest.raises(FrameError, match="Missing producer gain:missing"):
        s.cat.compile_frame("C")


def test_required_input_cannot_be_supplied_by_unused_slot_member():
    s = Synthetic()
    root = s.frame("F", "u")
    block = s.dsl("gain", "a", "b", [], ["b=2*a"])
    slot = s.slot("F", "gain", "wrong", "b")
    s.comp("C", "F", [slot], [block])
    s.wire("F", root, slot, sc=1)
    with pytest.raises(FrameError, match="Missing producer for required input gain:a"):
        s.cat.compile_frame("C")


def test_dsl_input_can_start_from_explicit_initializer_in_macro():
    s = Synthetic()
    root = s.frame("F", outputs="y")
    dsl = s.obj("D", "BlkDef", sInput="u", sOutput="y")
    macro_type = s.obj("Macro", "BlkDef", sInput="a", sOutput="b",
                        sAddEquat=["inc(a)=0.4", "b=2*a"])
    macro = s.obj("D/macro", "BlkRef", "D", typ_id=macro_type, sParams=[], sStates=[])
    s.wire("D", dsl, macro, sc=1)
    s.wire("D", macro, dsl, tc=2)
    block = s.obj("block", "ElmDsl", typ_id=dsl, parnam=[], params=[])
    slot = s.slot("F", "block", inputs="u", outputs="y")
    s.comp("C", "F", [slot], [block])
    s.wire("F", slot, root, tc=2)
    frame = s.cat.compile_frame("C")
    x, u = frame.initialize({})
    assert frame.initial_residual == 0.
    assert frame.evaluate(1., x, u)[0] == {"y": .8}


def test_registry_is_local_and_explicit_path_takes_precedence():
    s = Synthetic()
    root = s.frame("F", outputs="y")
    meter = s.obj("meter", "StaVmea")
    slot = s.slot("F", "meter", outputs="u")
    s.comp("C", "F", [slot], [meter])
    s.wire("F", slot, root, tc=2)

    def adapter(value):
        return NativeBlock((), ("u",), 0, lambda t, x, u: ({"u": value}, []),
                           lambda k: (np.empty(0), {"u": value}))

    def factory(context):
        assert (context.catalog, context.composite, context.slot, context.path) == (
            s.cat, "C", "F/meter", "meter")
        return adapter(1.)

    registry = FrameAdapterRegistry()
    registry.register("StaVmea", factory)
    frame = s.cat.compile_frame("C", registry=registry)
    assert frame.evaluate(0., [], {})[0] == {"y": 1.}
    frame = s.cat.compile_frame("C", registry=registry, adapters={"meter": adapter(2.)})
    assert frame.evaluate(0., [], {})[0] == {"y": 2.}
    with pytest.raises(FrameError, match="Explicit network/native adapter"):
        s.cat.compile_frame("C")


def test_partial_graph_uses_wired_state_output_after_start():
    s = Synthetic()
    root = s.frame("F", outputs="y")
    graph = s.obj("Graph", "BlkDef", sInput="u", sOutput="y", sStates="X",
                  sAddEquat=["inc(y)=0"])
    leaf = s.obj("Leaf", "BlkDef", sInput="u", sOutput="y", sStates="x",
                 sAddEquat=["y=x", "x.=u-x"])
    macro = s.obj("Graph/leaf", "BlkRef", "Graph", typ_id=leaf, sParams=[], sStates="X")
    s.wire("Graph", graph, macro, sc=1)
    s.wire("Graph", macro, graph, tc=2)
    lag = s.obj("lag", "ElmDsl", typ_id=graph, parnam=[], params=[])
    gain = s.dsl("gain", "u", "y", [], ["y=u"])
    a = s.slot("F", "lag", "u", "y")
    b = s.slot("F", "gain", "u", "y")
    s.comp("C", "F", [a, b], [lag, gain])
    s.wire("F", a, b)
    s.wire("F", b, a)
    s.wire("F", a, root, tc=2)
    frame = s.cat.compile_frame("C")
    frame.blocks["lag"].initialize({})
    y, dx = frame.evaluate(0., [2.], {})
    assert y == {"y": 2.}
    assert dx.tolist() == [0.]


@pytest.fixture(scope="module")
def classical():
    return ClassicalSystem.from_files()


@pytest.mark.parametrize("index", range(10), ids=[f"G{i}" for i in range(30, 40)])
def test_each_ieee39_synthetic_frame_at_load_flow(classical, index, record_property):
    gen = classical.gen_ids[index]
    voltage = classical.lf_voltages[classical.generators[index]["bus"]]
    emf = classical.emf_magnitude_pu[index]
    reactance = classical.xd_prime_system_pu[index]
    inertia = classical.h_system_s[index]
    initial = classical.initial_state[:, index]
    pm = classical.pm_system_pu[index]

    def outputs(t, x, u):
        internal = emf*np.exp(1j*x[0])
        current = (internal-voltage)/(1j*reactance)
        return {"pe": (voltage*current.conjugate()).real, "w": x[1]}

    def run(t, x, u):
        y = outputs(t, x, u)
        return y, np.array([2*np.pi*classical.f_nom_hz*(x[1]-1.), (u["pm"]-y["pe"])/(2*inertia)])

    def start(known):
        return initial.copy(), {"pm": pm, **outputs(0., initial, {})}

    s = Synthetic()
    s.frame("F")
    machine = s.obj(gen, "ElmSym")
    governor = s.dsl("gov", "w,pref", "p", "x",
                     ["p=x", "x.=pref-(w-1)-x", "inc(x)=p", "inc(pref)=p"])
    ms = s.slot("F", "machine", "pm", "pe,w")
    gs = s.slot("F", "governor", "w", "p")
    s.comp(gen+"-frame", "F", [ms, gs], [machine, governor])
    s.wire("F", ms, gs, si=1)
    s.wire("F", gs, ms)
    adapter = NativeBlock(("pm",), ("pe", "w"), 2, run, start, outputs)
    frame = s.cat.compile_frame(gen+"-frame", adapters={gen: adapter})
    x, u = frame.initialize({})
    _, dx = frame.evaluate(0., x, u)
    assert frame.initial_residual == np.max(abs(dx))
    assert frame.initial_residual < 1e-11
    record_property("max_abs_dx", frame.initial_residual)
    print(f"{gen} {frame.initial_residual:.12g}")
