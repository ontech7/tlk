"""Metadata tests: only synthetic data, no Teltonika XML or binaries."""

import json
import os
import struct
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from tlk.errors import InvalidValue, MetadataMissing, MissingInput
from tlk.metadata import brand as brand_mod
from tlk.metadata import bundle as bundle_mod
from tlk.metadata import store
from tlk.metadata.bundle import SIGNATURE, extract_bundle
from tlk.metadata.params import (
    ParamSpec,
    build_model_tables,
    build_table,
    build_tables,
    cfg_versions,
    validate,
)

FIXTURE = Path(__file__).parent / "fixtures" / "brand_sintetico.xml"

RESOURCE_NAMES = {
    "Base": "Brand.Configurations.FMB.Base.xml",
    "BaseExtension": "Brand.Configurations.FMB.BaseExtension.xml",
    "Collections": "Brand.Configurations.FMB.Collections.xml",
    "Hardware": "Brand.Configurations.FMB.Hardware.xml",
    "Localization": "Brand.Localization.en_US.en-US.xml",
}


def synthetic_xml() -> dict[str, bytes]:
    root = ET.parse(FIXTURE).getroot()
    return {RESOURCE_NAMES[c.tag]: ET.tostring(c) for c in root}


# ---------------------------------------------------------------- build_table


def test_build_table_types_and_limits():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    port = t[2005]
    assert (port.ptype, port.min, port.max, port.default) == ("int", 0, 65535, None)
    nick = t[2001]
    assert (nick.ptype, nick.max_len) == ("string", 12)
    assert t[2004].regex == "^[a-z]+$"
    mode = t[5000]
    assert mode.ptype == "enum"
    assert mode.choices == {"0": "Off", "1": "On", "2": "Auto"}
    ratio = t[5001]
    assert (ratio.ptype, ratio.min, ratio.max, ratio.units) == ("float", 0.5, 2.0, "x")
    # no explicit limits: natural range of the type
    assert (t[5002].min, t[5002].max) == (0, 255)
    assert 5003 not in t  # <Rule> is not a parameter


def test_build_table_last_definition_wins_and_hardware_filter():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert (t[9000].max, t[9000].default, t[9000].units) == (100, "40", "%")
    other = build_table(synthetic_xml(), "HW2:1", "1.1.0")
    assert other[9000].max == 7
    assert 9001 not in other
    third = build_table(synthetic_xml(), "HW3:2", "1.1.0")  # regex pattern HW3:[1-2]
    assert third[9000].max == 7
    nothing = build_table(synthetic_xml(), "HW9:1", "1.1.0")
    assert nothing[9000].max == 10  # only the generic definition


def test_build_table_skips_remove_blocks():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert 9002 not in t


def test_build_table_stops_at_cfg_version():
    xml = synthetic_xml()
    assert 9003 not in build_table(xml, "HW1:1", "1.1.0")
    assert build_table(xml, "HW1:1", "1.2.0")[9003].max == 3
    assert build_table(xml, "HW1:1", "1.0.0")[9000].max == 10


def test_build_table_unknown_cfg_version():
    with pytest.raises(MetadataMissing):
        build_table(synthetic_xml(), "HW1:1", "9.9.9")


def test_build_tables_one_table_per_version_in_one_pass():
    xml = synthetic_xml()
    assert cfg_versions(xml, "HW1:1") == ["1.1.0", "1.2.0"]
    assert cfg_versions(xml, "HW2:1") == ["1.1.0"]
    assert cfg_versions(xml, "HW9:1") == []
    tables = build_tables(xml, "HW1:1", ["1.1.0", "1.2.0"])
    assert 9003 not in tables["1.1.0"] and 9003 in tables["1.2.0"]
    assert tables["1.1.0"][2005] is not tables["1.2.0"][2005]  # independent snapshots
    assert tables["1.2.0"] == build_table(xml, "HW1:1", "1.2.0")


def test_sections_are_the_pages_of_the_xml():
    t = build_table(synthetic_xml(), "HW1:1", "1.2.0")
    assert t[2005].section == "Collegamento"  # inside a named page of Base
    # Added into a placeholder of that page, redefined later outside any page.
    assert t[9000].section == "Collegamento"
    assert t[9001].section is None  # added with no page around it
    assert t[9004].section == "Suoni e luci"  # a new page brought by an added item
    assert t[9005].section is None  # an I/O element with a name is not a page
    assert build_table(synthetic_xml(), "HW1:1", "1.1.0")[2005].section == "Collegamento"


