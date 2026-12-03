"""Profiles (sets of parameters to apply), diffs and Italian parameter names.

A profile is a YAML file ``{modello, nome, parametri: [{id, valore, nota?}]}``.
Values are strings in the model, as in the device config. Parameters that
belong to one device or one SIM (APN, Bluetooth, phone numbers) and the
keyword (id 10) never go in a profile.
"""

import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import yaml

from tlk.cfgfile import CfgFile
from tlk.errors import InvalidValue, MissingInput
from tlk.metadata.params import ParamSpec, same_value

KEYWORD_ID = 10

# Characters the text protocol cannot carry inside a value (docs/protocollo.md).
_FORBIDDEN_VALUE_CHARS = (";", ":", "\r", "\n")


def excluded_reason(param_id: int) -> str | None:
    """Why ``param_id`` cannot be in a profile, in Italian; None when it can."""
    if param_id == KEYWORD_ID:
        return "è la keyword del dispositivo e non si scrive mai"
    if 2001 <= param_id <= 2003:
        return "APN, utente e password sono della SIM, non del profilo"
    if param_id in (801, 802):
        return "nome e PIN Bluetooth sono del singolo dispositivo"
    if 4000 <= param_id <= 4199 or 6000 <= param_id <= 6009:
        return "i numeri di telefono sono del singolo dispositivo"
    return None


@dataclass
class Profile:
    modello: str
    nome: str
    parametri: dict[int, str] = field(default_factory=dict)
    note: dict[int, str] = field(default_factory=dict)


@dataclass
class Change:
    id: int
    label: str
    current: str | None
    target: str
    include: bool = True


# YAML 1.1 turns some unquoted values into other numbers: 010 is 8 (octal),
# 1:30 is 90 (base 60), 0x1F is 31, 1_000 is 1000. ``id`` and ``valore`` keep
# their text (``_Scalar``); an unquoted number whose text is not a plain
# decimal is refused, so nothing different from what was written is sent.
_PLAIN_INT = re.compile(r"-?(?:0|[1-9][0-9]*)")
_PLAIN_DECIMAL = re.compile(r"-?[0-9]+\.[0-9]+")
_RAW_KEYS = ("id", "valore")
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_STR_TAG = "tag:yaml.org,2002:str"
QUOTE_HINT = "scrivi il valore tra virgolette, così resta il testo che hai scritto"


@dataclass(frozen=True)
class _Scalar:
    """A scalar of ``id`` or ``valore`` as written in the file."""

    text: str
    tag: str
    quoted: bool


class _ProfileLoader(yaml.SafeLoader):
    """SafeLoader that keeps ``id`` and ``valore`` as their source text."""


def _construct_mapping(loader: _ProfileLoader, node: yaml.MappingNode) -> dict:
    loader.flatten_mapping(node)
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        try:
            hash(key)
        except TypeError:
            raise yaml.constructor.ConstructorError(
                None, None, "chiave non valida", key_node.start_mark
            ) from None
        if key in _RAW_KEYS and isinstance(value_node, yaml.ScalarNode):
            mapping[key] = _Scalar(value_node.value, value_node.tag, value_node.style is not None)
        else:
            mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


_ProfileLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _id_of(path: Path, value: object) -> int:
    """A parameter id: a plain decimal integer, as written."""
    if isinstance(value, _Scalar) and not value.quoted and value.tag == _INT_TAG:
        if _PLAIN_INT.fullmatch(value.text) and not value.text.startswith("-"):
            return int(value.text)
    raise InvalidValue(f"Nel profilo {path.name} c'è un id che non è un numero intero")


def _value_to_str(param_id: int, value: object) -> str:
    if isinstance(value, _Scalar):
        if value.quoted or value.tag == _STR_TAG:
            text = value.text
        elif (value.tag == _INT_TAG and _PLAIN_INT.fullmatch(value.text)) or (
            value.tag == _FLOAT_TAG and _PLAIN_DECIMAL.fullmatch(value.text)
        ):
            text = value.text  # 40, 0.7: what was written
        else:
            # true, null, 010, 1:30, 0x1F: YAML would read something else.
            raise InvalidValue(f"Il parametro {param_id} ha un valore che YAML legge in un altro modo: {QUOTE_HINT}")
    else:
        # A list or a mapping: neither a number nor a text.
        raise InvalidValue(f"Il parametro {param_id} ha un valore che non è un numero né un testo")
    if any(ch in text for ch in _FORBIDDEN_VALUE_CHARS):
        raise InvalidValue(
            f"Il parametro {param_id} ha un valore con caratteri che il dispositivo non gestisce"
        )
    return text


def load_profile(path: Path) -> Profile:
    """Read a profile file. ``InvalidValue`` for a bad id or value, ``MissingInput`` for a bad shape."""
    path = Path(path)
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_ProfileLoader)  # noqa: S506 - SafeLoader
    except OSError:
        raise MissingInput(f"Non riesco a leggere il profilo {path.name}") from None
    except (yaml.YAMLError, UnicodeDecodeError):
        raise MissingInput(f"Il profilo {path.name} non è un file YAML valido") from None
    if not isinstance(data, dict):
        raise MissingInput(f"Il profilo {path.name} non ha il formato atteso")
    modello = data.get("modello")
    entries = data.get("parametri")
    if not isinstance(modello, str) or not modello.strip():
        raise MissingInput(f"Nel profilo {path.name} manca il campo «modello»")
    if not isinstance(entries, list):
        raise MissingInput(f"Nel profilo {path.name} manca l'elenco «parametri»")
    nome = data.get("nome")
    profile = Profile(modello=modello.strip(), nome=nome.strip() if isinstance(nome, str) else "")
    for entry in entries:
        if not isinstance(entry, dict) or "id" not in entry or "valore" not in entry:
            raise MissingInput(f"Nel profilo {path.name} un parametro non ha «id» e «valore»")
        param_id = _id_of(path, entry["id"])
        reason = excluded_reason(param_id)
        if reason:
            raise InvalidValue(f"Il parametro {param_id} non può stare in un profilo: {reason}")
        if param_id in profile.parametri:
            raise InvalidValue(f"Il parametro {param_id} compare più di una volta nel profilo")
        profile.parametri[param_id] = _value_to_str(param_id, entry["valore"])
        note = entry.get("nota")
        if isinstance(note, str) and note:
            profile.note[param_id] = note
    return profile


def diff(
    config: dict[int, str],
    target: dict[int, str],
    names: dict[int, str],
    specs: dict[int, ParamSpec] | None = None,
) -> list[Change]:
    """The parameters of ``target`` whose value differs from ``config``, by id.

    "Differs" as ``same_value`` says (a decimal "0.7" is the device's
    "0.700000"). A parameter missing from ``config`` has ``current=None``.
    Pure: no I/O.
    """
    changes = []
    for param_id in sorted(target):
        current = config.get(param_id)
        if current is not None and same_value(
            specs.get(param_id) if specs else None, current, target[param_id]
        ):
            continue
        label = names.get(param_id) or f"Parametro {param_id}"
        changes.append(Change(id=param_id, label=label, current=current, target=target[param_id]))
    return changes


def profile_from_cfg(cfg: CfgFile) -> dict[int, str]:
    """The parameters of a config file, to compare with or to restore."""
    return dict(cfg.params)


def italian_names() -> dict[int, str]:
    """Italian names of the parameters the tasks use (package data)."""
    text = resources.files("tlk").joinpath("names_it.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    return {int(key): str(value) for key, value in data.items()}
