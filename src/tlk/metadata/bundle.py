"""Extraction of files from a .NET single-file bundle (format v1/v2/v6).

Static parsing only: nothing is executed. Used to get ``Brand.dll`` out of the
user's copy of the Configurator.
"""

import mmap
import os
import struct
import zlib
from pathlib import Path

from tlk.errors import MissingInput

# Marker that precedes the bundle header offset at the end of the host executable.
SIGNATURE = bytes(
    [
        0x8B, 0x12, 0x02, 0xB9, 0x6A, 0x61, 0x20, 0x38, 0x72, 0x7B, 0x93, 0x02, 0x14, 0xD7, 0xA0, 0x32,
        0x13, 0xF5, 0xB9, 0xE6, 0xEF, 0xAE, 0x33, 0x18, 0xEE, 0x3B, 0x2D, 0xCE, 0x24, 0xB3, 0x6A, 0xAE,
    ]
)  # fmt: skip


# Total bytes a bundle may expand to (a Configurator is a few hundred MiB at most).
MAX_TOTAL_BYTES = 1 << 30


def _read_str(data: bytes, pos: int) -> tuple[str, int]:
    """Read a 7-bit-length-prefixed UTF-8 string."""
    length = 0
    shift = 0
    while True:
        byte = data[pos]
        pos += 1
        length |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
    return data[pos : pos + length].decode("utf-8"), pos + length


def extract_bundle(exe: Path, out_dir: Path) -> list[Path]:
    """Write every file of the bundle into ``out_dir``; return the written paths."""
    name = Path(exe).name
    try:
        with open(exe, "rb") as f:
            if os.fstat(f.fileno()).st_size == 0:
                raise MissingInput(f"{name} è vuoto")
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                # First hit: the apphost keeps the marker right after the header offset.
                sig = data.find(SIGNATURE)
                if sig < 8:
                    raise MissingInput(f"{name} non è un eseguibile .NET a file singolo")
                header = struct.unpack_from("<q", data, sig - 8)[0]
                return _extract(data, header, Path(out_dir))
    except (struct.error, IndexError, UnicodeDecodeError, zlib.error) as exc:
        raise MissingInput(f"Bundle .NET di {name} non leggibile: {exc}") from exc
    except OSError as exc:
        raise MissingInput(f"Impossibile estrarre il bundle di {name}: {exc}") from exc


def _entry_blob(data: mmap.mmap, offset: int, size: int, compressed: int, budget: int) -> bytes:
    stored = compressed or size
    if min(offset, size, stored) < 0 or offset + stored > len(data):
        raise MissingInput("Voce del bundle fuori dal file: bundle danneggiato")
    if size > budget:
        raise MissingInput(
            f"Il bundle supera il limite di {MAX_TOTAL_BYTES // 2**20} MiB: file non valido o troppo grande"
        )
    blob = data[offset : offset + stored]
    if not compressed:
        return blob
    inflater = zlib.decompressobj(-15)
    blob = inflater.decompress(blob, size + 1)  # never expands past the declared size
    if len(blob) > size or inflater.unconsumed_tail:
        raise MissingInput("Voce compressa più grande della dimensione dichiarata: bundle danneggiato")
    return blob


def _extract(data: mmap.mmap, header: int, out_dir: Path) -> list[Path]:
    major, _minor, count = struct.unpack_from("<IIi", data, header)
    pos = header + 12
    _bundle_id, pos = _read_str(data, pos)
    if major >= 2:
        pos += 8 * 4 + 8  # deps.json / runtimeconfig offsets and sizes, flags
    out_dir.mkdir(parents=True, exist_ok=True)
    root = out_dir.resolve()
    written: list[Path] = []
    total = 0
    for _ in range(count):
        offset, size = struct.unpack_from("<qq", data, pos)
        pos += 16
        compressed = 0
        if major >= 6:
            compressed = struct.unpack_from("<q", data, pos)[0]
            pos += 8
        pos += 1  # file type
        name, pos = _read_str(data, pos)
        blob = _entry_blob(data, offset, size, compressed, MAX_TOTAL_BYTES - total)
        total += len(blob)
        dest = (root / name.replace("\\", "/")).resolve()
        if root not in dest.parents:
            raise MissingInput(f"Percorso non sicuro nel bundle: {name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
        written.append(dest)
    return written
