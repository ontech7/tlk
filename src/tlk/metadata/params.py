"""Parameter metadata (types, limits, enums) and value validation.

The table is an approximation built from the imported resources: ``Base`` first,
then the ``<Software>`` blocks of the extension in document order up to the
requested configuration version, ``<Remove>`` skipped, ``<Hardware>`` blocks
kept only when they match the model, the last definition of an id wins.
Placeholders, ``DiffFor`` chains, ``Specs`` files and generated id ranges are
not resolved, so an id missing from the table is not necessarily invalid.

The same pass finds the menu page each id sits on (its
``section``): a named element at the top of ``Base`` (``System``, ``GPRS``…),
or a named element brought by an added ``<Item>`` whose placeholder is on no
page; an ``<Item>`` filling a placeholder lands on that placeholder's page.
The English description of the localization is kept as ``description``.
"""

import math
import re
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

from tlk.errors import InvalidValue, MetadataMissing, MissingInput

_BASE = "FMB.Base.xml"
_EXTENSION = "FMB.BaseExtension.xml"
_COLLECTIONS = "FMB.Collections.xml"
_HARDWARE = "FMB.Hardware.xml"
_LOCALIZATION = "Localization.en_US"

# Characters the text protocol cannot carry inside a value.
_FORBIDDEN = (";", ":", "\r", "\n")

# Values never shown unless the user named the id (command line) or typed the
# value (TUI): APN user and password, Bluetooth PIN, SMS login and password.
# Validation messages never echo them. The keyword (10) is never read nor written.
SECRET_IDS = frozenset({2002, 2003, 802, 3003, 3004})

_INT_RANGES = {
    "Byte": (0, 2**8 - 1),
    "Int32": (-(2**31), 2**31 - 1),
    "UInt32": (0, 2**32 - 1),
    "Int64": (-(2**63), 2**63 - 1),
    "UInt64": (0, 2**64 - 1),
}
_FLOAT_TYPES = {"Float", "Double"}
_NOT_PARAMETERS = {"Rule", "If", "Keyword"}
# Named elements that are parts of a page, never a page of their own.
_NOT_PAGES = {"IOItem", "Column"}
DESCRIPTION_MAX = 600  # characters kept of a tooltip
PAGE_NAME_MAX = 60  # characters kept of a page name
_TOOLTIP_FIELD = re.compile(r"\{(\w+)\}")


@dataclass
class ParamSpec:
    id: int
    label_en: str
    ptype: str  # "int" | "float" | "string" | "enum" | "bitmask"
    min: int | float | None = None
    max: int | float | None = None
    default: str | None = None
    max_len: int | None = None
    regex: str | None = None
    choices: dict[str, str] | None = None
    units: str | None = None
    mask: int | None = None  # bitmask only: allowed bits; None = derive from choices
    description: str | None = None  # English description from the imported metadata
    section: str | None = None  # menu page in the imported metadata, as named there


@dataclass
class ModelTable:
    """One configuration version of a model: the specs and the pages in menu order."""

    specs: dict[int, ParamSpec]
    sections: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- XML helpers


def find_resource(xml: dict[str, bytes], part: str) -> bytes | None:
    for name, data in xml.items():
        if part in name:
            return data
    return None


def _require(xml: dict[str, bytes], part: str) -> ET.Element:
    data = find_resource(xml, part)
    if data is None:
        raise MetadataMissing(f"Nel Configurator manca la risorsa {part}")
    return _parse(data, part)


