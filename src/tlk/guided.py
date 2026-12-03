"""Rules shared by the headless commands and the guided tasks of the TUI.

Masking of secret values, the model check of a profile, the restore plan of
a ``.cfg`` (the IMEI rule) and the end of a diagnosis. No Textual here: the
headless commands never load it.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from pathlib import Path

from tlk.cfgfile import CfgFile
from tlk.diagnosis import Finding, diagnose
from tlk.errors import MetadataMissing, MissingInput, ProtocolError
from tlk.logparse import LogEvent
from tlk.metadata.params import SECRET_IDS, ParamSpec, same_value, validate
from tlk.metadata.store import fm_type_for, load_table
from tlk.profiles import KEYWORD_ID, Change, excluded_reason
from tlk.session import DeviceInfo, DeviceSession
from tlk.status import DeviceStatus
from tlk.textproto import chunk_setparam

# SECRET_IDS lives in tlk.metadata.params (validation never echoes those
# values) and is re-exported here for the screens and the headless commands.
MASK = "(riservato)"

# "<FmType>-<last 4 IMEI digits>_<YYYY-MM-DD_hh-mm>[_n].cfg" (cfgfile.backup_path).
_BACKUP_NAME = re.compile(r"-(\d{4})_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}(?:_\d+)?\.cfg$", re.IGNORECASE)


# --- masking ------------------------------------------------------------------


def masked(pid: int, value: str | None, shown: set[int]) -> str | None:
    """``MASK`` for a secret value whose id is not in ``shown``."""
    if value is None or pid not in SECRET_IDS or pid in shown:
        return value
    return MASK


def mask_values(values: dict[int, str], shown: set[int]) -> dict[int, str]:
    return {pid: masked(pid, value, shown) for pid, value in values.items()}


def mask_changes(changes: list[Change], shown: set[int]) -> list[Change]:
    return [
        dataclasses.replace(
            c, current=masked(c.id, c.current, shown), target=masked(c.id, c.target, shown)
        )
        for c in changes
    ]


# --- model and values ---------------------------------------------------------


def norm_hw(hw: str) -> str:
    return hw.replace("_", ":")


def specs_for(info: DeviceInfo) -> dict[int, ParamSpec] | None:
    """The metadata table of the device, or None when it was never imported."""
    try:
        return load_table(info.hardware, info.cfg_version)
    except MetadataMissing:
        return None


def validated(values: dict[int, str], specs: dict[int, ParamSpec] | None) -> dict[int, str]:
    """Values as ``write_config`` sends them; ``InvalidValue`` before any config mode."""
    targets = {pid: validate(specs.get(pid) if specs else None, value) for pid, value in values.items()}
    chunk_setparam(targets)  # the same checks as the real commands
    return targets


def model_check(model: str, info: DeviceInfo) -> list[str]:
    """Warnings; ``MissingInput`` when the profile is surely for another model."""
    wanted = norm_hw(model.strip())
    if wanted.upper() == norm_hw(info.hardware).upper():
        return []
    fm_type = fm_type_for(info.hardware)
    if fm_type is None:
        return [
            f"Non posso verificare che «{model}» sia il modello del dispositivo "
            f"({info.hardware}): mancano i metadati."
        ]
    if wanted.upper() == fm_type.upper():
        return []
    raise MissingInput(
        f"Il profilo è per il modello {model}, il dispositivo è un {fm_type} ({info.hardware})"
    )


# --- restore ------------------------------------------------------------------


def imei_of_file(path: Path) -> str | None:
    """The last 4 IMEI digits in the name of a tlk backup; None for any other name."""
    match = _BACKUP_NAME.search(path.name)
    return match.group(1) if match else None


@dataclass
class RestorePlan:
    """What restoring a ``.cfg`` on a device may write.

    A ``.cfg`` holds no IMEI: only the name of a tlk backup tells the device.
    From another device, or one of unknown origin, the SIM and device-specific
    ids (``excluded``) are never written; the keyword (10) never is.
    """

    file_imei: str | None
    device_imei: str
    same_device: bool
    wanted: dict[int, str] = field(default_factory=dict)
    excluded: list[int] = field(default_factory=list)

    @property
    def imei_reason(self) -> str:
        """Why the file may not be this device's, in Italian (for the extra confirmation)."""
        if not self.device_imei:
            return "Il dispositivo non ha comunicato il suo IMEI: non posso verificare che il file sia suo."
        if self.file_imei is None:
            reason = "dal nome del file non posso sapere di quale dispositivo sia"
        else:
            reason = f"il file è del dispositivo con IMEI che finisce per {self.file_imei}"
        return f"Il dispositivo ha IMEI che finisce per {self.device_imei[-4:]} e {reason}."


