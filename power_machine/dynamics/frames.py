"""Executable, positional reference simulator composite frames (stdlib and numpy)."""
from dataclasses import dataclass
import math
import numpy as np

from .dsl_compile import DSLCompileError, _path


class FrameError(DSLCompileError):
    pass


class FrameInitializationError(FrameError):
    def __init__(self, message, *, residual=None):
        super().__init__(message)
        self.residual = residual


@dataclass(frozen=True)
class FrameDiagnostic:
    code: str
    composite: str
    slot: str
    element: str | None
    port: str
    wire: str | None = None


@dataclass(frozen=True)
class AdapterContext:
    catalog: object
    composite: str
    slot: str
    object_row: dict

    @property
    def path(self):
        return self.object_row['relative_path']

    def standard_control(self, model, parameters=None, **options):
        """Construct an explicitly selected core from the native control registry."""
        from .native_registry import STANDARD_CONTROL_MODELS

        try:
            factory = STANDARD_CONTROL_MODELS[model]
        except KeyError as exc:
            raise FrameError(f'Unknown standard control {model!r} at {self.path}') from exc
        return factory(self.object_row['object_id'], self.path, parameters, **options)


class FrameAdapterRegistry:
    """Explicit, per-caller factories keyed by the exported object class."""

    def __init__(self):
        self._factories = {}

    def register(self, kind, factory):
        if kind in self._factories:
            raise ValueError(f'Frame adapter already registered for {kind}')
        if not callable(factory):
            raise TypeError('Frame adapter factory must be callable')
        self._factories[kind] = factory

    def create(self, context):
        factory = self._factories.get(context.object_row['class'])
        block = factory(context) if factory is not None else None
        if block is not None and not isinstance(block, NativeBlock):
            raise FrameError(f'Invalid frame adapter for {context.path}')
        return block


def port_groups(value):
    """Comma delimits groups, semicolon delimits members. Never flatten first."""
    if value is None:
        return ()
    rows = [value] if isinstance(value, str) else value
    rows = [row for row in rows if str(row).strip()]
    groups = tuple(tuple(p.strip() for p in g.split(';'))
                   for row in rows for g in str(row).split(','))
    if any(not p for g in groups for p in g):
        raise FrameError('Empty member in port declaration')
    return groups


def names(value):
    return tuple(p for g in port_groups(value) for p in g)


@dataclass
class NativeBlock:
    """Explicit adapter for Python cores, including IEC modules.

    run(t,x,inputs) -> (output mapping, derivative vector).
    start(known) -> (state vector, inferred signal mapping).
    partial may publish state-only outputs before all inputs are available.
    """
    inputs: tuple
    outputs: tuple
    n_states: int
    run: object
    start: object
    partial: object = None
    accept: object = None
    optional_inputs: tuple = ()
    next_event: object = None
    initialized_inputs: tuple = ()

    def evaluate(self, t, x, u):
        return self.run(t, x, u)

    def initialize(self, known):
        return self.start(known)

    @classmethod
    def standard(cls, core):
        """Adapt a continuous standard core with its declared signal names."""
        return cls(core.ir.inputs, core.ir.outputs, core.n_states, core.evaluate,
                   core.initialize, accept=core.accept_step, next_event=core.next_event_time)

    @classmethod
    def pss2b(cls, core):
        def run(t, x, u):
            y, dx = core.evaluate(x, u['Vs1'], u['Vs2'])
            return {'Vst': y}, dx
        def start(k):
            if not {'Vs1', 'Vs2'} <= k.keys():
                raise KeyError('Vs1/Vs2')
            return core.init(k['Vs1'], k['Vs2']), {}
        return cls(('Vs1', 'Vs2'), ('Vst',), core.n_states, run, start)

    @classmethod
    def synchronous(cls, machine, voltage, power_mva):
        """Native machine at an imposed bus phasor, LF fixes ve and pt.

        speed is deviation from 1 pu. P/Q are on total machine MVA base.
        The governor is held at LF mechanical power unless pt is wired using
        a separate explicit adapter. Trial evaluations use a private machine.
        """
        import copy
        from .machine_init import initialize_machine
        core = copy.copy(machine)
        initial = initialize_machine(core, voltage(0.), power_mva)
        def outputs(t, x, u):
            v = voltage(t)
            y = core.outputs(x, v)
            base = core.sgn_mva*core.n_units
            return {'ut': abs(v)*core.bus_un_kv/core.ugn_kv,
                    'speed': y['xspeed']-1., 'P': y['P1_mw']/base,
                    'Q': y['Q1_mvar']/base,
                    'id': y['id_pu'], 'iq': y['iq_pu']}
        def run(t, x, u):
            core.ve = u['ve']
            return outputs(t, x, u), core.f(t, x, np.empty(0), voltage(t))
        def start(k):
            return initial.state.copy(), {'ve': initial.ve0, **outputs(0., initial.state, {})}
        return cls(('ve',), ('ut', 'speed', 'P', 'Q', 'id', 'iq'),
                   core.n_states, run, start, outputs)

    @classmethod
    def measurement(cls, core):
        ports = ('u', 'i', 'p', 'q', 'f')
        def run(t, x, u):
            y, dx = core.evaluate(x, *(u[n] for n in ports))
            return dict(zip(ports, y)), dx
        def start(k):
            return np.array([k[n] for n in ports]), {}
        # Zero time constants have feedthrough, the other outputs are states.
        def partial(t, x, u):
            return {n: x[i] for i, (n, T) in enumerate(zip(ports, vars(core).values())) if T > 0}
        return cls(ports, ports, 5, run, start, partial)


