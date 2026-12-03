"""Imported model tables: where they live, how they are saved and loaded.

Tables are derived from the user's own copy of the Teltonika Configurator and
saved in the user's data directory, never in the repository.
"""

import json
import logging
import os
import re
import tempfile
import zipfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path

from platformdirs import user_data_dir

from tlk.errors import MetadataMissing, MissingInput
from tlk.metadata.brand import brand_resources
from tlk.metadata.bundle import extract_bundle
from tlk.metadata.params import ParamSpec, build_model_tables, cfg_versions, fm_types


log = logging.getLogger(__name__)

# Names come from XML inside the (untrusted) Configurator and end up in file names.
_SAFE_NAME = re.compile(r"[A-Za-z0-9._:-]+")

# Largest executable accepted from a zip (the Configurator is a few hundred MiB).
MAX_EXE_BYTES = 1 << 30

# Version of the saved table. 1 (no "schema" key): types and limits only.
# 2: also "descrizione" (the English description) and "sezione" (the menu
# page) of every parameter, and "sezioni", the pages in menu order.
SCHEMA = 2
# ParamSpec field -> JSON key, where they differ (the newer keys are Italian).
_JSON_KEYS = {"description": "descrizione", "section": "sezione"}
_FIELDS = {v: k for k, v in _JSON_KEYS.items()}


@dataclass
class TableInfo:
    """What a saved table says about itself: its format and its pages in menu order."""

    schema: int
    sections: list[str]


@dataclass
class ModelKey:
    hw: str  # e.g. "GH52:1"
    cfg_version: str  # e.g. "7.0.47"
    fm_type: str  # e.g. "GH5200"


def data_dir() -> Path:
    """User data directory; ``TLK_DATA_DIR`` overrides it (used by the tests)."""
    return Path(os.environ.get("TLK_DATA_DIR") or user_data_dir("tlk"))


PRIVATE_DIR_MODE = 0o700  # backups and logs hold IMEI, APN credentials, raw log lines
PRIVATE_FILE_MODE = 0o600


def private_dir(folder: Path) -> Path:
    """Create ``folder``; on POSIX the data folder and its sub-folders are the user's only.

    Only the data folder and what lies inside it are made private: a folder
    the user chose elsewhere (``tlk backup FILE``) keeps its permissions.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "posix":
        return folder
    root = data_dir()
    try:
        inside = folder.resolve().relative_to(root.resolve())
    except ValueError:
        return folder  # not in the data folder
    current = root
    for part in ("", *inside.parts):
        current = current / part if part else current
        try:
            current.chmod(PRIVATE_DIR_MODE)
        except OSError:
            pass  # not ours to change: the files themselves are still 0600
    return folder


def _norm_hw(hw: str) -> str:
    """Devices report ``GH52_1`` in the .cfg header, the XML says ``GH52:1``."""
    return hw.replace("_", ":")


def _models_dir() -> Path:
    return data_dir() / "modelli"


def _is_safe(name: str) -> bool:
    return bool(_SAFE_NAME.fullmatch(name)) and ".." not in name


def _table_path(hw: str, cfg_version: str) -> Path:
    """The table's file. No ``:`` in the name (on NTFS it opens an alternate data stream)."""
    if not (_is_safe(hw) and _is_safe(cfg_version)):
        raise MetadataMissing(
            f"Nome di modello o versione non valido ({hw!r}, {cfg_version!r}): "
            "esegui 'tlk importa-configurator <zip>' con il Configurator per quel modello"
        )
    return _models_dir() / f"{_norm_hw(hw).replace(':', '_')}_{cfg_version.replace(':', '_')}.json"


def _existing_table_path(hw: str, cfg_version: str) -> Path:
    """The table's file; a table saved before the names lost their ``:`` still loads."""
    path = _table_path(hw, cfg_version)
    if not path.is_file() and ":" in cfg_version:
        legacy = _models_dir() / f"{_norm_hw(hw).replace(':', '_')}_{cfg_version}.json"
        if legacy.is_file():
            return legacy
    return path