def test_section_order_follows_the_xml():
    tables = build_model_tables(synthetic_xml(), "HW1:1", ["1.1.0", "1.2.0"])
    assert tables["1.1.0"].sections == ["Collegamento"]
    assert tables["1.2.0"].sections == ["Collegamento", "Suoni e luci"]


def test_descriptions_come_from_the_tooltips_with_the_limits_filled_in():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert t[9000].description == "How strong the synthetic level is. Minimum = 0, maximum = 100, from ?"
    assert t[2005].description is None  # no tooltip
    other = build_table(synthetic_xml(), "HW2:1", "1.1.0")
    assert "maximum = 7" in other[9000].description


def test_a_long_tooltip_is_cut():
    xml = synthetic_xml()
    key = RESOURCE_NAMES["Localization"]
    xml[key] = (
        b'<Localization><Parameter Id="2005"><Label>Door</Label><Tooltip>'
        + b"word " * 400
        + b"</Tooltip></Parameter></Localization>"
    )
    text = build_table(xml, "HW1:1", "1.1.0")[2005].description
    assert len(text) <= 600 and text.endswith("…")


def test_build_table_bitmask_collection():
    flags = build_table(synthetic_xml(), "HW1:1", "1.1.0")[9001]
    assert flags.ptype == "bitmask"
    assert flags.choices == {"0": "First", "1": "Second"}


def test_bitmask_allowed_bits_come_from_the_mask_and_the_items():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert t[9001].mask == 0xF  # Mask F, items 0 and 1
    # Mask 5 (bits 0 and 2) with a single item "1": 1 is valid, bits 0-2 all allowed
    five = t[5010]
    assert (five.ptype, five.mask) == ("bitmask", 0b111)
    for ok in ("0", "1", "4", "5", "7"):
        assert validate(five, ok) == ok
    with pytest.raises(InvalidValue):
        validate(five, "8")
    # Mask 3 with a single item "0": 2 and 3 are valid
    three = t[5011]
    for ok in ("1", "2", "3"):
        assert validate(three, ok) == ok
    with pytest.raises(InvalidValue):
        validate(three, "4")
    # Mask 0 tells nothing: the whole range up to the highest item
    zero = t[5012]
    assert zero.mask == 0b1111
    assert validate(zero, "15") == "15"
    with pytest.raises(InvalidValue):
        validate(zero, "16")
    # unparsable Mask: same fallback
    assert t[5013].mask == 0b111


def test_build_table_numbers_never_abort_the_import():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert (t[5021].min, t[5021].max) == (-(2**31), 2**31 - 1)  # Infinity / nan ignored
    assert t[5020].max == 9007199254740993  # exact above 2**53


def test_a_bound_given_as_another_id_takes_that_ids_own_bound():
    # MinId/MaxId: the bound is the other id's value on the device, so its own
    # static bound is the widest one still true; never the whole range of the type.
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert (t[5030].min, t[5030].max, t[5030].units) == (10, 200, "u")
    assert (t[5031].min, t[5031].max) == (10, 200)
    assert (t[5033].min, t[5033].max) == (0.5, 4.5)
    # The other id is not in the table: the type's range, as without a bound.
    assert (t[5032].min, t[5032].max) == (-(2**31), 9)
    with pytest.raises(InvalidValue):
        validate(t[5031], "5")


def test_build_table_labels_prefer_localization():
    t = build_table(synthetic_xml(), "HW1:1", "1.1.0")
    assert t[9000].label_en == "Synthetic level"  # from localization
    assert t[2005].label_en == "Door"  # fallback: label of the element


def test_build_table_without_localization():
    xml = synthetic_xml()
    del xml[RESOURCE_NAMES["Localization"]]
    assert build_table(xml, "HW1:1", "1.1.0")[9000].label_en == "Level"


@pytest.mark.parametrize("name", ["Base", "BaseExtension", "Collections", "Localization"])
def test_malformed_xml_is_a_tlk_error(name):
    xml = synthetic_xml()
    xml[RESOURCE_NAMES[name]] = b"<broken"
    with pytest.raises(MissingInput):
        build_table(xml, "HW1:1", "1.1.0")


