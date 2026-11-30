# Controles nativos RMS

`NativeRMSRunner` usa el flujo de carga, las máquinas síncronas, la red DAE y el ejecutor de eventos RMS de Power Machine. Carga una isla con referencia `ElmSym` o `ElmXnet` y al menos un dispositivo dinámico. El documento de red debe incluir los datos dinámicos de equipo que requiere cada clase. Para un `ElmGenstat` con WECC, indique `params.sgn` en MVA por unidad, `params.ngnum` e `iSimModel: 1`. El equipo agregado usa la base `sgn × ngnum`.

## Configuración y ejecución

Agregue `native_controls` al nivel superior de `model.json`. Cada clave identifica un elemento de `gens`. Este ejemplo supone que la red contiene `G30` y `PV16`.

```json
{
  "native_controls": {
    "G30": {
      "avr": {"model": "AC1A", "parameters": {"Ka": 30.0, "Vrmax": 9.0}},
      "pss": {"model": "PSS2B", "parameters": {"Ks1": 8.0}}
    },
    "PV16": {
      "regc": {"model": "REGC_A", "parameters": {"rrpwr": 3.0}},
      "reec": {"model": "REEC_B", "parameters": {"Pqflag": 0, "Kqv": 2.5}},
      "protection": {
        "model": "V_F_ROCOF",
        "parameters": {
          "voltage_low": [{"threshold": 0.75, "delay_s": 0.20}],
          "rocof_window_s": 0.10
        }
      }
    }
  }
}
```

Los parámetros omitidos de AC1A, AC4A, PSS2B y los controles WECC toman valores ilustrativos. Los límites se verifican contra el punto de flujo y el estudio rechaza un equilibrio inviable. El slot `avr` acepta también `AC4A`, `IEEET1` y `SEXS`. El slot `governor` acepta `IEEEG1`, `IEEEG3` y `TGOV1`. PSS2B requiere un AVR y REGC_A/REEC_B se declaran juntos. En máquinas sin AVR o gobernador se mantiene fija la entrada correspondiente `ve` o `pt` del flujo de carga.

```python
from pathlib import Path

from power_machine.dynamics.events import Event
from power_machine.dynamics.standard_rms import NativeRMSRunner

rms = NativeRMSRunner(
    Path("model.json"),
    dt_s=0.001,
    events=[Event(1.0, "fault_apply", "B16", 0.035j),
            Event(1.15, "fault_clear", "B16")],
    monitored=["PV16|s:Ip|p.u.", "PV16|s:Iq|p.u.", "PV16|s:trip|1"]
)
A = rms.linearize()
report = rms.run(end_s=1.65, output=Path("resultados_rms"))
```

La impedancia de falla está en p.u. de red. Los nombres de canales usan el `path` del elemento, que puede diferir del ID empleado en los eventos. Además de los canales usuales de RMS, las máquinas permiten `s:ve`, `s:pt`, `s:Vst`, `s:Ifd`, `s:xspeed` en p.u. y `s:phi` en grados. El convertidor expone `s:Ip`, `s:Iq`, `s:Ipcmd`, `s:Iqcmd`, `s:Ipmax`, `s:Iqmax`, `s:Iqmin`, `s:Iqinj`, `s:Voltage_dip` y `s:Vt_filt` en p.u. La protección expone `s:trip|1` y el reporte registra la causa y el instante.

Los eventos `avr_dvref`, `converter_pref`, `converter_qext` y `converter_pfaref` fijan una nueva entrada. `avr_dvref` cambia el desplazamiento sobre la referencia obtenida del flujo de carga. `converter_pfaref` usa un ángulo firmado en radianes estrictamente entre `-π/2` y `π/2`. `linearize()` entrega la matriz continua con el voltaje algebraico eliminado en el equilibrio, antes de ejecutar eventos.

## Archivo autocontenido y escalón absoluto

El bloque superior `native_rms` habilita el mismo ensamblador en `pm.rms()` y en el escritorio. El propio JSON puede contener los ajustes del flujo, sin un manifiesto externo. `native_rms.scenario` admite los mapas del flujo por ID de elemento. `native_rms.loadflow_options.base_result.buses` aporta registros con `id`, `u_pu` y `angle_deg` como semilla. La red, los controles y las potencias iniciales se ensamblan a partir del flujo convergido.