class NetworkBlock(NativeBlock):
    """Network boundary. Signals use explicit equipment bases, positive generation.

    read(t) supplies current network/rotor observations. Commands are returned
    by Frame.commands(), never committed during a trial RHS evaluation.
    """
    PORTS = {
        'ElmSym': (('ve', 'pt', 'fref'), ('ut', 'speed', 'P', 'Q', 'f', 'id', 'iq')),
        'ElmGenstat': (('ip', 'iq', 'Pext', 'Qext'), ('ut', 'P', 'Q', 'f')),
        'ElmPvsys': (('ip', 'iq', 'Pext', 'Qext'), ('ut', 'P', 'Q', 'f')),
        'StaVmea': ((), ('U', 'ur', 'ui')),
        'StaPqmea': ((), ('P', 'Q')),
        'StaFrqmea': ((), ('f',)),
    }

    def __init__(self, kind, read, load_flow, *, ports=None, optional_inputs=None):
        inputs, outputs = self.PORTS[kind] if ports is None else ports
        self.read = read
        self.load_flow = load_flow if callable(load_flow) else dict(load_flow)

        def start(known):
            values = self.load_flow() if callable(self.load_flow) else self.load_flow
            return np.empty(0), values

        super().__init__(inputs, outputs, 0,
                         lambda t, x, u: (dict(read(t)), np.empty(0)),
                         start, lambda t, x, u: dict(read(t)),
                         optional_inputs=inputs if optional_inputs is None else optional_inputs)


def _initialized_dsl_inputs(compiled):
    own = {stmt.target for stmt in compiled.ir.initializers} & set(compiled.ir.inputs)
    declared = {node.relative_path: (_initialized_dsl_inputs(node.subgraph) if node.subgraph
                else {stmt.target for stmt in node.ir.initializers})
                for node in compiled.nodes if node.ir}
    nodes = {node.relative_path: node for node in compiled.nodes}
    for wire in compiled.wires:
        if wire.source == compiled.type_path and wire.target in declared:
            if nodes[wire.target].inputs[wire.target_port] in declared[wire.target]:
                own.add(compiled.ir.inputs[wire.source_port])
    return own