def _save(key: ModelKey, table: dict[int, ParamSpec], sections: list[str] | None = None) -> None:
    """Write the table; ``sections`` defaults to the pages in the order of their first id."""
    path = _table_path(key.hw, key.cfg_version)
    private_dir(path.parent)
    if sections is None:
        sections = list(dict.fromkeys(spec.section for spec in table.values() if spec.section))
    data = {
        "schema": SCHEMA,
        "modello": key.hw,
        "versione_cfg": key.cfg_version,
        "fm_type": key.fm_type,
        "sezioni": sections,
        "parametri": {str(pid): _to_json(spec) for pid, spec in table.items()},
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _to_json(spec: ParamSpec) -> dict:
    return {_JSON_KEYS.get(name, name): value for name, value in asdict(spec).items()}


def _from_json(data: dict) -> ParamSpec:
    return ParamSpec(**{_FIELDS.get(name, name): value for name, value in data.items()})


def _read(hw: str, cfg_version: str) -> tuple[Path, dict]:
    path = _existing_table_path(hw, cfg_version)
    if not path.is_file():
        raise MetadataMissing(
            f"Mancano i metadati del modello {_norm_hw(hw)} con configurazione {cfg_version}: "
            "esegui 'tlk importa-configurator <zip>' con il Configurator per quel modello"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("not an object")
    except (OSError, ValueError, TypeError) as exc:
        raise _damaged(path, exc) from exc
    return path, data


def _damaged(path: Path, exc: BaseException) -> MetadataMissing:
    return MetadataMissing(
        f"Il file dei metadati {path.name} è danneggiato ({exc}): "
        "importa di nuovo il Configurator con 'tlk importa-configurator <zip>'"
    )


def load_table(hw: str, cfg_version: str) -> dict[int, ParamSpec]:
    """Table of an imported model; ``MetadataMissing`` when it was never imported.

    A table saved before ``SCHEMA`` 2 loads too, without descriptions and sections.
    """
    path, data = _read(hw, cfg_version)
    try:
        return {int(pid): _from_json(spec) for pid, spec in data["parametri"].items()}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _damaged(path, exc) from exc


def table_info(hw: str, cfg_version: str) -> TableInfo:
    """Format and menu pages of an imported table; ``MetadataMissing`` as ``load_table``."""
    _, data = _read(hw, cfg_version)
    schema = data.get("schema", 1)
    sections = data.get("sezioni") or []
    if not isinstance(schema, int) or not isinstance(sections, list):
        return TableInfo(1, [])
    return TableInfo(schema, [str(name) for name in sections])


def fm_type_for(hw: str) -> str | None:
    """FmType (e.g. ``GH5200``) of an imported model, ``None`` if not imported."""
    hw = _norm_hw(hw)
    if not _is_safe(hw) or not _models_dir().is_dir():
        return None
    prefix = hw.replace(":", "_") + "_"
    for path in sorted(_models_dir().iterdir()):
        if not (path.name.startswith(prefix) and path.suffix == ".json"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("modello") == hw and data.get("fm_type"):
                return str(data["fm_type"])
        except (OSError, ValueError, AttributeError):
            continue  # corrupt file: look at the next one
    return None


def _find_exe(path: Path, work: Path) -> Path:
    if path.suffix.lower() != ".zip":
        return path
    try:
        with zipfile.ZipFile(path) as z:
            exes = [i for i in z.infolist() if i.filename.lower().endswith(".exe")]
            if not exes:
                raise MissingInput(f"Nello zip {path.name} non c'è nessun file .exe")
            biggest = max(exes, key=lambda i: i.file_size)
            dest = work / "configurator.exe"
            copied = 0
            with z.open(biggest) as src, dest.open("wb") as dst:
                while chunk := src.read(1 << 20):
                    copied += len(chunk)
                    if copied > MAX_EXE_BYTES:
                        raise MissingInput(
                            f"L'eseguibile nello zip {path.name} supera il limite di "
                            f"{MAX_EXE_BYTES // 2**20} MiB: file non valido o troppo grande"
                        )
                    dst.write(chunk)
            return dest
    except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError) as exc:
        raise MissingInput(f"{path.name} non è uno zip leggibile: {exc}") from exc


def import_configurator(path: Path) -> list[ModelKey]:
    """Import the models of a Configurator (official zip or its .exe) and save their tables.

    For every hardware version of ``Hardware.xml`` that the extension XML
    mentions, one table per configuration version that mentions it is saved.
    """
    path = Path(path)
    if not path.is_file():
        raise MissingInput(f"File non trovato: {path}")
    with tempfile.TemporaryDirectory(prefix="tlk-cfg-") as tmp:
        work = Path(tmp)
        extract_bundle(_find_exe(path, work), work / "bundle")
        dlls = [p for p in (work / "bundle").rglob("*") if p.name.lower() == "brand.dll"]
        if not dlls:
            raise MissingInput("Nel Configurator non c'è Brand.dll: è la versione giusta?")
        xml = brand_resources(dlls[0])
    keys = []
    for hw, fm_type in fm_types(xml).items():
        if not _is_safe(hw):
            log.debug("Modello ignorato, nome non valido: %r", hw)
            continue
        versions = [v for v in cfg_versions(xml, hw) if _is_safe(v)]
        if not versions:
            continue
        for cfg, table in build_model_tables(xml, hw, versions).items():
            key = ModelKey(hw=hw, cfg_version=cfg, fm_type=fm_type)
            _save(key, table.specs, table.sections)
            keys.append(key)
    return keys
