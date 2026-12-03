"""``.cfg`` configuration files and the names of the backups.

A ``.cfg`` is gzip of ``key:value;key:value;…;`` (with a trailing ``;``):
first the header (``ConfigurationVersion``, ``HwVersion`` with ``_`` instead
of ``:``, ``Title``, ``FmType``, ``SpecId``), then the ``id:value`` pairs
(docs/protocollo.md, «File .cfg»). Text is latin-1, as everywhere else in tlk: it never
fails and keeps every byte as it is.
"""

from __future__ import annotations

import gzip
import os
import re
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from tlk.errors import InvalidValue, MissingInput
from tlk.metadata.store import PRIVATE_FILE_MODE, data_dir, fm_type_for, private_dir

if TYPE_CHECKING:
    from tlk.session import DeviceInfo

# Order of the header keys in a .cfg file.
HEADER_KEYS = ("ConfigurationVersion", "HwVersion", "Title", "FmType", "SpecId")
# Real files are ~20 KB unpacked; a whole getcfg (6000+ ids) stays well below.
MAX_CFG_BYTES = 4 << 20

_HEADER_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_PARAM_KEY = re.compile(r"[0-9]{1,9}")
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9.-]+")


@dataclass
class CfgFile:
    header: dict[str, str] = field(default_factory=dict)
    params: dict[int, str] = field(default_factory=dict)


def cfg_from_device(info: DeviceInfo, params: dict[int, str]) -> CfgFile:
    """A ``.cfg`` of the configuration ``params`` read from the device ``info``."""
    hw = info.hardware.replace(":", "_")
    return CfgFile(
        header={
            "ConfigurationVersion": info.cfg_version,
            "HwVersion": hw,
            # Not in the device info nor in the metadata: built from the firmware
            # version, like the title seen in existing files ("CFG for FW 55.02.03++").
            "Title": f"CFG for FW {info.firmware}++",
            "FmType": fm_type_for(info.hardware) or hw,
            "SpecId": info.spec_id,
        },
        params=dict(params),
    )


def write_cfg(path: Path, cfg: CfgFile) -> None:
    """Write ``cfg`` to ``path`` atomically (temporary file, then replace).

    The file is readable by the user only (POSIX): it holds the IMEI's
    configuration, APN credentials included.
    """
    keys = [k for k in HEADER_KEYS if k in cfg.header]
    keys += [k for k in cfg.header if k not in HEADER_KEYS]
    entries = [(k, cfg.header[k]) for k in keys]
    entries += [(str(pid), cfg.params[pid]) for pid in sorted(cfg.params)]
    for key, value in entries:
        if any(ch in value for ch in ";\r\n") or not _valid_key(key):
            raise InvalidValue(f"Il valore di {key} non si può scrivere in un file .cfg")
    data = "".join(f"{key}:{value};" for key, value in entries).encode("latin-1")
    private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    try:
        # O_EXCL: never through a file (or a link) left there by someone else.
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), PRIVATE_FILE_MODE)
        with os.fdopen(fd, "wb") as f:
            f.write(gzip.compress(data, mtime=0))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_cfg(path: Path) -> CfgFile:
    """Read a ``.cfg``; ``MissingInput`` if it is missing or malformed."""
    try:
        with gzip.open(path, "rb") as f:
            data = f.read(MAX_CFG_BYTES + 1)
    except FileNotFoundError:
        raise MissingInput(f"Il file {path.name} non esiste") from None
    except (OSError, EOFError, zlib.error) as exc:
        raise _malformed(path, "non è un file .cfg compresso valido") from exc
    if len(data) > MAX_CFG_BYTES:
        raise _malformed(path, "è troppo grande")
    text = data.decode("latin-1")
    if text.endswith(";"):
        text = text[:-1]
    cfg = CfgFile()
    for entry in text.split(";") if text else []:
        key, sep, value = entry.partition(":")
        if not sep or not _valid_key(key):
            raise _malformed(path, "contiene una voce senza 'chiave:valore'")
        if _PARAM_KEY.fullmatch(key):
            target: dict = cfg.params
            k: int | str = int(key)
        else:
            target, k = cfg.header, key
        if k in target:
            raise _malformed(path, f"contiene due volte la chiave {key}")
        target[k] = value
    if not cfg.params:
        raise _malformed(path, "non contiene parametri")
    return cfg


def backup_path(info: DeviceInfo, when: datetime) -> Path:
    """``<data>/backup/<FmType>-<last 4 IMEI digits>_<YYYY-MM-DD_hh-mm>.cfg``.

    Never an existing file: a second backup in the same minute gets ``_2``,
    then ``_3``…
    """
    model = fm_type_for(info.hardware) or info.hardware.replace(":", "_")
    stem = f"{_safe(model)}-{_safe(info.imei[-4:])}_{when:%Y-%m-%d_%H-%M}"
    folder = data_dir() / "backup"
    path = folder / f"{stem}.cfg"
    counter = 2
    while path.exists():
        path = folder / f"{stem}_{counter}.cfg"
        counter += 1
    return path


def _valid_key(key: str) -> bool:
    return bool(_PARAM_KEY.fullmatch(key) or _HEADER_KEY.fullmatch(key))


def _safe(text: str) -> str:
    """Device-supplied text made safe for a file name."""
    return _UNSAFE_NAME_CHARS.sub("_", text).strip("._") or "x"


def _malformed(path: Path, reason: str) -> MissingInput:
    return MissingInput(f"Il file {path.name} {reason}")