class DSLBlock:
    def __init__(self, compiled):
        self.block = compiled
        self.inputs, self.outputs = compiled.ir.inputs, compiled.ir.outputs
        self.n_states = compiled.n_states
        self.initialized_inputs = _initialized_dsl_inputs(compiled)
        self.optional_inputs = ()

    def partial(self, t, x, u):
        return self._partial(self.block, t, x, u)

    @staticmethod
    def _partial(b, t, x, u):
        state = dict(zip(b.state_names, x))
        scope = {**b.parameters, **b.initial_constants, **state, **u}
        b._clear_initial_algebraic(b.ir, scope)
        local = {n.relative_path: b._node_scope(n, state, {}) if n.ir else {} for n in b.nodes}
        by_path = {n.relative_path:n for n in b.nodes}
        incoming_by_node, aliases, _, _, _ = b._plan()
        for wire in incoming_by_node.get(b.type_path, ()):
            scope.pop(b.ir.outputs[wire.target_port], None)
        for node in b.nodes:
            if node.subgraph:
                for name in node.outputs:
                    local[node.relative_path].pop(name, None)
        tags = {}
        def equations(ir, values):
            for stmt in ir.algebraic:
                if stmt.target not in values:
                    try:
                        values[stmt.target] = b._eval(stmt.value, values, t)
                    except KeyError:
                        pass
        def port(path, index, source):
            if path == b.type_path:
                return scope, (b.ir.inputs if source else b.ir.outputs)[index]
            node = by_path[path]
            ports = node.outputs if source else node.inputs
            return local[path], ports[index] if node.ir else ('out' if source else f'in{index}')
        for _ in range(2*(len(b.nodes)+len(b.wires)+len(b.ir.algebraic)+1)):
            count = len(scope)+sum(map(len,local.values()))+len(tags)
            equations(b.ir, scope)
            for wire in b.wires:
                src, sn = port(wire.source, wire.source_port, True)
                dst, dn = port(wire.target, wire.target_port, False)
                if sn in src and dn not in dst:
                    dst[dn] = wire.sign*src[sn]
            for tag, (path, index) in aliases:
                src, name = port(path, index, True)
                if name in src:
                    tags[tag] = src[name]
            for node in b.nodes:
                v = local[node.relative_path]
                if node.ir:
                    if node.subgraph:
                        child = b._child(node)
                        if not child.parameters:
                            child.parameters = {n: v[n] for n in (*node.ir.parameters,
                                                *(name for name, _ in node.limit_bindings))}
                        if all(n in v for n in child.state_names):
                            child_x = np.array([v[n] for n in child.state_names])
                            child_u = {n: v[n] for n in child.ir.inputs if n in v}
                            v.update(DSLBlock._partial(child, t, child_x, child_u))
                    else:
                        equations(node.ir,v)
                else:
                    incoming = incoming_by_node.get(node.relative_path, ())
                    terms = {w.target_port:v[f'in{w.target_port}'] for w in incoming if f'in{w.target_port}' in v}
                    if node.kind == 'BlkFrom' and node.signal in tags:
                        v['out'] = tags[node.signal]
                    elif node.kind == 'BlkGoto' and 'in0' in v:
                        tags[node.signal] = v['in0']
                    elif len(terms) == len(incoming) and incoming:
                        if node.kind == 'BlkSum':
                            v['out'] = sum(terms.values())
                        elif node.kind == 'BlkMul':
                            v['out'] = float(np.prod(list(terms.values())))
                        elif node.kind == 'BlkDiv':
                            v['out'] = terms[0]/float(np.prod([v for k,v in terms.items() if k != 0]))
                        elif node.kind == 'BlkSwt':
                            v['out'] = terms[1 if (terms[0]>.5) != node.switch_invert else 2]
            if count == len(scope)+sum(map(len,local.values()))+len(tags):
                break
        return {n: scope[n] for n in b.ir.outputs if n in scope}

    def evaluate(self, t, x, u):
        return self.block.evaluate(t, x, u)

    def initialize(self, known):
        x, _ = self.block.initialize(known, _partial=True)
        return x, self.block.initial_scope


