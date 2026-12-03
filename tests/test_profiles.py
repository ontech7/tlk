from pathlib import Path

import pytest

from tlk.cfgfile import CfgFile
from tlk.errors import InvalidValue, MissingInput
from tlk.profiles import Change, diff, italian_names, load_profile, profile_from_cfg


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "profilo.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_profile(tmp_path):
    path = write(
        tmp_path,
        "modello: GH5200\nnome: Test\nparametri:\n"
        "  - {id: 13050, valore: 40}\n"
        "  - {id: 102, valore: '3', nota: da completare}\n",
    )
    profile = load_profile(path)
    assert (profile.modello, profile.nome) == ("GH5200", "Test")
    assert profile.parametri == {13050: "40", 102: "3"}
    assert profile.note == {102: "da completare"}


def test_unknown_top_level_keys_are_ignored(tmp_path):
    path = write(tmp_path, "modello: GH5200\nextra: 1\nparametri: []\n")
    assert load_profile(path).parametri == {}


@pytest.mark.parametrize("param_id", [2001, 2002, 2003, 801, 802, 4000, 4150, 4199, 6000, 6009, 10])
def test_device_specific_ids_are_rejected_with_the_id_in_the_message(tmp_path, param_id):
    path = write(tmp_path, f"modello: GH5200\nparametri:\n  - {{id: {param_id}, valore: x}}\n")
    with pytest.raises(InvalidValue) as error:
        load_profile(path)
    assert str(param_id) in error.value.message


def test_ids_just_outside_the_excluded_ranges_are_fine(tmp_path):
    path = write(
        tmp_path,
        "modello: GH5200\nparametri:\n" + "".join(f"  - {{id: {i}, valore: 1}}\n" for i in (2000, 2004, 4200, 5999, 6010)),
    )
    assert set(load_profile(path).parametri) == {2000, 2004, 4200, 5999, 6010}


def test_duplicate_ids_are_rejected(tmp_path):
    path = write(tmp_path, "modello: M\nparametri:\n  - {id: 102, valore: 1}\n  - {id: 102, valore: 2}\n")
    with pytest.raises(InvalidValue):
        load_profile(path)


def test_error_messages_never_echo_values(tmp_path):
    path = write(tmp_path, "modello: M\nparametri:\n  - {id: 2001, valore: segreto-xyz}\n")
    with pytest.raises(InvalidValue) as error:
        load_profile(path)
    assert "segreto-xyz" not in error.value.message
    path = write(tmp_path, "modello: M\nparametri:\n  - {id: 2004, valore: 'a;b-segreto'}\n")
    with pytest.raises(InvalidValue) as error:
        load_profile(path)
    assert "segreto" not in error.value.message


@pytest.mark.parametrize("value", ["a;b", "a:b", "a\\nb", "a\\rb", "true", "[1]", "null"])
def test_values_the_protocol_cannot_carry_are_rejected(tmp_path, value):
    path = write(tmp_path, f'modello: M\nparametri:\n  - {{id: 2004, valore: "{value}"}}\n')
    if value == "true":
        path.write_text("modello: M\nparametri:\n  - {id: 2004, valore: true}\n")
    elif value == "[1]":
        path.write_text("modello: M\nparametri:\n  - {id: 2004, valore: [1]}\n")
    elif value == "null":
        path.write_text("modello: M\nparametri:\n  - {id: 2004, valore: null}\n")
    with pytest.raises(InvalidValue):
        load_profile(path)


@pytest.mark.parametrize(
    "text",
    ["parametri: []\n", "modello: M\n", "- 1\n", "modello: [\n", "modello: M\nparametri:\n  - {id: 1}\n"],
)
def test_bad_shape_is_missing_input(tmp_path, text):
    with pytest.raises(MissingInput):
        load_profile(write(tmp_path, text))


def test_missing_file_is_missing_input(tmp_path):
    with pytest.raises(MissingInput):
        load_profile(tmp_path / "non-esiste.yaml")