`native_rms.reference_frame` admite `rotor` (predeterminado) y `nominal`. Se pueden fijar las tolerancias del integrador con `atol` y `rtol`. Si `restart_euler` es verdadero, el primer paso tras reinicializar el integrador usa Euler implícito. Los pasos siguientes usan la regla trapezoidal.

Abra el JSON como modelo en el escritorio y elija **Escalón absoluto en barra** en Eventos. La API admite la misma configuración.

```python
import power_machine as pm

network = pm.load_case("model.json")
events = [{"time_s": 1.0, "kind": "bus_load_step", "target_id": "B16",
           "params": {"dp_mw": 10, "dq_mvar": 2}}]
result = pm.rms(network, events, t_end_s=5.0, step_s=0.005)
```

El evento agrega consumo PQ en la barra. Los incrementos se acumulan y pueden tener signo negativo. Si se indica solo una potencia, la otra vale cero. El runner directo usa `Event(1.0, "bus_load_step", "B16", (10, 2))`. El evento porcentual `load_step` sigue operando sobre la carga original.

## SEXS

La medición es `Vc = |V + j Xc Igen|`. Se usa `V` en p.u. de barra. La corriente inyectada se convierte de la base MVA de red a la base MVA agregada de la máquina, conservando la base de tensión de barra. `Xc` es opcional y toma cero por defecto.

El error `e = Vref + dVref + Vs − Vc` alimenta un atraso `dy/dt = (e − y)/TB`. La salida del adelanto-atraso es `r e + (1 − r)y`, con `r = ratio = TA/TB` entre 0 y 1. La excitación sigue `dEfd/dt = [K (r e + (1 − r)y) − Efd]/TE`. En `Emin` o `Emax` se bloquea la derivada que sale del intervalo y se proyecta el estado aceptado. `K`, `TB` y `TE` deben ser positivos. Para inicializar se toma `Efd` de la máquina y se fija `y = Efd/K`.

## TGOV1 incremental

Se aplica una banda muerta simétrica `deadband_mhz/(1000 f_nom_hz)` a `ω − 1`. La orden de válvula es el error fuera de banda cambiado de signo y dividido por `R`, con recorte simétrico a `±increment_limit_pu`. La válvula `v` sigue la orden con `T1` y el estado `z` sigue a `v` con `T3`. La potencia mecánica es `Pm0 + (Sn/Pgn) [(T2/T3)v + (1 − T2/T3)z]`. `Pm0` proviene del flujo y ambos estados arrancan en cero. Se requiere `R > 0`, `T1 > 0`, `T3 > 0`, `0 ≤ T2 ≤ T3` y un límite incremental positivo.

## Recuperación de carga y generación PQ

En `type_params` de la carga, `pv_transient_gain` distinto de cero activa un estado `z` inicializado a 1. Con `r = |V|/|V0|`, se integra `dz/dt = (r − z)/pv_recovery_s` y se añade `P0 pv_transient_gain (r − z)` a la potencia activa. `pv_recovery_s` debe ser positivo. La potencia reactiva conserva su dependencia original de tensión y frecuencia.

`frequency_filter_s` habilita la medición local para `kpf` y `kqf`. Un valor de 0,05 s aplica una actualización exponencial con factor `1 − exp(−Δt/0,05)` a partir de incrementos de fase entre pasos aceptados. Cero toma la medición directa. Al conmutar la red se toma el fasor posterior como origen del siguiente incremento, con la memoria del filtro preservada.

En un registro `ElmGenstat`, `"rms_model": "constant_pq"` fija la potencia activa y reactiva inyectadas a los valores resueltos por el flujo. La corriente es `conj(S0/V)` en base de red. Para tensión exactamente cero la inyección es cero. El modo requiere una fuente PQ sin control externo de corriente.

## AC1A y AC4A

En AC1A el error del AVR pasa por un adelanto-atraso y un regulador limitado en `Vr`. El excitador integra `Vr − Vfe`, con `Vfe = (Ke + Se) Ve + Kd Ifd`. El feedback de tasa actúa sobre `Vfe`. La curva de saturación se ajusta de forma cuadrática a `Ve × Se(Ve)`. El puente calcula `Efd = Ve FEX(Kc Ifd / Ve)`. El límite inferior de `Ve` es cero. AC4A integra el regulador de tiristores sobre un error acotado y usa un techo `Vrmax − Kc Ifd` según el modo 1 de conmutación. Ambas excitatrices bloquean el movimiento hacia afuera en una cota y permiten la salida en sentido contrario.