class Frame:
    """Flattened signal graph with one state allocation per physical object."""
    def __init__(self):
        self.blocks = {}
        self.links = []
        self.bindings = []
        self.diagnostics = []
        self.inputs = ()
        self.outputs = ()
        self.root = ''
        self._slices = {}
        self._initial_input_ports = set()
        self._initial_inputs = {}
        self.initial_residual = None

    @property
    def n_states(self):
        return sum(b.n_states for b in self.blocks.values())

    def _allocate(self):
        offset = 0
        for key, b in self.blocks.items():
            self._slices[key] = slice(offset, offset+b.n_states)
            offset += b.n_states
        drivers = {}
        for src, dst in self.links:
            if dst in drivers and drivers[dst] != src:
                raise FrameError(f'Multiple signal drivers for {dst}: {drivers[dst]}, {src}')
            drivers[dst] = src
        self._driven_ports = frozenset(drivers)
        self._required_inputs = {key: frozenset(block.inputs) - set(block.optional_inputs)
                                 for key, block in self.blocks.items()}
        self._live_outputs = {key: tuple(src for src in dict.fromkeys(drivers.values())
                                        if src[0] == key and src[1] == 'out')
                              for key in self.blocks}
        self._partial_order = sorted(self.blocks, key=lambda key: isinstance(self.blocks[key], DSLBlock))

    def _propagate(self, values, backward=False):
        changed = False
        for src, dst in self.links:
            for a, b in ((src, dst), (dst, src)) if backward else ((src, dst),):
                if a in values:
                    if b in values:
                        first, second = values[a], values[b]
                        if not (math.isfinite(first) and math.isfinite(second)
                                and abs(first-second) <= 1e-10+1e-9*abs(second)):
                            raise FrameError(f'Inconsistent initial signals {a} and {b}')
                    else:
                        values[b] = values[a]
                        changed = True
        return changed

    def evaluate(self, t_s, x, inputs):
        x = np.asarray(x, dtype=float)
        if x.shape != (self.n_states,) or not np.isfinite(x).all():
            raise FrameError('Invalid frame state vector')
        values = {**self._initial_inputs, **{(self.root, 'in', n): float(v) for n, v in inputs.items()}}
        done = set()
        dx = np.zeros(self.n_states)
        for _ in range(2*(len(self.links)+len(self.blocks)+1)):
            changed = self._propagate(values)
            for key, b in self.blocks.items():
                if key in done:
                    continue
                u = {n: values[key, 'in', n] for n in b.inputs if (key, 'in', n) in values}
                if isinstance(b, NetworkBlock) or self._required_inputs[key] <= u.keys():
                    try:
                        out, d = b.evaluate(t_s, x[self._slices[key]], u)
                    except KeyError as exc:
                        raise FrameError(f'Required signal or curve missing in {key}: {exc}') from exc
                    if np.asarray(d).shape != (b.n_states,) or not np.isfinite(d).all():
                        raise FrameError(f'Invalid derivative vector in {key}')
                    dx[self._slices[key]] = d
                    for n, v in out.items():
                        if n in b.outputs:
                            values[key, 'out', n] = float(v)
                    done.add(key)
                    changed = True
            if changed:
                continue
            # Exhaust full evaluations before expanding partial DSL graphs. A
            # single ready observation (such as machine speed) can close a loop.
            for key in self._partial_order:
                b = self.blocks[key]
                if key in done or not b.partial:
                    continue
                pending = [src for src in self._live_outputs[key] if src not in values]
                if not pending:
                    continue
                u = {n: values[key, 'in', n] for n in b.inputs if (key, 'in', n) in values}
                out = b.partial(t_s, x[self._slices[key]], u)
                for src in pending:
                    if src[2] in out:
                        values[src] = float(out[src[2]])
                        changed = True
                if changed:
                    break
            if not changed:
                break
        missing = [(k, n) for k, b in self.blocks.items() for n in b.inputs if (k, 'in', n) not in values]
        absent = [n for n in self.outputs if (self.root, 'out', n) not in values]
        required_missing = [(k,n) for k,n in missing if n not in self.blocks[k].optional_inputs
                            or (k, 'in', n) in self._driven_ports]
        if len(done) != len(self.blocks) or absent or required_missing:
            raise FrameError(f'Algebraic loop or unconnected frame input: {missing}, outputs {absent}')
        self.last_signals = values
        return {n: values[self.root, 'out', n] for n in self.outputs}, dx

    def initialize(self, known, *, tolerance=1e-8):
        """Propagate LF outputs backwards, then solve declared inc equations."""
        if not np.isfinite(tolerance) or tolerance < 0:
            raise ValueError('Invalid frame initialization tolerance')
        self.initial_residual = None
        self._initial_inputs = {}
        values = dict(known)  # keys are (instance path, in/out, port)
        constraints = dict(values)
        states = {}
        order = sorted(self.blocks, key=lambda key: isinstance(self.blocks[key], DSLBlock))
        for _ in range(2*(len(self.links)+len(self.blocks)+1)):
            changed = self._propagate(values, backward=True)
            for key in order:
                b = self.blocks[key]
                local = {n: values[key, side, n] for side, ports in (('in', b.inputs), ('out', b.outputs))
                         for n in ports if (key, side, n) in values}
                try:
                    state, inferred = b.initialize(local)
                except KeyError:
                    continue
                ready = np.isfinite(state).all()
                if ready:
                    states[key] = state
                if (ready and isinstance(b, NativeBlock) and not isinstance(b, NetworkBlock)
                        and set(b.inputs) <= local.keys()):
                    out, _ = b.evaluate(0., state, {n: local[n] for n in b.inputs})
                    inferred = {**out, **inferred}
                for side, ports in (('in', b.inputs), ('out', b.outputs)):
                    for n in ports:
                        signal = key, side, n
                        if n in inferred and signal not in values:
                            values[signal] = inferred[n]
                            if isinstance(b, NativeBlock):
                                constraints[signal] = inferred[n]
                            changed = True
                if changed:
                    self._propagate(values, backward=True)
            if not changed:
                break
        missing = set(self.blocks)-states.keys()
        if missing:
            raise FrameError(f'Backward initialization unresolved for {sorted(missing)}')
        unresolved = self._initial_input_ports - values.keys()
        if unresolved:
            raise FrameError(f'DSL input initializers unresolved for {sorted(unresolved)}')
        x = np.concatenate([np.asarray(states[k]) for k in self.blocks]) if states else np.empty(0)
        u = {n: values[self.root, 'in', n] for n in self.inputs if (self.root, 'in', n) in values}
        self._initial_inputs = {port: values[port] for port in self._initial_input_ports}
        try:
            _, dx = self.evaluate(0., x, u)
            residual = float(np.max(abs(dx), initial=0.))
            if residual > tolerance:
                raise FrameInitializationError(f'Frame initialization is not at equilibrium: {residual:.6g}',
                                               residual=residual)
            for key, v in constraints.items():
                if key not in self.last_signals and key in known:
                    raise FrameInitializationError(f'Load-flow constraint has no evaluated port: {key}',
                                                   residual=residual)
                if key in self.last_signals and not np.isclose(v, self.last_signals[key], atol=tolerance, rtol=0):
                    raise FrameInitializationError(f'Load-flow constraint not satisfied: {key}',
                                                   residual=residual)
        except Exception:
            self._initial_inputs = {}
            raise
        self.initial_residual = residual
        return x, u

    def commands(self):
        return {k: {n: self.last_signals[k, 'in', n] for n in b.inputs if (k, 'in', n) in self.last_signals}
                for k, b in self.blocks.items() if isinstance(b, NetworkBlock)}

    def accept_step(self, t, x, inputs):
        self.evaluate(t, x, inputs)
        changed = False
        for key, b in self.blocks.items():
            u = {n: self.last_signals[key, 'in', n] for n in b.inputs if (key, 'in', n) in self.last_signals}
            if isinstance(b, DSLBlock):
                b.block.accept_step(t, x[self._slices[key]], u)
            elif b.accept:
                changed |= b.accept(t, x[self._slices[key]], u) is True
        return changed

    def next_event_time(self, after_s):
        times = []
        for block in self.blocks.values():
            callback = block.block.next_event_time if isinstance(block, DSLBlock) else block.next_event
            if callback is not None:
                time_s = callback(after_s)
                if time_s is not None and time_s > after_s:
                    times.append(time_s)
        return min(times, default=None)