def test_malformed_hardware_xml(data_dir, fake_configurator, monkeypatch):
    xml = synthetic_xml()
    xml[RESOURCE_NAMES["Hardware"]] = b"not xml"
    monkeypatch.setattr(store, "brand_resources", lambda dll: xml)
    with pytest.raises(MissingInput):
        store.import_configurator(fake_configurator[0])


# ------------------------------------------------------------------- validate


def spec(**kw) -> ParamSpec:
    return ParamSpec(**{"id": 1, "label_en": "x", "ptype": "int", **kw})


def test_validate_int_in_range_is_normalized():
    port = spec(id=2005, min=0, max=65535)
    assert validate(port, " 5070 ") == "5070"
    assert validate(port, "0") == "0"
    assert validate(port, "65535") == "65535"


def test_validate_int_out_of_range_names_the_limits():
    port = spec(id=2005, min=0, max=65535)
    with pytest.raises(InvalidValue) as e:
        validate(port, "70000")
    assert "0–65535" in str(e.value)
    with pytest.raises(InvalidValue):
        validate(port, "-1")


@pytest.mark.parametrize("bad", ["abc", "", "1.5", "0x10", "1e3"])
def test_validate_int_rejects_non_integers(bad):
    with pytest.raises(InvalidValue):
        validate(spec(min=0, max=100), bad)


def test_validate_float():
    r = spec(ptype="float", min=0.5, max=2.0)
    assert validate(r, "1.5") == "1.5"
    with pytest.raises(InvalidValue):
        validate(r, "2.5")
    with pytest.raises(InvalidValue):
        validate(r, "nan")


def test_validate_string_length_and_regex():
    s = spec(ptype="string", max_len=5, regex="^[a-z]+$")
    assert validate(s, "abc") == "abc"
    assert validate(s, "") == ""  # empty clears the parameter
    with pytest.raises(InvalidValue) as e:
        validate(s, "abcdef")
    assert "5" in str(e.value)
    with pytest.raises(InvalidValue):
        validate(s, "ab1")


def test_validate_enum():
    e = spec(ptype="enum", choices={"0": "Off", "1": "On"})
    assert validate(e, "1") == "1"
    with pytest.raises(InvalidValue) as err:
        validate(e, "2")
    assert "Off" in str(err.value)


def test_validate_bitmask():
    b = spec(ptype="bitmask", choices={"0": "A", "1": "B"})
    for ok in ("0", "1", "2", "3"):
        assert validate(b, ok) == ok
    with pytest.raises(InvalidValue):
        validate(b, "4")


@pytest.mark.parametrize("bad", ["a;b", "a:b", "a\nb", "a\rb"])
def test_validate_rejects_protocol_characters_everywhere(bad):
    with pytest.raises(InvalidValue):
        validate(None, bad)
    with pytest.raises(InvalidValue):
        validate(spec(ptype="string"), bad)


def test_validate_without_spec_accepts_free_text():
    assert validate(None, "web.operatore.it") == "web.operatore.it"
    assert validate(None, "") == ""


# --------------------------------------------------------------- extract_bundle


def make_bundle(
    files: dict[str, bytes],
    major: int = 2,
    compress: bool = False,
    declared: dict[str, int] | None = None,
) -> bytes:
    """Build a minimal single-file bundle (header + file table) around the files.

    ``compress`` needs ``major >= 6``; ``declared`` overrides the stored size.
    """
    body = b"MZ" + b"\0" * 14
    entries = []
    for path, blob in files.items():
        size = (declared or {}).get(path, len(blob))
        stored = zlib.compress(blob)[2:-4] if compress else blob  # raw deflate
        entries.append((len(body), size, len(stored) if compress else 0, path))
        body += stored
    header_offset = len(body)
    bundle_id = b"synthetic"
    header = struct.pack("<IIi", major, 0, len(files)) + bytes([len(bundle_id)]) + bundle_id
    if major >= 2:
        header += b"\0" * (8 * 4 + 8)
    for off, size, csize, path in entries:
        p = path.encode()
        header += struct.pack("<qq", off, size)
        if major >= 6:
            header += struct.pack("<q", csize)
        header += b"\0" + bytes([len(p)]) + p
    return body + header + struct.pack("<q", header_offset) + SIGNATURE


