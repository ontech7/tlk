"""FMBX binary frames and the binary status payload (docs/protocollo.md, «Stato binario»).

Frame layout, all big-endian::

    "FMBX" | RequestId u32 | CommandId/ResponseId u16 | PayloadLength u16 | payload | CRC u16

The CRC is CRC-16/ARC over everything after "FMBX".
"""

import struct
from dataclasses import dataclass

from tlk.errors import ProtocolError

MAGIC = b"FMBX"
_HEADER = struct.Struct(">4sIHH")  # magic, RequestId, CommandId/ResponseId, PayloadLength
HEADER_SIZE = _HEADER.size
CRC_SIZE = 2

# Command ids (requests).
GET_STATUS = 0x0002
# Response ids.
ACK = 0x0001  # payload: number of frames that follow (1, 2 or 4 bytes)
STATUS_DATA = 0x0003
ERROR_RESPONSE = 0x0014


@dataclass(frozen=True)
class Frame:
    request_id: int
    response_id: int
    payload: bytes


def crc16_arc(data: bytes) -> int:
    """CRC-16/ARC: reflected polynomial 0xA001, init 0, no final XOR."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def build_frame(request_id: int, command_id: int, payload: bytes = b"") -> bytes:
    body = _HEADER.pack(MAGIC, request_id, command_id, len(payload)) + bytes(payload)
    return body + struct.pack(">H", crc16_arc(body[len(MAGIC) :]))


def parse_header(data: bytes | bytearray) -> tuple[int, int, int] | None:
    """(RequestId, Command/ResponseId, PayloadLength) of the frame at ``data[0]``."""
    if len(data) < HEADER_SIZE:
        return None
    _magic, request_id, frame_id, payload_length = _HEADER.unpack_from(data)
    return request_id, frame_id, payload_length


def frame_length(data: bytes | bytearray) -> int | None:
    """Total length of the frame starting at ``data[0]``, once its header is in."""
    if len(data) < HEADER_SIZE:
        return None
    payload_length = _HEADER.unpack_from(data)[3]
    return HEADER_SIZE + payload_length + CRC_SIZE


def ack_count(frame: Frame) -> int:
    """Number of frames announced by an Ack."""
    if len(frame.payload) not in (1, 2, 4):
        raise ProtocolError(
            f"Risposta FMBX non valida: Ack con {len(frame.payload)} byte di conteggio"
        )
    return int.from_bytes(frame.payload, "big")


class FrameReader:
    """Cuts FMBX frames out of a byte stream; bytes outside frames are skipped."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[Frame]:
        """Add bytes, return the frames now complete.

        A frame with a wrong CRC is consumed and raises ``ProtocolError``.
        """
        self._buffer += data
        frames: list[Frame] = []
        while True:
            start = self._buffer.find(MAGIC)
            if start == -1:
                # Keep a possible partial magic at the end.
                del self._buffer[: max(0, len(self._buffer) - (len(MAGIC) - 1))]
                return frames
            del self._buffer[:start]
            size = frame_length(self._buffer)
            if size is None or len(self._buffer) < size:
                return frames
            raw = bytes(self._buffer[:size])
            del self._buffer[:size]
            frames.append(_decode_frame(raw))


def _decode_frame(raw: bytes) -> Frame:
    _magic, request_id, response_id, payload_length = _HEADER.unpack_from(raw)
    payload = raw[HEADER_SIZE : HEADER_SIZE + payload_length]
    (crc,) = struct.unpack_from(">H", raw, HEADER_SIZE + payload_length)
    if crc != crc16_arc(raw[len(MAGIC) : HEADER_SIZE + payload_length]):
        raise ProtocolError("Risposta FMBX con CRC errato")
    return Frame(request_id=request_id, response_id=response_id, payload=payload)


# --- status payload -------------------------------------------------------------------

StatusValue = int | float | str | bytes

_FIXED = {
    0: struct.Struct(">B"),
    1: struct.Struct(">b"),
    2: struct.Struct(">h"),
    3: struct.Struct(">H"),
    4: struct.Struct(">i"),
    5: struct.Struct(">I"),
    6: struct.Struct(">q"),
    7: struct.Struct(">Q"),
    8: struct.Struct(">f"),
    9: struct.Struct(">d"),
    17: struct.Struct(">I"),
}
_STRING_TYPES = frozenset({16, 25, 32})  # length in 1 byte
_SIX_BYTES_TYPE = 18  # 6 raw bytes
_RAW_TYPE = 19  # raw bytes, length in 1 byte
_HEX_SIZES = {20: 1, 21: 2, 22: 4, 23: 8}
_LONG_HEX_TYPE = 24  # hex, length in 2 bytes


def decode_status(payload: bytes) -> dict[int, StatusValue]:
    """Decode a status payload into {status id: value}.

    The first byte is skipped; then each element is id (u16), type (1 byte),
    [length], value. Hex types become uppercase hex strings, raw types stay bytes.
    """
    id_format = struct.Struct(">H")
    values: dict[int, StatusValue] = {}
    reader = _Cursor(payload, 1)
    while not reader.at_end():
        (status_id,) = id_format.unpack(reader.take(id_format.size))
        type_code = reader.take(1)[0]
        if type_code in _FIXED:
            fmt = _FIXED[type_code]
            (value,) = fmt.unpack(reader.take(fmt.size))
        elif type_code in _STRING_TYPES:
            text = reader.take(reader.take(1)[0]).decode("ascii", errors="replace")
            value = text.rstrip("\x00")
        elif type_code == _SIX_BYTES_TYPE:
            value = reader.take(6)
        elif type_code == _RAW_TYPE:
            value = reader.take(reader.take(1)[0])
        elif type_code in _HEX_SIZES:
            value = reader.take(_HEX_SIZES[type_code]).hex().upper()
        elif type_code == _LONG_HEX_TYPE:
            (length,) = struct.unpack(">H", reader.take(2))
            value = reader.take(length).hex().upper()
        else:
            raise ProtocolError(f"Stato FMBX: tipo {type_code} sconosciuto per l'ID {status_id}")
        values[status_id] = value
    return values


class _Cursor:
    def __init__(self, data: bytes, offset: int) -> None:
        self._data = data
        self._offset = offset

    def at_end(self) -> bool:
        return self._offset >= len(self._data)

    def take(self, n: int) -> bytes:
        end = self._offset + n
        if end > len(self._data):
            raise ProtocolError("Stato FMBX troncato")
        chunk = self._data[self._offset : end]
        self._offset = end
        return chunk
