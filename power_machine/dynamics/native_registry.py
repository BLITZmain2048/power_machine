'Native registry support for power-system RMS dynamics.'
from power_machine.dynamics.errors import coded_error as _coded_error
from .avr_ieeet1 import IEEET1AVR, AVR_PROFILES, REF_IDENTIFIED_STATUS
from .governors_ieeeg import IEEEG1Governor, IEEEG3Governor
from .load_general import GeneralLoad
from .avr_ac import AC1A, AC4A
from .pss_native import PSS2B
from .wecc_standard import REGC_A, REEC_B
from .protection_vf import VFROCOF
from .sexs_tgov1 import SEXS, TGOV1

CONTROLLER_MODELS = {
    "avr_IEEET1.BlkDef": IEEET1AVR,
    "gov_IEEEG1.BlkDef": IEEEG1Governor,
    "gov_IEEEG3.BlkDef": IEEEG3Governor,
}
LOAD_MODELS = {"general_load_t1": GeneralLoad}
VALIDATION_STATUS = 'Not validated against the external reference. Standard IEEE equations without exported BlkDef'

STANDARD_CONTROL_MODELS = {
    "AC1A": AC1A,
    "AC4A": AC4A,
    "PSS2B": PSS2B,
    "REGC_A": REGC_A,
    "REEC_B": REEC_B,
    "V_F_ROCOF": VFROCOF,
    "IEEET1": IEEET1AVR,
    "IEEEG1": IEEEG1Governor,
    "IEEEG3": IEEEG3Governor,
    "SEXS": SEXS,
    "TGOV1": TGOV1,
}

STANDARD_CONTROL_SLOTS = {
    "avr": ("AC1A", "AC4A", "IEEET1", "SEXS"),
    "pss": ("PSS2B",),
    "governor": ("IEEEG1", "IEEEG3", "TGOV1"),
    "regc": ("REGC_A",),
    "reec": ("REEC_B",),
    "protection": ("V_F_ROCOF",),
}


def standard_controller(generator, configuration, slot, **kwargs):
    """Build a named native model declared explicitly in model.json."""
    if slot not in configuration:
        return None
    entry = configuration[slot]
    path = f"{generator['path']}/native/{slot}"
    if not isinstance(entry, dict) or entry.keys() - {"model", "parameters"}:
        raise ValueError(f"{path}: expected a model and optional parameters")
    name = entry.get("model")
    if name not in STANDARD_CONTROL_SLOTS[slot]:
        raise ValueError(f"{path}: invalid native model {name!r}")
    parameters = entry.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ValueError(f"{path}: expected named parameters")
    return STANDARD_CONTROL_MODELS[name](f"{generator['id']}:{slot}", path, parameters, **kwargs)


class NativeControllerCatalog:
    'Controller catalog built from projected controllers.json and composites.json data.'

    def __init__(self, inventory, *, avr_profile="dyn_a"):
        if avr_profile not in AVR_PROFILES:
            raise _coded_error(ValueError, 'invalid_native_registry_data', 'Unknown AVR profile: ' + str(avr_profile))
        self.avr_profile = avr_profile
        self.controllers = {r["path"]: r for r in inventory["controllers"]}
        self.composites = inventory["composites"]
        self.coverage = []

    @staticmethod
    def attrs(row):
        return {k: v["value"] for k, v in row["fields"].items()
                if v["value"] is not None}

    def bind(self, machine_path, machine):
        matches = [r for r in self.composites
                   if machine_path in self.attrs(r).get("pelm", ())]
        if len(matches) != 1:
            raise _coded_error(ValueError, 'invalid_native_registry_data', f'Expected one frame for {machine_path}, found {len(matches)} matches')
        comp = matches[0]
        if self.attrs(comp)["outserv"]:
            raise _coded_error(ValueError, 'invalid_native_registry_data', 'Out-of-service frame: ' + comp['relative_path'])
        result = {"avr": None, "governor": None}
        for path in self.attrs(comp)["pelm"]:
            if path is None or path == machine_path:
                continue
            if path not in self.controllers:
                raise _coded_error(ValueError, 'invalid_native_registry_data', 'Unknown frame member: ' + path)
            row = self.controllers[path]
            attrs = self.attrs(row)
            typ = attrs["typ_id"].rsplit("\\", 1)[-1]
            record = {k: row[k] for k in ("object_id", "relative_path")}
            record.update(type_name=typ, outserv=attrs["outserv"],
                          composite_path=comp["relative_path"])
            if attrs["outserv"]:
                record["status"] = 'Out of service, not modeled'
            else:
                cls = CONTROLLER_MODELS.get(typ)
                if cls is None:
                    raise _coded_error(ValueError, 'invalid_native_registry_data', 'Unregistered active control: ' + typ)
                slot = "avr" if cls is IEEET1AVR else "governor"
                if result[slot] is not None:
                    raise _coded_error(ValueError, 'invalid_native_registry_data', 'Duplicate frame control: ' + path)
                kwargs = {"profile": self.avr_profile} if slot == "avr" else {
                    "pgn_mw": machine.sgn_mva * float(machine.typ["cosn"])}
                result[slot] = cls(row["object_id"], row["relative_path"],
                                   attrs["params"], **kwargs)
                record["status"] = VALIDATION_STATUS
                if slot == "avr" and self.avr_profile == "ref_identificado":
                    record.update(avr_profile=self.avr_profile, status=REF_IDENTIFIED_STATUS)
            self.coverage.append(record)
        return comp, result["avr"], result["governor"]