def compile_frame(catalog, composite_path, *, adapters=None, registry=None):
    """Compile ElmComp by positional pblk/pelm, preserving holes and aliases.

    Exact instance adapters take precedence over registry factories by class.
    """
    adapters = adapters or {}
    result = Frame()
    result.root = composite_path
    interfaces = {}

    def block_ports(key, side):
        if key in interfaces:
            return interfaces[key][side]
        b = result.blocks[key]
        return b.inputs if side == 'in' else b.outputs

    def walk(path, stack):
        if path in stack:
            raise FrameError(f'Recursive ElmComp: {stack + (path,)}')
        if path in interfaces:
            return
        comp = catalog.object_at(path)
        a = catalog.attrs(comp)
        if comp['class'] != 'ElmComp':
            raise FrameError(f'Not an ElmComp: {path}')
        typ = catalog.object_at(_path(a.get('typ_id')))
        ta = catalog.attrs(typ)
        frame = typ['relative_path']
        interfaces[path] = {'in': names(ta.get('sInput')), 'out': names(ta.get('sOutput'))}
        children = catalog.children.get(typ['object_id'], ())
        slots = {r['relative_path']: r for r in children if r['class'] == 'BlkSlot'}
        pblk, pelm = a.get('pblk', []), a.get('pelm', [])
        if len(pblk) != len(pelm):
            raise FrameError(f'pblk/pelm length mismatch: {path}')
        bound = {}
        for i, (s, e) in enumerate(zip(pblk, pelm)):
            sp, ep = _path(s), _path(e)
            result.bindings.append((path, i, sp, ep))
            if sp is None:
                if ep is not None:
                    raise FrameError(f'Element without slot at {path}[{i}]')
                continue
            if sp not in slots or sp in bound:
                raise FrameError(f'Unknown or repeated pblk slot: {sp}')
            bound[sp] = ep
        endpoints = {frame: (path, ta)}
        for sp, row in slots.items():
            ep = bound.get(sp)
            endpoints[sp] = (ep, catalog.attrs(row))
            if ep is None:
                continue
            obj = catalog.object_at(ep)
            if obj['class'] == 'ElmComp':
                walk(ep, stack+(path,))
            elif ep not in result.blocks:
                adapter = adapters.get(ep)
                if adapter is None and registry is not None:
                    adapter = registry.create(AdapterContext(catalog, path, sp, obj))
                if adapter is not None:
                    result.blocks[ep] = adapter
                elif obj['class'] == 'ElmDsl':
                    result.blocks[ep] = DSLBlock(catalog.compile_dsl(ep))
                else:
                    raise FrameError(f'Explicit network/native adapter required: {ep}')
            for port in dict.fromkeys(names(catalog.attrs(row).get('sInput'))):
                if port not in block_ports(ep, 'in'):
                    result.diagnostics.append(FrameDiagnostic('unused_slot_input', path, sp, ep, port))
        # Input macros are context aliases, not empty DSL definitions.
        for row in children:
            if row['class'] != 'BlkRef':
                continue
            ra = catalog.attrs(row)
            ref = catalog.object_at(_path(ra.get('typ_id')))
            fa = catalog.attrs(ref)
            if fa.get('loc_name') != 'Input':
                raise FrameError(f'Unsupported frame macro: {row["relative_path"]}')
            binding = names(ra.get('sParams') or ra.get('sOutput'))
            ports = names(fa.get('sOutput'))
            if len(binding) != len(ports):
                raise FrameError(f'Input macro context binding missing: {row["relative_path"]}')
            key = path+'::'+row['relative_path']
            endpoints[row['relative_path']] = (key, fa)
            interfaces[key] = {'in': (), 'out': ports}
            for formal, actual in zip(ports, binding):
                if actual not in names(ta.get('sInput')):
                    raise FrameError(f'Unknown Input context port {actual}')
                result.links.append(((path, 'in', actual), (key, 'out', formal)))
        def endpoint(attrs, suffix):
            node = _path(attrs.get('pnod'+suffix))
            if node not in endpoints:
                raise FrameError(f'Unknown BlkSig endpoint {node}')
            key, fields = endpoints[node]
            icon, index = attrs['icon'+suffix], attrs['inod'+suffix]
            if icon not in (1, 2) or isinstance(index, bool) or int(index) != index or index < 0:
                raise FrameError(f'Invalid BlkSig icon/inod at {node}')
            side = 'in' if icon == 1 else 'out'
            groups = port_groups(fields.get('sInput' if side == 'in' else 'sOutput'))
            if not groups and key is not None and node in slots:
        # Reference exports leave BlkSlot lists blank for slots with untyped ports.
                # The wire carries its resolved names, including group order.
                hint = names(attrs.get('Get'+suffix.capitalize()+'SigName()'))
                if hint and set(hint) <= set(block_ports(key, side)):
                    return node, key, side, hint
            if index >= len(groups):
                if key is None:
                    raise FrameError(f'Connected null pelm slot: {node}')
                raise FrameError(f'Port group out of range at {node}: {index}')
            return node, key, side, groups[int(index)]

        def is_source(endpoint):
            node, _, side, _ = endpoint
            return (side == 'in') if node == frame else (side == 'out')

        for row in children:
            if row['class'] != 'BlkSig':
                continue
            attrs = catalog.attrs(row)
            if attrs.get('indep') == 1 and attrs.get('inodfrom') == attrs.get('inodto') == -1:
                continue
            wire = row['relative_path']
            if attrs.get('indep') == 1 and attrs.get('inodfrom') == -1 and not _path(attrs.get('pnodfrom')):
                node, key, _, ports = endpoint(attrs, 'to')
                for port in ports:
                    result.diagnostics.append(FrameDiagnostic('unwired_segment', path, node, key, port, wire))
                continue
            src, dst = endpoint(attrs, 'from'), endpoint(attrs, 'to')
            if not is_source(src) and is_source(dst):
                src, dst = dst, src
            if not is_source(src) or is_source(dst):
                raise FrameError(f'BlkSig must join a source and sink: {wire}')
            ss, sk, sx, snames = src
            ds, dk, dx, dnames = dst
            if len(snames) != len(dnames):
                raise FrameError(f'Grouped port width mismatch: {wire}')
            for sn, dn in zip(snames, dnames):
                if dk is None or dn not in block_ports(dk, dx):
                    result.diagnostics.append(FrameDiagnostic('unconsumed_wire', path, ds, dk, dn, wire))
                    continue
                if sk is None:
                    block = result.blocks.get(dk)
                    if block is not None and dn in block.initialized_inputs:
                        result.diagnostics.append(FrameDiagnostic('unbound_slot_initializer', path, ss, dk, dn, wire))
                        continue
                    raise FrameError(f'Connected null pelm slot: {ss} provides {sn} to {dk}:{dn} via {wire}')
                if sn not in block_ports(sk, sx):
                    raise FrameError(f'Missing producer {sk}:{sn} for {dk}:{dn} via {wire}')
                result.links.append(((sk, sx, sn), (dk, dx, dn)))

    walk(composite_path, ())
    result.inputs = interfaces[composite_path]['in']
    result.outputs = interfaces[composite_path]['out']
    result._allocate()
    driven = {dst for _, dst in result.links}
    external = {(composite_path, 'in', n) for n in result.inputs}
    for path, block in result.blocks.items():
        for n in block.inputs:
            port = path, 'in', n
            if port in driven or n in block.optional_inputs:
                continue
            if n in block.initialized_inputs:
                result._initial_input_ports.add(port)
            else:
                raise FrameError(f'Missing producer for required input {path}:{n}')
    for src, _ in result.links:
        if src[0] in interfaces and src not in driven and src not in external:
            raise FrameError(f'Missing producer for composite signal {src}')
    for n in result.outputs:
        if (composite_path, 'out', n) not in driven:
            raise FrameError(f'Missing producer for frame output {composite_path}:{n}')
    return result

