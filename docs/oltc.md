# Dynamic on-load tap changing

`NativeRMSRunner` operates voltage-regulating transformer taps during balanced RMS simulation. The load flow starts at the positions in the network model. The RMS controller uses the same winding ratio and branch admittance as the load flow and moves one integer position at a time.

## Configure a transformer

Set `params.ntrcn` to 1 on the transformer and supply the regulated bus ID, `params.usetp` and the electrical tap data. The configuration below supplements the transformer and bus definitions already in the network. `native_controls` uses the transformer ID as the key. Set `native_controls.$oltc.enabled` to false to hold all taps at their initial positions.

```json
{
  "native_controls": {
    "$oltc": {
      "enabled": true,
      "defaults": {"t1_s": 30, "t2_s": 10}
    },
    "T12-11": {
      "oltc": {
        "model": "OLTC",
        "parameters": {
          "channel": "nntap",
          "bus_id": "B12",
          "target_pu": 1.0,
          "deadband_pu": 0.0036,
          "block_below_pu": 0.75
        }
      }
    }
  }
}
```

Omit the transformer entry when it already has `ntrcn=1`, `controlled_bus_id`, `params.usetp` and one unambiguous tap channel. A transformer slot with `"enabled": false` holds that transformer. An explicit slot with incomplete electrical data on an enabled transformer raises a configuration error. An incomplete automatic transformer found by discovery is listed in the run diagnostics and keeps its starting position. A zero or absent `ntrcn` always holds the position.

| Transformer | Channel | Position and type fields |
| --- | --- | --- |
| Two windings | `nntap` | `params.nntap` and type fields `nntap0`, `ntpmn`, `ntpmx`, `dutap`, `tap_side`, `phitr` |
| Two windings | `nntap2` | Suffix `2` and `itapch2=1`, on the winding opposite the primary channel per the electrical stamp |
| Three windings | `n3tap_h`, `n3tap_m`, `n3tap_l` | The corresponding type fields `n3tp0_*`, `n3tmn_*`, `n3tmx_*`, `du3tp_*`, and optional `ph3tr_*` |
| Three windings | `nntap`, `nntap2`, `nntap3` | The matching type fields and `tap_side` for each enabled channel, with 0, 1, 2 for HV, MV, LV |

When several channels have travel, select one explicitly. The position and limits are integers. `dutap` or `du3tp_*` are percent per position. The source model supplies the geometry. Configuration can override the controlled bus and setpoint without changing the electrical data. The controlled bus and transformer must be available in the same energized island.

| Setting | Default | Meaning |
| --- | --- | --- |
| `deadband_pu` | 0.6 times the absolute tap step | Voltage half-band around the positive setpoint, in p.u. |
| `t1_s` | 30 s | First electrical delay, positive |
| `t2_s` | 10 s | Repeat electrical delay, positive |
| `mechanical_s` | 0 s | Additional travel time after every electrical delay |
| `filter_s` | 0 s | First-order voltage filter time constant |
| `delay` | `definite` | First delay law, also accepts `inverse` |
| `block_below_pu` | 0 p.u. | Block at or below this raw controlled-bus voltage |
| `ldc_r_pu`, `ldc_x_pu` | 0 p.u. | Compensation impedance on the system MVA and controlled-bus kV bases |

An explicit transformer setting takes precedence over a documented field in `params`, then the global profile, then the defaults above. The reader accepts `DB`, `T1`, `T2`, `Tm`, `Tf` and `Vblock` when the exported model uses p.u. for voltages and seconds for times. Set values explicitly in the OLTC slot if the source uses a different convention. The run report records each chosen value and its source.

## Measurement and timing

The input to the voltage filter is `|V|`. With line drop compensation enabled it is `|V - (R + jX) I|`, where `I` flows from the transformer into the controlled terminal. Compensation requires a unique local terminal. The optional filter integrates the input ramp between accepted RMS samples and retains its state across instantaneous network changes. The low-voltage block uses the raw voltage, ahead of the compensation and filter.

