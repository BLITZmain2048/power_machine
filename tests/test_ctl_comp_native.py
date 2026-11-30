import pytest

from power_machine.dynamics.frames import FrameAdapterRegistry, FrameError, NativeBlock

from test_frames import Synthetic


def test_registry_standard_model_and_text_block_share_frame():
    synthetic = Synthetic()
    root = synthetic.frame('frame', 'speed,p', 'command')
    selector = synthetic.obj('standard', 'ElmDsl')
    gain = synthetic.dsl('gain', 'u', 'y', [], ['y=2*u'])
    standard_slot = synthetic.slot('frame', 'standard', 'Vs1,Vs2', 'Vst')
    gain_slot = synthetic.slot('frame', 'gain', 'u', 'y')
    synthetic.comp('unit', 'frame', [standard_slot, gain_slot], [selector, gain])
    synthetic.wire('frame', root, standard_slot, 0, 0, 1, 1)
    synthetic.wire('frame', root, standard_slot, 1, 1, 1, 1)
    synthetic.wire('frame', standard_slot, gain_slot)
    synthetic.wire('frame', gain_slot, root, tc=2)
    registry = FrameAdapterRegistry()

    def resolve(context):
        if context.path == 'standard':
            with pytest.raises(FrameError, match='undefined-control'):
                context.standard_control('undefined-control')
            return NativeBlock.standard(context.standard_control('PSS2B'))
        return None

    registry.register('ElmDsl', resolve)
    frame = synthetic.cat.compile_frame('unit', registry=registry)
    state, inputs = frame.initialize({('unit', 'in', 'speed'): 0., ('unit', 'in', 'p'): 0.})
    assert frame.initial_residual < 1e-10
    assert frame.evaluate(0., state, inputs)[0]['command'] == pytest.approx(0.)
    perturbed = {**inputs, 'speed': 0.02}
    frame.evaluate(1., state, perturbed)
    assert frame.last_signals[('gain', 'out', 'y')] == pytest.approx(
        2 * frame.last_signals[('standard', 'out', 'Vst')])
    assert frame.next_event_time(1.) is None