El RMS obtiene `Vt` sobre la tensión nominal de máquina, `Ifd` de su puerto de corriente de campo y `Efd` de su excitación de equilibrio. AC1A invierte la característica del rectificador para inicializar `Ve`. Ambos calculan `Vref` para reproducir ese equilibrio.

| Parámetro | Unidad | Rango que admite la implementación |
| --- | --- | --- |
| `Tr`, `Ta`, `Tb`, `Tc` | s | ≥ 0. `Tr=0` o `Ta=0` da paso algebraico. `Tb=0` requiere `Tc=0`. |
| `Ka` | p.u./p.u. | > 0 |
| `Kc` | p.u. V/p.u. I | ≥ 0, carga de conmutación |
| `Vrmin`, `Vrmax` | p.u. | Finitos, `Vrmin < Vrmax`. En AC4A el techo efectivo tiene piso en `Vrmin`. |
| `Ke`, `Kd` (AC1A) | p.u./p.u. | ≥ 0 |
| `Te`, `Tf` (AC1A) | s | `Te > 0`, `Tf ≥ 0`, `Tf > 0` si `Kf > 0` |
| `Kf` (AC1A) | s en bases p.u. | ≥ 0 |
| `E1`, `E2` (AC1A) | p.u. `Ve` | `0 < E1 < E2`, puntos de la curva en vacío |
| `Se1`, `Se2` (AC1A) | p.u. | `0 ≤ Se1 < Se2` y rodilla no negativa. Ambos cero desactivan la saturación. |
| `Vimin`, `Vimax` (AC4A) | p.u. | Finitos, `Vimin < Vimax`, límites del error del regulador |