def test_extract_bundle_writes_files(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"Brand.dll": b"dll-bytes", "cs\\res.dll": b"sub"}))
    out = tmp_path / "out"
    written = extract_bundle(exe, out)
    assert sorted(p.name for p in written) == ["Brand.dll", "res.dll"]
    assert (out / "Brand.dll").read_bytes() == b"dll-bytes"
    assert (out / "cs" / "res.dll").read_bytes() == b"sub"


def test_extract_bundle_rejects_path_traversal(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"../evil.dll": b"x"}))
    with pytest.raises(MissingInput):
        extract_bundle(exe, tmp_path / "out")
    assert not (tmp_path / "evil.dll").exists()


def test_extract_bundle_compressed_entries(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"Brand.dll": b"abc" * 100}, major=6, compress=True))
    extract_bundle(exe, tmp_path / "out")
    assert (tmp_path / "out" / "Brand.dll").read_bytes() == b"abc" * 100


def test_extract_bundle_file_then_directory_of_the_same_name(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"a": b"1", "a/b": b"2"}))
    with pytest.raises(MissingInput):
        extract_bundle(exe, tmp_path / "out")


def test_extract_bundle_total_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle_mod, "MAX_TOTAL_BYTES", 10)
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"a": b"x" * 6, "b": b"y" * 6}))
    with pytest.raises(MissingInput) as e:
        extract_bundle(exe, tmp_path / "out")
    assert "limite" in str(e.value)


def test_extract_bundle_declared_size_cap_on_compressed_entry(tmp_path):
    exe = tmp_path / "app.exe"
    # the entry says 10 bytes but inflates to 5000: must not be expanded
    exe.write_bytes(
        make_bundle({"bomb": b"\0" * 5000}, major=6, compress=True, declared={"bomb": 10})
    )
    with pytest.raises(MissingInput) as e:
        extract_bundle(exe, tmp_path / "out")
    assert "dichiarata" in str(e.value)
    assert not (tmp_path / "out" / "bomb").exists()


def test_extract_bundle_entry_outside_the_file(tmp_path):
    exe = tmp_path / "app.exe"
    exe.write_bytes(make_bundle({"a": b"123"}, declared={"a": 10**9}))
    with pytest.raises(MissingInput):
        extract_bundle(exe, tmp_path / "out")


def test_extract_bundle_empty_file(tmp_path):
    exe = tmp_path / "empty.exe"
    exe.write_bytes(b"")
    with pytest.raises(MissingInput):
        extract_bundle(exe, tmp_path / "out")


def test_extract_bundle_without_signature(tmp_path):
    exe = tmp_path / "plain.exe"
    exe.write_bytes(b"MZ" + b"\0" * 100)
    with pytest.raises(MissingInput):
        extract_bundle(exe, tmp_path / "out")


# -------------------------------------------------------------- brand_resources


class FakePE:
    """Stands in for dnfile.dnPE: a resources section with 4-byte length prefixes."""

    def __init__(self, resources: dict[str, bytes]):
        self.section = b""
        rows = []
        for name, blob in resources.items():
            rows.append(SimpleNamespace(Name=name, Offset=len(self.section), Implementation=None))
            self.section += struct.pack("<I", len(blob)) + blob
        self.net = SimpleNamespace(
            mdtables=SimpleNamespace(ManifestResource=SimpleNamespace(rows=rows)),
            struct=SimpleNamespace(ResourcesRva=0x2000, ResourcesSize=len(self.section)),
        )

    def get_data(self, rva: int, length: int) -> bytes:
        start = rva - 0x2000
        return self.section[start : start + length]


def test_brand_resources_returns_only_brand_xml(monkeypatch, tmp_path):
    pe = FakePE(
        {
            "Brand.g.resources": b"binary",
            "Brand.Configurations.FMB.Base.xml": b"<a/>",
            "Brand.Localization.en_US.en-US.xml": b"<b>text</b>",
            "Brand.logo.png": b"png",
        }
    )
    monkeypatch.setattr(brand_mod.dnfile, "dnPE", lambda path: pe)
    got = brand_mod.brand_resources(tmp_path / "Brand.dll")
    assert got == {
        "Brand.Configurations.FMB.Base.xml": b"<a/>",
        "Brand.Localization.en_US.en-US.xml": b"<b>text</b>",
    }


def test_brand_resources_truncated_prefix(monkeypatch, tmp_path):
    pe = FakePE({"Brand.Configurations.FMB.Base.xml": b"<a/>"})
    pe.get_data = lambda rva, length: b"ab"  # shorter than the 4-byte prefix
    monkeypatch.setattr(brand_mod.dnfile, "dnPE", lambda path: pe)
    with pytest.raises(MissingInput):
        brand_mod.brand_resources(tmp_path / "Brand.dll")


