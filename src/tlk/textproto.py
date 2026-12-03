"""Parsers for the text responses of the device, and ``:cfg_setparam`` chunking.

Responses may have log lines mixed in (the device logs on the same port), so
every parser looks only for the lines it understands and ignores the rest.
Bytes are decoded as latin-1: it never fails and keeps every byte as it is.
"""

import re
from dataclasses import dataclass

from tlk import commands
from tlk.errors import ProtocolError

# Device info keys shown to the user (key -> Italian label).
DEVICE_INFO_KEYS: dict[int, str] = {
    0: "Firmware",
    1: "Versione configurazione",
    2: "Hardware",
    3: "IMEI",
    5: "Stato SIM 1",
    6: "Stato SIM 2",
    11: "SpecId",
    13: "Revisione firmware",
}

_LINE_SPLIT = re.compile(r"\r\n|\r|\n")
_INFO_LINE = re.compile(r"cfg_info:(\d+):(.*)")
_SECSTAT = re.compile(r"<SECSTAT>(\d+),(\d+),(\d+),(\d+),(\d+)")
_PARAM_LINE = re.compile(r"(\d+):(.*)")
_GETCFG_START = "<GET_PARAMS_START>"
_GETCFG_END = re.compile(r"<GET_PARAMS_END>:(\d+)")
# Replies to :cfg_setparam and :cfg_save, as seen on the GH5200 (FW 55.02.03).
_SETPARAM_RESULT = re.compile(r"<SETPARAM_RESULT>:(\d+)")
_SAVE_RESULT = re.compile(r"<SAVE_CFG_RESULT>:(\d+)")


def _lines(raw: bytes) -> list[str]:
    return _LINE_SPLIT.split(raw.decode("latin-1"))


def parse_info(raw: bytes) -> dict[int, str]:
    """Parse the reply to ``:cfg_info:?`` into {key: value}."""
    info: dict[int, str] = {}
    for line in _lines(raw):
        # The value may hold colons (e.g. "GH52:1"): only the first two split.
        m = _INFO_LINE.fullmatch(line)
        if m:
            info[int(m.group(1))] = m.group(2)
    if not info:
        raise ProtocolError("Risposta di info non riconosciuta")
    return info


@dataclass(frozen=True)
class SecStatus:
    ok: bool
    protected: bool
    authorized: bool
    locked: bool
    retries: int


def parse_secstatus(raw: bytes) -> SecStatus:
    """Parse ``<SECSTAT>a,b,c,d,e`` (outcome, protected, authorized, locked, retries)."""
    for line in _lines(raw):
        m = _SECSTAT.search(line)
        if m:
            ok, protected, authorized, locked, retries = (int(g) for g in m.groups())
            return SecStatus(
                ok=ok == 1,
                protected=protected == 1,
                authorized=authorized == 1,
                locked=locked == 1,
                retries=retries,
            )
    raise ProtocolError("Risposta di sec_status non riconosciuta")


def parse_getcfg(raw: bytes) -> dict[int, str]:
    """Parse the reply to ``:cfg_getcfg`` into {id: value}.

    The block sits between ``<GET_PARAMS_START>`` and ``<GET_PARAMS_END>:<n>``.
    Lines that are not ``id:value`` are log text and are skipped. ``n`` must
    equal the number of parameter lines read.
    """
    lines = _lines(raw)
    try:
        start = lines.index(_GETCFG_START)
    except ValueError:
        raise ProtocolError("Lettura configurazione: inizio dei parametri non trovato") from None
    params: dict[int, str] = {}
    lines_read = 0
    for line in lines[start + 1 :]:
        end = _GETCFG_END.fullmatch(line)
        if end:
            expected = int(end.group(1))
            if expected != lines_read:
                raise ProtocolError(
                    f"Lettura configurazione: il dispositivo dichiara {expected} parametri "
                    f"ma ne sono arrivati {lines_read}"
                )
            return params
        m = _PARAM_LINE.fullmatch(line)
        if m:
            params[int(m.group(1))] = m.group(2)
            lines_read += 1
    raise ProtocolError("Lettura configurazione: fine dei parametri non trovata")


def _tagged_number(raw: bytes, pattern: re.Pattern[str], what: str) -> int:
    # Other lines are log text; a line with another tag is not our reply.
    for line in _lines(raw):
        m = pattern.fullmatch(line)
        if m:
            return int(m.group(1))
    raise ProtocolError(f"Risposta non riconosciuta ({what})")


def parse_setparam_result(raw: bytes) -> int:
    """Number of parameters the device accepted (``<SETPARAM_RESULT>:n``)."""
    return _tagged_number(raw, _SETPARAM_RESULT, "scrittura parametri")


def parse_save_result(raw: bytes) -> bool:
    """True if the device confirmed the save (``<SAVE_CFG_RESULT>:1``)."""
    return _tagged_number(raw, _SAVE_RESULT, "salvataggio") == 1


def chunk_setparam(values: dict[int, str]) -> list[bytes]:
    """Split ``values`` into ``:cfg_setparam`` commands, each under 1024 bytes.

    Every chunk is built with ``commands.setparam``, so each one goes through
    the same validation (no id 10, no ``; :`` CR LF, ASCII only). Order is kept.
    """
    chunks: list[bytes] = []
    current: list[tuple[int, str]] = []
    size = 0
    for item in values.items():
        param_id, value = item
        # Validates the single pair (and its length) before it is packed.
        alone = commands.setparam([item])
        # Adding a pair to a chunk costs its "id:value" text plus one ";".
        extra = len(f"{param_id}:{value}") + 1
        if current and size + extra >= commands.MAX_SETPARAM_LENGTH:
            chunks.append(commands.setparam(current))
            current = []
        if current:
            size += extra
        else:
            size = len(alone)
        current.append(item)
    if current:
        chunks.append(commands.setparam(current))
    return chunks