def plan_restore(path: Path, cfg: CfgFile, info: DeviceInfo) -> RestorePlan:
    """The restore plan of ``cfg`` (read from ``path``); ``MissingInput`` for another model."""
    file_hw = cfg.header.get("HwVersion")
    if file_hw and norm_hw(file_hw).upper() != norm_hw(info.hardware).upper():
        raise MissingInput(
            f"Il file è per il modello {norm_hw(file_hw)}, il dispositivo è {info.hardware}: "
            "non lo ripristino"
        )
    file_imei = imei_of_file(path)
    device_imei = info.imei or ""
    same_device = bool(device_imei) and file_imei == device_imei[-4:]
    excluded = sorted(pid for pid in cfg.params if not same_device and excluded_reason(pid))
    wanted = {
        pid: value
        for pid, value in cfg.params.items()
        if pid != KEYWORD_ID and pid not in excluded
    }
    return RestorePlan(file_imei, device_imei, same_device, wanted, excluded)


def restore_pending(
    plan: RestorePlan, config: dict[int, str], specs: dict[int, ParamSpec] | None = None
) -> tuple[dict[int, str], list[int]]:
    """``(pending, ignored)``: the values that differ on the device, the ids it does not have.

    "Differ" as ``same_value`` says: a decimal "0.7" in the file is the device's "0.700000".
    """
    ignored = sorted(pid for pid in plan.wanted if pid not in config)
    pending = {
        pid: v
        for pid, v in plan.wanted.items()
        if pid in config and not same_value(specs.get(pid) if specs else None, config[pid], v)
    }
    return pending, ignored


# --- diagnosis ----------------------------------------------------------------


@dataclass
class DiagnosisOutcome:
    findings: list[Finding]
    status: DeviceStatus
    events: list[LogEvent]
    config: dict[int, str]
    warnings: list[str]


def protected(session: DeviceSession) -> bool:
    status = session.sec_status()
    return status.protected and not status.authorized


def finish_diagnosis(
    session: DeviceSession, info: DeviceInfo, is_protected: bool, read_config: bool
) -> DiagnosisOutcome:
    """After listening to the log: status, configuration (unless protected), findings.

    The caller has already stopped keeping the log events: the first request
    without subscribers turns the device log off again.
    """
    # A device that ignores FMBX would hold the port for the whole timeout.
    status = session.status_from_log() if session.fmbx_missing else session.status()
    events = session.log_events()
    config: dict[int, str] = {}
    warnings: list[str] = []
    # APN, server, sleep and record start are the core of "why doesn't it
    # connect": read by default (getcfg only), never on a protected device.
    if read_config and not is_protected:
        try:
            config = session.read_config()
        except ProtocolError as exc:
            # The diagnosis is still worth having without the configuration.
            warnings.append(
                f"Non sono riuscito a leggere la configurazione ({exc.message}): "
                "APN, server, sonno e orario dei record non sono stati controllati."
            )
    if read_config and is_protected:
        warnings.append("Dispositivo protetto da keyword: la configurazione non è stata letta.")
    findings = diagnose(info, status, events, config)  # never shows LogEvent.raw
    return DiagnosisOutcome(findings, status, events, config, warnings)