def test_brand_resources_length_beyond_the_section(monkeypatch, tmp_path):
    pe = FakePE({"Brand.Configurations.FMB.Base.xml": b"<a/>"})
    pe.section = struct.pack("<I", 10**6) + b"<a/>"
    pe.net.struct.ResourcesSize = len(pe.section)
    monkeypatch.setattr(brand_mod.dnfile, "dnPE", lambda path: pe)
    with pytest.raises(MissingInput):
        brand_mod.brand_resources(tmp_path / "Brand.dll")


def test_brand_resources_without_dotnet_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr(brand_mod.dnfile, "dnPE", lambda path: SimpleNamespace(net=None))
    with pytest.raises(MissingInput):
        brand_mod.brand_resources(tmp_path / "Brand.dll")


# ------------------------------------------------------------------------ store


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "dati"
    monkeypatch.setenv("TLK_DATA_DIR", str(d))
    return d


def test_load_table_missing_model(data_dir):
    with pytest.raises(MetadataMissing) as e:
        store.load_table("HW1:1", "1.1.0")
    assert "importa-configurator" in str(e.value)
    assert store.fm_type_for("HW1:1") is None


@pytest.fixture
def fake_configurator(tmp_path, monkeypatch):
    """A zip with one synthetic exe (bundle with a fake Brand.dll)."""
    exe = make_bundle({"Brand.dll": b"fake", "other.dll": b"x"})
    zpath = tmp_path / "cfg.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("Configurator.exe", exe)
        z.writestr("readme.txt", "x")
    seen = []

    def fake_resources(dll: Path):
        seen.append(dll.read_bytes())
        return synthetic_xml()

    monkeypatch.setattr(store, "brand_resources", fake_resources)
    return zpath, exe, seen


def test_import_configurator_from_zip(data_dir, fake_configurator):
    zpath, _, seen = fake_configurator
    keys = store.import_configurator(zpath)
    assert seen == [b"fake"]
    assert {(k.hw, k.cfg_version) for k in keys} == {
        ("HW1:1", "1.1.0"),
        ("HW1:1", "1.2.0"),
        ("HW2:1", "1.1.0"),
    }  # HW9:1 is listed but never mentioned
    assert {k.fm_type for k in keys if k.hw == "HW1:1"} == {"FMX100"}
    assert (data_dir / "modelli" / "HW1_1_1.2.0.json").is_file()
    assert (data_dir / "modelli" / "HW1_1_1.1.0.json").is_file()

    table = store.load_table("HW1:1", "1.2.0")
    assert table[9003].max == 3
    assert table[2005].ptype == "int"
    assert store.load_table("HW1_1", "1.2.0")[9000].max == 100  # device style hw
    assert store.fm_type_for("HW1:1") == "FMX100"
    assert store.fm_type_for("HW1_1") == "FMX100"
    older = store.load_table("HW1:1", "1.1.0")  # every version is imported
    assert 9003 not in older and older[9000].max == 100
    with pytest.raises(MetadataMissing):
        store.load_table("HW1:1", "1.0.0")  # never mentions the model


def test_import_configurator_from_exe(data_dir, fake_configurator, tmp_path):
    _, exe, _ = fake_configurator
    path = tmp_path / "Configurator.exe"
    path.write_bytes(exe)
    assert {k.hw for k in store.import_configurator(path)} == {"HW1:1", "HW2:1"}


def test_saved_json_is_plain_data(data_dir, fake_configurator):
    store.import_configurator(fake_configurator[0])
    data = json.loads((data_dir / "modelli" / "HW1_1_1.2.0.json").read_text(encoding="utf-8"))
    assert data["modello"] == "HW1:1" and data["fm_type"] == "FMX100"
    assert data["parametri"]["9001"]["choices"] == {"0": "First", "1": "Second"}