IEEE 421.5-2016 trata los modelos A en §§7.2 y 7.8. Las Figuras 8, 9 y 12 muestran las realizaciones con las extensiones de AC1C y AC4C. El modelo usa las conexiones A de las Figuras 6-1 y 6-4 de 2005. Saturación en §C.3 Figura C.2, conmutación en Anexo D Figura D.2 y no-windup en Anexo E Figuras E.2 y E.4. [IEEE 421.5-2016](https://standards.ieee.org/ieee/421.5/5356/) · [IEEE 421.5-2005](https://standards.ieee.org/ieee/421.5/643/)

## PSS2B

`Vs1 = ω−1` y `Vs2 = Pe/Snom`, con potencia eléctrica positiva generada. Sean `a` y `b` las ramas después de washouts y retardos, con `b` escalada por `Ks2`. El filtro de rampa `R = [(1+sT8)/(1+sT9)^M]^N` opera sobre `a + Ks3 b`. La señal `R(a + Ks3 b) − b` pasa por `Ks1`, tres adelantos-atrasos y los límites de salida antes de sumarse al error del AVR. Para la realización de potencia mecánica equivalente se usan `Ks3=1`, `Ks2=T7/(2H)`, `Tw1=Tw3`, `Tw2=T7` y `Tw4=T6=0`. Si se omite `Ks2` en una máquina, se deriva de su inercia sobre MVA de máquina. El filtro de la rama eléctrica aproxima la integración en la banda de interés y elimina la acumulación por continua mediante los washouts.

| Parámetro | Unidad | Rango admisible |
| --- | --- | --- |
| `Ks1`, `Ks2`, `Ks3` | p.u./p.u. | Finitos |
| `Tw1`, `Tw2`, `Tw3`, `Tw4` | s | ≥ 0. Cero pone el washout en bypass. |
| `T6`, `T7`, `T8`, `T9` | s | ≥ 0. El filtro de rampa debe ser propio. |
| `T1`, `T3`, `T10` | s | ≥ 0, cada adelanto positivo requiere atraso positivo |
| `T2`, `T4`, `T11` | s | ≥ 0, pares cero se omiten |
| `M`, `N` | 1 | Enteros de 0 a 5 y 0 a 4, respectivamente |
| `Vs1min`, `Vs1max`, `Vs2min`, `Vs2max` | p.u. de velocidad o potencia | Finitos, mínimo < máximo |
| `Vst_min`, `Vst_max` | p.u. V | Finitos, intervalo que contiene cero |

IEEE 421.5-2016 §§9.4–9.5 remite a la Figura 32 de PSS2C con el cuarto adelanto-atraso y la lógica de conexión desactivados. PSS2B tiene su propio diagrama en §8.2 Figura 8-2 de 2005. [IEEE 421.5-2016](https://standards.ieee.org/ieee/421.5/5356/) · [IEEE 421.5-2005](https://standards.ieee.org/ieee/421.5/643/)

## REGC_A

Los retardos de corriente reciben `Ipcmd` e `Iqcmd`, positivos para inyectar P y Q. La interfaz inyecta el fasor `(Ip − j Iq) V/|V|` convertido a base de red. LVPL limita el estado activo con tensión filtrada. La gestión activa adicional multiplica la corriente por una rampa de ganancia 0 a 1 en la tensión instantánea. HVRCL reduce la Q inyectada por encima de `Volim` mediante `Khv × (Vt − Volim)`, aplica el piso `Iolim` a la potencia reactiva transitoria y convierte a corriente. El ajuste de alta tensión se evalúa como función algebraica de la tensión de prueba.

| Parámetro | Unidad | Rango admisible |
| --- | --- | --- |
| `Tg`, `Tfltr` | s | `Tg > 0`, `Tfltr ≥ 0` |
| `Lvplsw`, `Lvpl1` | 1, p.u. I | 0 o 1, `Lvpl1 ≥ 0` |
| `Zerox`, `Brkpt` | p.u. V | `0 ≤ Zerox < Brkpt` |
| `rrpwr` | p.u. I/s | > 0, techo de recuperación activa |
| `Volim`, `Iolim`, `Khv` | p.u. V, p.u. Q, p.u. Q/V | `Volim > 0`, `Iolim ≤ 0`, `Khv ≥ 0` |
| `lvpnt0`, `lvpnt1` | p.u. V | `0 ≤ lvpnt0 < lvpnt1` |
| `Iqrmin`, `Iqrmax` | p.u. I/s | `Iqrmin ≤ 0 ≤ Iqrmax`, referidos a la corriente de eje q, cuyo signo es opuesto a Q |

## REEC_B

Con `Qflag=0` se regula Q directo o PF según `PfFlag`. Con `Qflag=1`, `Vflag=0` usa `Qext` como referencia de tensión. `Vflag=1` activa las PI de Q y de tensión en cascada, con `Qext` en potencia reactiva. Mantiene sus estados de orden de potencia, retardo de corriente reactiva e integrales PI durante un hueco o sobretensión. El bloque de soporte suma corriente reactiva en función del error de tensión filtrada y su banda muerta.

`Pqflag=0` da prioridad a Q y usa `Ipmax = √(Imax²−Iqcmd²)`. `Pqflag=1` da prioridad a P y usa `Iqmax = √(Imax²−Ipcmd²)`. El círculo corresponde a la **orden** de corriente. La salida de REGC_A evoluciona con su propia dinámica y su gestión de tensión. Las consignas iniciales P, Q/V y ángulo de PF se obtienen del flujo.

| Parámetro | Unidad | Rango admisible |
| --- | --- | --- |
| `PfFlag`, `Vflag`, `Qflag`, `Pqflag` | 1 | 0 o 1. PF requiere `Qflag=0`. |
| `Trv`, `Tp`, `Tiq`, `Tpord` | s | `Trv,Tp ≥ 0` y `Tiq,Tpord > 0` |
| `Vdip`, `Vup`, `Vref0` | p.u. V | `0 ≤ Vdip < Vup` y `Vref0 ≥ 0`. Cero en `Vref0` toma `Vt` inicial. |
| `dbd1`, `dbd2` | p.u. V | `dbd1 ≤ 0 ≤ dbd2` |
| `Kqv` | p.u. I/V | ≥ 0 |
| `Iql1`, `Iqh1` | p.u. I | `Iql1 ≤ 0 ≤ Iqh1` |
| `Qmin`, `Qmax` | p.u. Q | Finitos, `Qmin < Qmax` |
| `Vmin`, `Vmax` | p.u. V | `0 < Vmin < Vmax` |
| `Kqp`, `Kqi` | p.u. V/Q, p.u. V/(Q·s) | ≥ 0 |
| `Kvp`, `Kvi` | p.u. I/V, p.u. I/(V·s) | ≥ 0 |
| `Pmin`, `Pmax` | p.u. P | `0 ≤ Pmin < Pmax` |
| `dPmin`, `dPmax` | p.u. P/s | `dPmin ≤ 0 ≤ dPmax` |
| `Imax` | p.u. I | > 0 |

Las Figuras 2 y 3 y las Tablas 3 y 4 de WECC REMTF (septiembre de 2012) definen esta versión. El REGC_A usa además §3.2, Figura 3-1 y Anexo A de los modelos de segunda generación de enero de 2014. REEC_B conserva el círculo de corriente constante de 2012. [WECC PV 2012](https://www.wecc.org/sites/default/files/documents/meeting/2024/WECC-Solar-PV-Dynamic-Model-Specification-September-2012.pdf) · [WECC segunda generación 2014](https://www.wecc.org/sites/default/files/documents/meeting/2024/WECC-Second-Generation-Wind-Turbine-Model%20Spec-012314.pdf)

## Protección V/f/ROCOF

Cada etapa tiene un umbral explícito, un retardo definido y un temporizador independiente. La recuperación antes del vencimiento cancela ese temporizador. Cumplido el retardo con la condición activa, el RMS abre el elemento y vuelve a resolver la red. El disparo se enclava durante la corrida. Se admiten etapas en `ElmSym` y `ElmGenstat` distintos de la referencia.

| Parámetro | Unidad | Rango admisible |
| --- | --- | --- |
| `voltage_low[].threshold`, `voltage_high[].threshold` | p.u. V | > 0 |
| `frequency_low[].threshold`, `frequency_high[].threshold` | Hz | > 0 |
| `rocof[].threshold` | Hz/s | > 0, se aplica al valor absoluto |
| `*.delay_s` | s | ≥ 0 |
| `rocof_window_s` | s | ≥ 0,1, por defecto 0,1 |
| `frequency_min_voltage_pu` | p.u. V | ≥ 0, por defecto 0,30 |

La frecuencia local se obtiene por incrementos de fase entre muestras aceptadas, con la frecuencia de referencia de la simulación. Se rebasa el fasor al conmutar la red para evitar convertir un salto de fase conocido en un pulso de frecuencia. Si la tensión es muy baja se bloquean las etapas de frecuencia y ROCOF. El cálculo de ROCOF usa un promedio en ventana con interpolación lineal del extremo antiguo. Los canales `s:f_relay|Hz` y `s:rocof|Hz/s` publican esas mediciones cuando están disponibles. Los cruces entre pasos se detectan en el primer punto aceptado y la fecha de vencimiento divide el paso si es necesario.

IEEE 1547-2018 §§6.4.1 y 6.5.1, Tablas 11–13 y 18, fundamenta las etapas de V/f. §6.5.2.5, Tabla 21, exige capacidad de permanencia ante ROCOF y una ventana mínima de 0,1 s. El modelo ofrece un umbral de disparo ROCOF configurable para estudios. NTSyCS, anexo de robustez de enero de 2026, art. 3-11, usa una diferencia de extremos en una ventana de 0,5 s para el estudio del SEN. Los umbrales del ejemplo son de ensayo y el modelo es de secuencia positiva. [IEEE 1547-2018](https://standards.ieee.org/ieee/1547/5915/) · [Anexo de robustez de la NTSyCS](https://www.cne.cl/wp-content/uploads/2026/02/2026.01.28_AT-Estudio-de-Analisis-de-Robustez_RES45.pdf)

## Alcance de validación

Los ensayos públicos están en `tests/test_ctl_std_analytical.py` y `tests/test_ctl_std_ieee39.py`. La red es IEEE 39/MATPOWER y los parámetros de máquina de orden superior son sintéticos. El cotejo con una referencia externa está pendiente. Se representa RMS balanceado, un convertidor seguidor de red con referencia a la fase terminal y un relé genérico. Las posiciones de estado que corresponden a bloques en bypass quedan congeladas y pueden producir autovalores nulos en `A`.