def _parse(data: bytes, what: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise MissingInput(f"La risorsa {what} del Configurator non è un XML valido: {exc}") from exc


def hw_matches(patterns: str, hw: str) -> bool:
    """``patterns`` is a comma-separated list of regexes (e.g. ``TFT100:[1-3]``)."""
    for pat in patterns.split(","):
        pat = pat.strip()
        try:
            if re.fullmatch(pat, hw):
                return True
        except re.error:
            if pat == hw:
                return True
    return False


def fm_types(xml: dict[str, bytes]) -> dict[str, str]:
    """Hardware version -> FmType, from ``Hardware.xml`` (``GH52:1`` -> ``GH5200``)."""
    root = _require(xml, _HARDWARE)
    return {
        e.get("Version", ""): e.get("FmType", "")
        for e in root.iter("HardwareVersionType")
        if e.get("Version")
    }


def cfg_versions(xml: dict[str, bytes], hw: str) -> list[str]:
    """``<Software Version>`` values (document order) with a ``<Hardware>`` block for ``hw``."""
    return [
        sw.get("Version", "")
        for sw in _require(xml, _EXTENSION).findall("Software")
        if any(hw_matches(h.get("Version", ""), hw) for h in sw.iter("Hardware"))
    ]


def _collections(root: ET.Element) -> dict[str, tuple[str | None, dict[str, str]]]:
    """Collection name -> (Mask text or None, value -> text)."""
    out = {}
    for c in root.iter("CollectionConfiguration"):
        items = {i.get("Value", ""): i.get("Text", "") for i in c.iter("CollectionItem")}
        out[c.get("Name", "")] = (c.get("Mask"), items)
    return out


_MAX_BIT = 1024  # sanity bound on a bit index taken from the XML
_MAX_MASK_DIGITS = 64


def _item_bits(items: dict[str, str] | None) -> list[int]:
    return [int(k) for k in (items or {}) if k.isdigit() and int(k) <= _MAX_BIT]


def _range_mask(items: dict[str, str] | None) -> int | None:
    """All bits up to the highest item index (items are only labels), None without items."""
    bits = _item_bits(items)
    return (1 << (max(bits) + 1)) - 1 if bits else None


def _allowed_bits(mask: str | None, items: dict[str, str] | None) -> int | None:
    """Bits a bitmask value may use: the hex Mask united with the item bits.

    A Mask that does not parse, or is 0, tells nothing: fall back to the whole
    range up to the highest item, so a valid value is never rejected.
    """
    try:
        mask_int = int(mask, 16) if mask and len(mask) <= _MAX_MASK_DIGITS else 0
    except ValueError:
        mask_int = 0
    if not mask_int:
        return _range_mask(items)
    return mask_int | sum(1 << b for b in _item_bits(items))


def _localization(xml: dict[str, bytes]) -> tuple[dict[int, str], dict[int, str]]:
    """``(labels, tooltips)`` by id, whitespace collapsed (the last non-empty one wins)."""
    data = find_resource(xml, _LOCALIZATION)
    if data is None:
        return {}, {}
    labels: dict[int, str] = {}
    tooltips: dict[int, str] = {}
    for p in _parse(data, _LOCALIZATION).iter("Parameter"):
        pid = p.get("Id", "")
        if not pid.isdigit():
            continue
        for tag, out in (("Label", labels), ("Tooltip", tooltips)):
            text = " ".join((p.findtext(tag) or "").split())
            if text:
                out[int(pid)] = text
    return labels, tooltips


def _description(tooltip: str | None, spec: "ParamSpec") -> str | None:
    """The tooltip with ``{min}``, ``{max}``, ``{default}`` filled in, other fields as ``?``."""
    if not tooltip:
        return None
    known = {"min": spec.min, "max": spec.max, "default": spec.default}

    def fill(match: re.Match) -> str:
        value = known.get(match.group(1))
        return "?" if value is None else str(value)

    text = _TOOLTIP_FIELD.sub(fill, tooltip)
    if len(text) > DESCRIPTION_MAX:
        text = text[: DESCRIPTION_MAX - 1].rstrip() + "…"
    return text


# ----------------------------------------------------------------- build_table


@dataclass
class _Pass:
    """One pass over the XML for one model: the winning element of each id and its page."""

    hw: str
    found: dict[int, ET.Element] = field(default_factory=dict)
    sections: dict[int, str] = field(default_factory=dict)
    placeholders: dict[str, str] = field(default_factory=dict)  # Guid -> page
    pages: list[str] = field(default_factory=list)  # first seen first


def _walk(el: ET.Element, state: _Pass, page: str | None = None, pages_here: bool = False) -> None:
    """``pages_here``: a named child of ``el`` is a page (top of Base, or an unplaced item)."""
    if el.tag == "Remove":
        return
    if el.tag == "Hardware" and not hw_matches(el.get("Version", ""), state.hw):
        return
    name = " ".join((el.get("Name") or "").split())[:PAGE_NAME_MAX]
    if pages_here and name and el.tag not in _NOT_PAGES:
        page = name
        if page not in state.pages:
            state.pages.append(page)
    children_are_pages = False
    guid = el.get("Guid", "")
    if el.tag == "Item" and guid:
        # The item fills the placeholder with that Guid: it lands on its page.
        page = state.placeholders.get(guid)
        children_are_pages = page is None
    elif el.tag == "Placeholder" and guid and page:
        state.placeholders.setdefault(guid, page)
    pid = el.get("ParameterId", "")
    if pid.isdigit() and el.tag not in _NOT_PARAMETERS:
        state.found[int(pid)] = el
        if page:
            state.sections[int(pid)] = page  # a redefinition outside any page keeps it
    for child in el:
        _walk(child, state, page, children_are_pages)


def _number(text: str | None, as_int: bool) -> int | float | None:
    if text is None or not text.strip():
        return None
    text = text.strip()
    if as_int:
        try:
            return int(text)  # exact, also for 64-bit bounds
        except ValueError:
            pass
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    if as_int:
        return int(value) if value == int(value) else None
    return value


def _regex(validate: str | None) -> str | None:
    for part in (validate or "").split(";"):
        part = part.strip()
        if part.startswith("Regex"):
            pattern = part[len("Regex") :]
            try:
                re.compile(pattern)
            except re.error:
                return None
            return pattern
    return None


def _spec(
    pid: int,
    el: ET.Element,
    label: str,
    colls: dict,
    tooltip: str | None = None,
    section: str | None = None,
    found: dict[int, ET.Element] | None = None,
) -> ParamSpec:
    spec = _bare_spec(pid, el, label, colls, found)
    spec.description = _description(tooltip, spec)
    spec.section = section
    return spec


def _bound(
    el: ET.Element, side: str, as_int: bool, found: dict[int, ET.Element] | None
) -> int | float | None:
    """``Min`` or ``Max`` of ``el``; without it, that of the id named by ``MinId``/``MaxId``.

    ``MinId="1803"`` says the lower bound is the *value* of 1803 on the device, so
    1803's own lower bound is the widest bound that is still true (an outer bound).
    """
    value = _number(el.get(side), as_int)
    ref = el.get(f"{side}Id", "")
    if value is None and ref.isdigit() and found and int(ref) in found:
        value = _number(found[int(ref)].get(side), as_int)
    return value


def _bare_spec(
    pid: int, el: ET.Element, label: str, colls: dict, found: dict[int, ET.Element] | None = None
) -> ParamSpec:
    ptype_xml = el.get("ParameterType", "")
    base = {
        "id": pid,
        "label_en": label,
        "default": el.get("Default") or None,
        "units": el.get("Units") or None,
    }
    name = el.get("Collection")
    if name:
        mask, items = colls.get(name, (None, None))
        if mask is None:
            return ParamSpec(ptype="enum", choices=items, **base)
        return ParamSpec(ptype="bitmask", choices=items, mask=_allowed_bits(mask, items), **base)
    if ptype_xml in _FLOAT_TYPES:
        return ParamSpec(
            ptype="float", min=_bound(el, "Min", False, found), max=_bound(el, "Max", False, found), **base
        )
    if ptype_xml in _INT_RANGES or el.tag in ("NumberInput", "DropDownList"):
        low, high = _INT_RANGES.get(ptype_xml, _INT_RANGES["Int32"])
        lo = _bound(el, "Min", True, found)
        hi = _bound(el, "Max", True, found)
        return ParamSpec(
            ptype="int", min=low if lo is None else lo, max=high if hi is None else hi, **base
        )
    max_len = _number(el.get("TextMaxLength"), True)
    return ParamSpec(ptype="string", max_len=max_len, regex=_regex(el.get("Validate")), **base)


def build_model_tables(xml: dict[str, bytes], hw: str, versions: list[str]) -> dict[str, ModelTable]:
    """One table per requested configuration version, in a single pass over the XML."""
    wanted = set(versions)
    state = _Pass(hw)
    for top in _require(xml, _BASE):
        _walk(top, state, pages_here=True)  # the menu pages
    colls = _collections(_require(xml, _COLLECTIONS))
    labels, tooltips = _localization(xml)
    tables: dict[str, ModelTable] = {}
    for sw in _require(xml, _EXTENSION).findall("Software"):
        _walk(sw, state)
        version = sw.get("Version", "")
        if version in wanted:
            specs = {
                pid: _spec(
                    pid,
                    el,
                    labels.get(pid) or el.get("Label", ""),
                    colls,
                    tooltips.get(pid),
                    state.sections.get(pid),
                    state.found,
                )
                for pid, el in sorted(state.found.items())
            }
            used = {spec.section for spec in specs.values()}
            tables[version] = ModelTable(specs, [page for page in state.pages if page in used])
        if len(tables) == len(wanted):
            break
    missing = wanted - set(tables)
    if missing:
        raise MetadataMissing(
            f"La versione di configurazione {sorted(missing)[0]} non esiste nel Configurator importato"
        )
    return tables


def build_tables(
    xml: dict[str, bytes], hw: str, versions: list[str]
) -> dict[str, dict[int, ParamSpec]]:
    """One id -> spec table per requested configuration version."""
    return {version: table.specs for version, table in build_model_tables(xml, hw, versions).items()}


def build_table(xml: dict[str, bytes], hw: str, cfg_version: str) -> dict[int, ParamSpec]:
    """Flat id -> spec table for ``hw`` at configuration version ``cfg_version``."""
    return build_tables(xml, hw, [cfg_version])[cfg_version]


# -------------------------------------------------------------------- validate


def _bad(spec: ParamSpec | None, reason: str) -> InvalidValue:
    prefix = f"Parametro {spec.id}: " if spec else ""
    return InvalidValue(prefix + reason)


def _shown(spec: ParamSpec, text: str, quoted: bool = True) -> str:
    """The value as an error message may echo it: never a secret one."""
    if spec.id in SECRET_IDS:
        return "il valore"
    return f"'{text}'" if quoted else text


def _fmt(n: int | float | None) -> str:
    return "?" if n is None else str(n)


def validate(spec: ParamSpec | None, value: str) -> str:
    """Return the normalized value, or raise ``InvalidValue`` (Italian message)."""
    if any(ch in value for ch in _FORBIDDEN):
        raise _bad(spec, "il valore non può contenere ';', ':' o a capo (il protocollo non li gestisce)")
    if spec is None:
        return value
    text = value.strip()
    if spec.ptype == "int":
        return _validate_int(spec, text)
    if spec.ptype == "float":
        return _validate_float(spec, text)
    if spec.ptype == "enum":
        return _validate_enum(spec, text)
    if spec.ptype == "bitmask":
        return _validate_bitmask(spec, text)
    return _validate_string(spec, value)


# The device keeps decimal values with this many decimals (124 reads "0.700000").
DEVICE_DECIMALS = 6
_INTEGER = re.compile(r"[+-]?\d{1,40}")


def same_value(spec: ParamSpec | None, current: str | None, wanted: str | None) -> bool:
    """Is ``wanted`` what the device already holds as ``current``?

    Decimal parameters compare as numbers at the device's precision ("0.7" is
    "0.700000"), integers as numbers ("05070" is "5070"). Without a spec only
    the surrounding blanks are ignored: nothing else is guessed.
    """
    if current is None or wanted is None:
        return current == wanted
    if spec is None:
        return current.strip() == wanted.strip()
    a, b = current.strip(), wanted.strip()
    if spec.ptype == "float":
        try:
            x, y = float(a), float(b)
        except ValueError:
            return a == b
        if math.isfinite(x) and math.isfinite(y):
            return f"{x:.{DEVICE_DECIMALS}f}" == f"{y:.{DEVICE_DECIMALS}f}"
        return a == b
    if spec.ptype in ("int", "bitmask"):
        if _INTEGER.fullmatch(a) and _INTEGER.fullmatch(b):
            return int(a) == int(b)
        return a == b
    return current == wanted


def _limits(spec: ParamSpec) -> str:
    return f"{_fmt(spec.min)}–{_fmt(spec.max)}"


def _validate_int(spec: ParamSpec, text: str) -> str:
    if not re.fullmatch(r"[+-]?\d{1,40}", text):
        raise _bad(spec, f"{_shown(spec, text)} non è un numero intero (limiti {_limits(spec)})")
    number = int(text)
    if (spec.min is not None and number < spec.min) or (spec.max is not None and number > spec.max):
        raise _bad(spec, f"{_shown(spec, str(number), False)} è fuori dai limiti ({_limits(spec)})")
    return str(number)


def _validate_float(spec: ParamSpec, text: str) -> str:
    try:
        number = float(text)
    except ValueError:
        number = math.nan
    if not math.isfinite(number):
        raise _bad(spec, f"{_shown(spec, text)} non è un numero decimale (limiti {_limits(spec)})")
    if (spec.min is not None and number < spec.min) or (spec.max is not None and number > spec.max):
        raise _bad(spec, f"{_shown(spec, text, False)} è fuori dai limiti ({_limits(spec)})")
    return text


def _validate_enum(spec: ParamSpec, text: str) -> str:
    if spec.choices is None or text in spec.choices:
        return text
    allowed = ", ".join(f"{k} = {v}" for k, v in spec.choices.items())
    raise _bad(spec, f"{_shown(spec, text)} non è tra i valori ammessi ({allowed})")


def _validate_bitmask(spec: ParamSpec, text: str) -> str:
    if not re.fullmatch(r"\d{1,40}", text):
        raise _bad(spec, f"{_shown(spec, text)} non è un numero intero")
    number = int(text)
    allowed = spec.mask if spec.mask is not None else _range_mask(spec.choices)
    if allowed is not None and number & ~allowed:
        names = ", ".join(f"bit {k} = {v}" for k, v in (spec.choices or {}).items())
        raise _bad(spec, f"{_shown(spec, str(number), False)} usa bit non ammessi (massimo {allowed}; {names})")
    return str(number)


def _validate_string(spec: ParamSpec, value: str) -> str:
    if spec.max_len is not None and len(value) > spec.max_len:
        raise _bad(spec, f"il testo è lungo {len(value)} caratteri, al massimo {spec.max_len}")
    if value and spec.regex and not re.fullmatch(spec.regex, value):
        raise _bad(spec, "il testo non rispetta il formato richiesto")
    return value