def test_saved_table_has_schema_sections_and_italian_keys(data_dir, fake_configurator):
    store.import_configurator(fake_configurator[0])
    data = json.loads((data_dir / "modelli" / "HW1_1_1.2.0.json").read_text(encoding="utf-8"))
    assert data["schema"] == store.SCHEMA
    assert data["sezioni"] == ["Collegamento", "Suoni e luci"]
    level = data["parametri"]["9000"]
    assert level["sezione"] == "Collegamento" and "Minimum = 0" in level["descrizione"]
    assert "description" not in level and "section" not in level
    table = store.load_table("HW1:1", "1.2.0")
    assert table[9004].section == "Suoni e luci" and table[9000].description.startswith("How strong")
    info = store.table_info("HW1:1", "1.2.0")
    assert info.schema == store.SCHEMA and info.sections == ["Collegamento", "Suoni e luci"]


def test_a_table_of_the_first_format_still_loads(data_dir):
    folder = data_dir / "modelli"
    folder.mkdir(parents=True)
    old = {
        "modello": "HW1:1",
        "versione_cfg": "1.1.0",
        "fm_type": "FMX100",
        "parametri": {"2005": {"id": 2005, "label_en": "Door", "ptype": "int", "min": 0, "max": 65535}},
    }
    (folder / "HW1_1_1.1.0.json").write_text(json.dumps(old), encoding="utf-8")
    table = store.load_table("HW1:1", "1.1.0")
    assert table[2005].max == 65535
    assert table[2005].description is None and table[2005].section is None
    info = store.table_info("HW1:1", "1.1.0")
    assert info.schema == 1 and info.sections == []


def test_table_info_of_a_missing_model(data_dir):
    with pytest.raises(MetadataMissing):
        store.table_info("HW1:1", "1.1.0")


def test_import_configurator_zip_without_exe(data_dir, tmp_path):
    zpath = tmp_path / "vuoto.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        z.writestr("readme.txt", "x")
    with pytest.raises(MissingInput):
        store.import_configurator(zpath)


def test_import_configurator_missing_file(data_dir, tmp_path):
    with pytest.raises(MissingInput):
        store.import_configurator(tmp_path / "non-esiste.zip")


def test_import_skips_unsafe_names_and_writes_only_inside_modelli(
    data_dir, tmp_path, monkeypatch, fake_configurator
):
    xml = synthetic_xml()
    ext = RESOURCE_NAMES["BaseExtension"]
    xml[ext] = xml[ext].replace(
        b"</BaseExtension>",
        b'<Software Version="../../escaped" DiffFor="1.2.0">'
        b'<Hardware Version="HW1:1"></Hardware></Software>'
        b'<Software Version="1.3.0" DiffFor="1.2.0">'
        b'<Hardware Version="HW1:1"></Hardware></Software>'
        b"</BaseExtension>",
    )
    hw = RESOURCE_NAMES["Hardware"]
    xml[hw] = xml[hw].replace(
        b"</Hardware>", b'<HardwareVersionType Version="../../evil" FmType="X" /></Hardware>'
    )
    monkeypatch.setattr(store, "brand_resources", lambda dll: xml)
    keys = store.import_configurator(fake_configurator[0])
    assert all(k.hw != "../../evil" and ".." not in k.cfg_version for k in keys)
    assert ("HW1:1", "1.3.0") in {(k.hw, k.cfg_version) for k in keys}
    produced = {p for p in tmp_path.rglob("*.json")}
    assert produced and all(p.parent == data_dir / "modelli" for p in produced)


@pytest.mark.parametrize(
    "hw,cfg",
    [("../../x", "1.0"), ("HW1:1", "../../x"), ("HW1:1", "a/b"), ("a\\b", "1"), ("", "1"), ("HW1:1", "")],
)
def test_lookups_reject_unsafe_names(data_dir, hw, cfg):
    with pytest.raises(MetadataMissing):
        store.load_table(hw, cfg)


@pytest.mark.parametrize("hw", ["../x", "*", "[a]", "", "a/b"])
def test_fm_type_for_rejects_unsafe_names(data_dir, fake_configurator, hw):
    store.import_configurator(fake_configurator[0])
    assert store.fm_type_for(hw) is None


@pytest.mark.parametrize(
    "content",
    ["not json", "{}", '{"parametri": []}', '{"parametri": {"1": {"bogus": 1}}}', '{"parametri": {"x": {}}}'],
)
def test_corrupt_table_file_is_metadata_missing(data_dir, content):
    path = data_dir / "modelli" / "HW1_1_1.0.json"
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(MetadataMissing) as e:
        store.load_table("HW1:1", "1.0")
    assert "importa" in str(e.value)
    assert store.fm_type_for("HW1:1") is None