def test_yaml_is_loaded_safely(tmp_path):
    path = write(tmp_path, "modello: !!python/object/apply:os.getcwd []\nparametri: []\n")
    with pytest.raises(MissingInput):
        load_profile(path)


def test_diff_volume_has_the_italian_label():
    names = italian_names()
    assert diff({13050: "100"}, {13050: "40"}, names) == [
        Change(id=13050, label="Volume", current="100", target="40", include=True)
    ]


def test_diff_only_differences_sorted_by_id_and_missing_is_none():
    config = {102: "3", 13050: "40", 2004: "a"}
    target = {13050: "40", 102: "0", 14195: "500", 2004: "b"}
    changes = diff(config, target, {102: "Modalità sonno"})
    assert [c.id for c in changes] == [102, 2004, 14195]
    assert changes[0].label == "Modalità sonno"
    assert changes[1].label == "Parametro 2004"
    assert changes[2].current is None and changes[2].target == "500"


def test_diff_with_nothing_to_change_is_empty():
    assert diff({1: "a"}, {1: "a"}, {}) == []


def test_profile_from_cfg_returns_the_params():
    cfg = CfgFile(header={"Title": "x"}, params={102: "3", 13050: "40"})
    assert profile_from_cfg(cfg) == {102: "3", 13050: "40"}


def test_italian_names_cover_the_task_parameters():
    names = italian_names()
    required = {102, 103, 107, 10000, 10005, 10050, 10055, 12100, 13050, 14193, 14195, *range(2000, 2008)}
    assert required <= set(names)
    assert names[13050] == "Volume"
    assert names[102] == "Modalità sonno"
    assert names[2004] == "Server"
    assert names[2005] == "Porta"
    assert names[2001] == "APN"
    assert names[12100] == "Uomo a terra"
    assert names[2000] == "Connessione dati"
    assert names[2007] == "Server di riserva"
    assert names[2008] == "Porta del server di riserva"


def test_diff_compares_decimals_as_the_device_keeps_them():
    from tlk.metadata.params import ParamSpec

    specs = {124: ParamSpec(id=124, label_en="Ratio", ptype="float", min=0, max=10)}
    config = {124: "0.700000"}
    assert diff(config, {124: "0.7"}, {}, specs) == []
    [change] = diff(config, {124: "0.75"}, {}, specs)
    assert change.current == "0.700000" and change.target == "0.75"
    # Without metadata nothing is guessed: only surrounding blanks are ignored.
    assert len(diff(config, {124: "0.7"}, {})) == 1
    assert diff({2005: "5070"}, {2005: " 5070 "}, {}) == []


@pytest.mark.parametrize("value", ["010", "1:30", "0x1F", "1_000", "yes", "1.5e+3", "~", ".inf"])
def test_unquoted_values_yaml_would_change_are_refused(tmp_path, value):
    path = write(tmp_path, f"modello: M\nparametri:\n  - {{id: 102, valore: {value}}}\n")
    with pytest.raises(InvalidValue) as error:
        load_profile(path)
    assert "tra virgolette" in error.value.message
    assert value not in error.value.message


def test_values_keep_the_text_written_in_the_file(tmp_path):
    path = write(
        tmp_path,
        "modello: M\nparametri:\n"
        "  - {id: 102, valore: \"010\"}\n"
        "  - {id: 124, valore: 0.7}\n"
        "  - {id: 13050, valore: 40}\n"
        "  - {id: 103, valore: -5}\n"
        "  - {id: 2004, valore: srv.example.org}\n",
    )
    assert load_profile(path).parametri == {
        102: "010", 124: "0.7", 13050: "40", 103: "-5", 2004: "srv.example.org"
    }


@pytest.mark.parametrize("param_id", ["010", "0x0A", "'102'", "1_02"])
def test_ids_must_be_plain_integers(tmp_path, param_id):
    path = write(tmp_path, f"modello: M\nparametri:\n  - {{id: {param_id}, valore: 1}}\n")
    with pytest.raises(InvalidValue):
        load_profile(path)
