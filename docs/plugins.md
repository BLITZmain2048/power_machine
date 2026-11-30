# Frame adapter plugins

`DynamicCatalog.compile_frame(path, registry=registry)` accepts a
`FrameAdapterRegistry` from `power_machine.dynamics.frames`. Construct a
registry in the application that owns the network and its load-flow data.
Import a plugin as a normal Python module and let it register its factories.
Registrations belong to the registry instance. An exact instance mapping in
`adapters={relative_path: block}` takes precedence, then the class factory,
then textual DSL compilation for `ElmDsl`. A factory can return `None` to
defer to the usual compiler. A physical object has one adapter per compiled
frame even if several slots reference it.

```python
from power_machine.dynamics.frames import FrameAdapterRegistry, NetworkBlock


def register(registry, observer, load_flow):
    def meter(context):
        path = context.path

        def read(time_s):
            phasor = observer.voltage_pu(path, time_s)
            return {"u": abs(phasor), "ur": phasor.real, "ui": phasor.imag}

        return NetworkBlock(
            "StaVmea", read, lambda: load_flow.voltage_ports(path),
            ports=((), ("u", "ur", "ui")),
        )

    registry.register("StaVmea", meter)


registry = FrameAdapterRegistry()
register(registry, observer, load_flow)
frame = catalog.compile_frame(composite_path, registry=registry)
state, root_inputs = frame.initialize({})
print(frame.initial_residual)
```

Each factory receives an `AdapterContext` with `catalog`, the parent
`composite` path, the first `slot` path for this object, and `object_row`.
`context.path` gives the physical instance path. Use the catalog's
`attrs()` and `object_at()` methods to resolve exported fields and
references. Declare the adapter's complete interface if it appears in
multiple slots.

## Mixing standard controls with textual blocks

A factory for `ElmDsl` can construct a public standard control using
`context.standard_control(model, parameters, **options)`. This uses the same
registry as `NativeRMSRunner`. For example, if the configured binding, port
names, reference values and units all match the standard block:

```python
from power_machine.dynamics.frames import NativeBlock


def resolve_control(context):
    configuration = bindings.get(context.path)
    if configuration is None:
        return None  # The compiler will try the textual equations.
    control = context.standard_control(
        configuration["model"], configuration.get("parameters")
    )
    return NativeBlock.standard(control)


registry.register("ElmDsl", resolve_control)
```

Use an explicit instance binding when choosing a replacement. If the slot
interface differs, wrap the public control in a `NativeBlock` that converts
port names, signs, bases and known initialization values in both directions.
`NativeBlock.standard` applies to continuous controls that publish an
`ir` port interface. A protection relay uses a separate sampling interface.
Its adapter must map accepted voltage and frequency samples to the relay and
pass the resulting switching action to the network solver.
Declare unwired inputs that `start` can determine in `initialized_inputs`.
Use `next_event` for a block's scheduled switch times. In an RMS integration,
call `Frame.accept_step` on accepted states and consult `Frame.next_event_time`
when choosing a step. An adapter that changes an algebraic mode returns `True`
from its accept callback so the surrounding solver can re-establish consistency.

## Ports and units

Port names match the frame slots exactly, including case. Publish the bases
and signs alongside your plugin. The following are common electrical
interfaces that can be expressed with the registry.

| Exported object | Commands | Observations and initialization |
| --- | --- | --- |
| `ElmSym` | Excitation `ve`, mechanical power `pt`, and frequency reference if used | Terminal voltage `u`, current `i`, field current `ie`, speed, active and reactive power, and electrical power `pgt`. Reconcile the machine's power and fluxes with its LF phasor and injected MW/Mvar. `upss` normally connects the stabilizer to the AVR within the frame. |
| `ElmGenstat` and `ElmPvsys` | WECC `Ip` and `Iq`, or the slot's current reference and angle ports | `Vt`, `Pe` and `Qe`. Declare the current axis convention and voltage and equipment power bases. |
| `StaPqmea` | | Signed P and Q at the exact observed branch or equipment end, on its configured base. |
| `StaVmea` | | Magnitude or rectangular components on the configured voltage base, and frequency if modeled. |
| PLL class from the export | Voltage component inputs if wired | Measured angle in radians or its sine and cosine. Expose frequency in Hz or per unit as required by the connected port. |

`NativeBlock` can wrap a dynamic model. Its `run(t_s, x, inputs)` returns
an output mapping and the derivative vector. Its `start(known)` returns the
initial state and any inferred port values, including commands to propagate
back to an AVR, governor or converter control. Raise `KeyError` while
waiting for an input from another block. Use `partial` to expose outputs
that are already determined without the remaining inputs. Keep trial RHS
calculations free of committed changes and update discrete memory via
`accept` at accepted steps.

`NetworkBlock(kind, read, load_flow, ports=(inputs, outputs))` represents a
network boundary. `load_flow` may be a mapping or a zero-argument provider.
`read(t_s)` gives trial observations. `Frame.commands()` reads the wired
commands from the latest evaluation so the surrounding solver can enforce
the coupling. Unwired inputs must be supported by the adapter's documented
fallback. Pass `optional_inputs=()` to require all listed inputs or pass
the subset the adapter can supply itself. The default for a
`NetworkBlock` treats unwired commands as optional.

## Compilation and equilibrium checks

`frame.diagnostics` lists non-fatal `FrameDiagnostic` entries with the
composite, slot, physical element, port and wire where applicable. A grouped
wire keeps its positional pairing when a member has no consumer. A
connected consumer still needs a producer. An unwired DSL input can be held
at the value determined by its explicit initializer after solving the
load-flow point.

`frame.initialize(known, tolerance=1e-8)` propagates the operating point and
returns `(state, root_inputs)`. Supply additional LF constraints as
`{(instance_path, "in" or "out", port): value}`. The method checks these
constraints and the derivatives with a fresh RHS evaluation at time zero.
`frame.initial_residual` is the maximum absolute derivative after a
successful start. `FrameInitializationError.residual` carries the value
when a failed start reached the numerical checks. Its units follow each state equation. A
positive-sequence frame started against an imposed LF phasor is one
operating-point check. Coupling to the network and comparison against RMS
trajectories are subsequent checks.