def test_zip_executable_size_cap(data_dir, fake_configurator, monkeypatch):
    monkeypatch.setattr(store, "MAX_EXE_BYTES", 10)
    with pytest.raises(MissingInput) as e:
        store.import_configurator(fake_configurator[0])
    assert "limite" in str(e.value)


def test_corrupt_zip(data_dir, tmp_path):
    bad = tmp_path / "rotto.zip"
    bad.write_bytes(b"PK\x03\x04 truncated")
    with pytest.raises(MissingInput):
        store.import_configurator(bad)


def test_data_dir_defaults_to_platformdirs(monkeypatch):
    monkeypatch.delenv("TLK_DATA_DIR", raising=False)
    assert store.data_dir().name.lower() == "tlk"


# ------------------------------------------------------------------- same_value


def test_same_value_compares_decimals_at_the_device_precision():
    from tlk.metadata.params import same_value

    ratio = spec(id=124, ptype="float", min=0, max=10)
    assert same_value(ratio, "0.700000", "0.7")
    assert same_value(ratio, "0.700000", " 0.70 ")
    assert not same_value(ratio, "0.700000", "0.75")
    assert not same_value(ratio, "0.700000", "0.7000005")  # the device rounds to 6 decimals


def test_same_value_compares_integers_as_numbers():
    from tlk.metadata.params import same_value

    port = spec(id=2005, min=0, max=65535)
    assert same_value(port, "5070", "05070")
    assert not same_value(port, "5070", "5027")


def test_same_value_without_spec_only_ignores_surrounding_blanks():
    from tlk.metadata.params import same_value

    assert same_value(None, "5070", " 5070 ")
    assert not same_value(None, "0.700000", "0.7")  # no guessing without metadata
    assert not same_value(None, "5070", "05070")
    assert same_value(None, None, None) and not same_value(None, None, "1")


def test_same_value_of_a_text_spec_is_exact():
    from tlk.metadata.params import same_value

    name = spec(id=2004, ptype="string", max_len=55)
    assert same_value(name, "srv.example", "srv.example")
    assert not same_value(name, "srv.example", "srv.example ")


# ------------------------------------------------------------- secrets in errors


@pytest.mark.parametrize(
    "kind, value",
    [
        (dict(ptype="int", min=0, max=9999), "seg12x"),
        (dict(ptype="int", min=0, max=9999), "123456"),
        (dict(ptype="float", min=0, max=1), "77.5"),
        (dict(ptype="enum", choices={"0": "a"}), "segreto"),
        (dict(ptype="bitmask", mask=1), "segreto"),
        (dict(ptype="bitmask", mask=1), "6"),
    ],
)
@pytest.mark.parametrize("secret_id", [2002, 2003, 802, 3003, 3004])
def test_validation_errors_never_echo_a_secret_value(kind, value, secret_id):
    with pytest.raises(InvalidValue) as e:
        validate(spec(id=secret_id, **kind), value)
    assert value not in str(e.value)
    assert f"Parametro {secret_id}" in str(e.value)


def test_validation_errors_still_echo_ordinary_values():
    with pytest.raises(InvalidValue) as e:
        validate(spec(id=2005, min=0, max=65535), "abc")
    assert "'abc'" in str(e.value)


def test_a_version_with_a_colon_never_puts_it_in_the_file_name(tmp_path, monkeypatch):
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path))
    key = store.ModelKey(hw="GH52:1", cfg_version="7.0:47", fm_type="GH5200")
    store._save(key, {1: ParamSpec(id=1, label_en="x", ptype="int")})
    [path] = (tmp_path / "modelli").iterdir()
    assert ":" not in path.name
    assert 1 in store.load_table("GH52:1", "7.0:47")


@pytest.mark.skipif(os.name != "posix", reason="a ':' in a file name is not possible on Windows")
def test_a_table_saved_with_a_colon_in_its_name_still_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path))
    key = store.ModelKey(hw="GH52:1", cfg_version="7.0:47", fm_type="GH5200")
    store._save(key, {1: ParamSpec(id=1, label_en="x", ptype="int")})
    [path] = (tmp_path / "modelli").iterdir()
    path.rename(path.with_name("GH52_1_7.0:47.json"))  # the name older versions used
    assert 1 in store.load_table("GH52:1", "7.0:47")


def test_metadata_missing_names_the_real_import_command():
    assert "tlk importa-configurator" in MetadataMissing().message
