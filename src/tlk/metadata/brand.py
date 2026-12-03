"""Embedded XML resources of ``Brand.dll`` (read with dnfile, pure Python)."""

import struct
from pathlib import Path

import dnfile

from tlk.errors import MissingInput


def brand_resources(dll: Path) -> dict[str, bytes]:
    """Return the ``Brand.*.xml`` resources of the assembly as name -> bytes."""
    name = Path(dll).name
    try:
        pe = dnfile.dnPE(str(dll))
    except Exception as exc:  # dnfile/pefile raise generic errors on bad input
        raise MissingInput(f"{name} non è un assembly .NET leggibile: {exc}") from exc
    if pe.net is None or pe.net.mdtables.ManifestResource is None:
        raise MissingInput(f"{name} non contiene risorse .NET")
    base = pe.net.struct.ResourcesRva
    section_size = pe.net.struct.ResourcesSize
    out: dict[str, bytes] = {}
    try:
        for row in pe.net.mdtables.ManifestResource.rows:
            res_name = str(row.Name)
            if not (res_name.startswith("Brand.") and res_name.endswith(".xml")):
                continue
            if row.Implementation is not None:
                continue  # lives in another file, not embedded
            # Each resource is a 4-byte little-endian length followed by the bytes.
            prefix = pe.get_data(base + row.Offset, 4)
            if len(prefix) < 4:
                raise MissingInput(f"Risorsa {res_name} di {name} troncata")
            (length,) = struct.unpack("<I", prefix)
            if row.Offset + 4 + length > section_size:
                raise MissingInput(f"Risorsa {res_name} di {name} fuori dalla sezione delle risorse")
            data = pe.get_data(base + row.Offset + 4, length)
            if len(data) != length:
                raise MissingInput(f"Risorsa {res_name} di {name} troncata")
            out[res_name] = data
    except MissingInput:
        raise
    except Exception as exc:  # malformed metadata: dnfile/pefile errors vary
        raise MissingInput(f"Risorse di {name} non leggibili: {exc}") from exc
    return out