When the measured magnitude leaves the band, the electrical timer starts. With a definite first delay its rate is `1/T1`. With an inverse delay the normalized rate is `|Vset - Vmeas|/(DB T1)`. Thus an error of twice the half-band held constant reaches its first command at `T1/2`. The repeat timer runs at `1/T2` from the preceding completed tap. The mechanical delay adds `Tm` to each command before its admittance changes. Restore to band, voltage block, loss of service or error reversal cancels a pending action and resets timing to the first delay.

Time is accumulated at accepted samples. The inverse clock uses the last accepted error over each interval. The integrator lands on each predicted deadline, and external events at that instant take priority. Pickup and reset between continuous samples are resolved at the next accepted sample. Choose a time step that resolves the voltage and filter dynamics of interest.

At the deadline the controller solves the two adjacent admissible taps with differential states fixed. It uses the change in compensated voltage to choose the step that most reduces the measured voltage error. A tap that would violate the voltage block or fail to improve the error stays uncommitted. In this case the controller holds until the compensated input changes by at least 0.00001 p.u. or the control condition resets. Simultaneous requests are processed in transformer ID order and checked again on the new network. The committed tap is restamped, the algebraic network is solved at that instant and Newton and frequency history restart from the new phasors.

This is a positive-sequence model. It represents one automatic channel per transformer and discrete electrical changes. A mechanical travel time delays the jump. Switching transients inside the transformer and detailed coordinating logic for cascaded regulators require a more detailed model. Static and RMS final positions can differ when load and generation respond differently to voltage or when there are several acceptable positions inside the band.

## Run and inspect

```python
from pathlib import Path
from power_machine.dynamics.events import Event
from power_machine.dynamics.standard_rms import NativeRMSRunner

runner = NativeRMSRunner(
    Path("model.json"),
    dt_s=0.025,
    events=[Event(1.0, "load_step", "LD12", (0.0, 50.0))],
)
report = runner.run(end_s=150, output=Path("rms_oltc"), output_every=16)
print(report["oltc"]["moves"])
```

The example needs a network with `LD12` and native RMS device data. Each active controller adds the following channels to the default monitoring. With an explicit `monitored` list, use the transformer path as the prefix.

| Suffix | Recorded quantity |
| --- | --- |
| `s:tap_position\|1` | Integer controller position |
| `s:tap_ratio\|1` | Magnitude of the selected winding's tap multiplier relative to neutral |
| `s:tap_voltage\|p.u.` | Filtered compensated voltage |
| `s:tap_timer\|s` | Elapsed electrical pickup time, held during mechanical travel |

The CSV retains both sides of each tap change at the same timestamp, including with output subsampling. The report records the control configuration, its final status, attempts with no admissible step, successful tap movements and algebraic residuals. Saved RMS plots can read these columns through the existing `signals.csv` results reader. The desktop study launcher uses its existing RMS entry points. Run a native OLTC study through `NativeRMSRunner`, then open its saved signals.

The controller is checked analytically and against the load-flow loop in steady state. Reference comparison remains pending.

## References

- P. Kundur, *Power System Stability and Control*, 1994, §11.2.10–12 and chapter 14. [Book](https://books.google.com/books/about/Power_System_Stability_and_Control.html?id=wOlSAAAAMAAJ)
- T. Van Cutsem and C. Vournas, *Voltage Stability of Electric Power Systems*, 1998, chapter 4, §4.4. The voltage control lecture illustrates line drop compensation, fixed and inverse delays and shorter repeat delays. [Book chapter](https://link.springer.com/chapter/10.1007/978-0-387-75536-6_4) · [Lecture, pp. 35–36](https://thierryvancutsem.github.io/home/elec0014/transp-v.pdf#page=35)
- IEEE Task Force on Load Representation for Dynamic Performance, *Load Representation for Dynamic Performance Analysis*, 1993. CIGRE WG C4.605 surveyed industry practice for dynamic load modeling. [IEEE task force](https://doi.org/10.1109/59.260837) · [CIGRE survey paper](https://ieeexplore.ieee.org/document/6399552/)
