"""Command builders and the closed allowlist of bytes that may reach the port.

Every byte string written to the serial port must pass ``assert_allowed``
first. Anything outside the list raises ``ForbiddenCommand``.
"""

import re
import struct

from tlk.errors import ForbiddenCommand, InvalidValue

LOG_OFF = b".log:0\r"
LOG_ON = b".log:1\r"
CFG_INFO = b":cfg_info:?\r"
SEC_STATUS = b":sec_status\r"
CFG_CONNECT = b":cfg_connect\r"
CFG_GETCFG = b":cfg_getcfg\r"
CFG_SAVE = b":cfg_save\r"
CFG_DISCONNECT = b":cfg_disconnect\r"

_EXACT = frozenset(
    {LOG_OFF, LOG_ON, CFG_INFO, SEC_STATUS, CFG_CONNECT, CFG_GETCFG, CFG_SAVE, CFG_DISCONNECT}
)

_SETPARAM_PREFIX = b":cfg_setparam:"
# A value is printable ASCII (0x20-0x7e) minus ";" (0x3b) and ":" (0x3a).
# Matched with fullmatch: "$" would also accept a trailing "\n" after the "\r".
_SETPARAM_RE = re.compile(
    rb":cfg_setparam:(\d+:[\x20-\x39\x3c-\x7e]*)(;\d+:[\x20-\x39\x3c-\x7e]*)*\r"
)
# Parameter 10 is the keyword: it must never be written.
_KEYWORD_ID = 10
# A whole :cfg_setparam command stays below this many characters.
MAX_SETPARAM_LENGTH = 1024

_FMBX_MAGIC = b"FMBX"
_FMBX_HEADER = struct.Struct(">IHH")  # RequestId, CommandId, PayloadLength
_FMBX_HEADER_END = len(_FMBX_MAGIC) + _FMBX_HEADER.size
_FMBX_CRC_SIZE = 2
# The status request is the only FMBX command allowed.
_FMBX_GET_STATUS = 0x0002


def setparam(pairs: list[tuple[int, str]]) -> bytes:
    """Build a ``:cfg_setparam:`` command from (id, value) pairs."""
    if not pairs:
        raise InvalidValue("Nessun parametro da scrivere")
    parts = []
    for param_id, value in pairs:
        if isinstance(param_id, bool) or not isinstance(param_id, int) or param_id < 0:
            raise InvalidValue(f"ID parametro non valido: {param_id!r}")
        if param_id == _KEYWORD_ID:
            raise ForbiddenCommand("Il parametro 10 (keyword) non si scrive mai")
        if not isinstance(value, str):
            raise InvalidValue(f"Valore non valido per il parametro {param_id}")
        if any(ch in value for ch in ";:\r\n"):
            raise InvalidValue(
                f"Il valore del parametro {param_id} contiene un carattere non ammesso "
                "(; : e a capo non sono gestiti dal protocollo)"
            )
        if not all(" " <= ch <= "~" for ch in value):
            raise InvalidValue(
                f"Il valore del parametro {param_id} contiene caratteri non ammessi "
                "(solo ASCII stampabile)"
            )
        parts.append(f"{param_id}:{value}")
    data = _SETPARAM_PREFIX + ";".join(parts).encode("ascii") + b"\r"
    if len(data) >= MAX_SETPARAM_LENGTH:
        raise InvalidValue(
            f"Comando troppo lungo ({len(data)} caratteri, il limite è {MAX_SETPARAM_LENGTH - 1}): "
            "dividi le coppie in blocchi"
        )
    return data


def _forbidden() -> ForbiddenCommand:
    # The offending bytes are deliberately not echoed (they may hold secrets).
    return ForbiddenCommand()


def _check_setparam(data: bytes) -> None:
    if len(data) >= MAX_SETPARAM_LENGTH or not _SETPARAM_RE.fullmatch(data):
        raise _forbidden()
    for pair in data[len(_SETPARAM_PREFIX):-1].split(b";"):
        if int(pair.split(b":", 1)[0]) == _KEYWORD_ID:
            raise _forbidden()


def _check_fmbx(data: bytes) -> None:
    if len(data) < _FMBX_HEADER_END + _FMBX_CRC_SIZE:
        raise _forbidden()
    _request_id, command_id, payload_length = _FMBX_HEADER.unpack_from(data, len(_FMBX_MAGIC))
    if len(data) != _FMBX_HEADER_END + payload_length + _FMBX_CRC_SIZE:
        raise _forbidden()
    if command_id == _FMBX_GET_STATUS:
        return
    raise _forbidden()


def assert_allowed(data: bytes) -> None:
    """Raise ForbiddenCommand unless ``data`` is on the closed allowlist."""
    # Exactly bytes: a mutable or foreign type could change after the check.
    if type(data) is not bytes:
        raise _forbidden()
    if data in _EXACT:
        return
    if data.startswith(_SETPARAM_PREFIX):
        _check_setparam(data)
        return
    if data.startswith(_FMBX_MAGIC):
        _check_fmbx(data)
        return
    raise _forbidden()
