import gzip
import json
import os
import stat
from datetime import datetime
from pathlib import Path

import pytest

from tlk import commands, session as session_module
from tlk.cfgfile import CfgFile, backup_path, read_cfg, write_cfg
from tlk.errors import (
    ConnectionLost,
    ForbiddenCommand,
    InvalidValue,
    MissingInput,
    ReadbackMismatch,
    WriteFailed,
)
from tlk.fake import FakeDevice
from tlk.metadata.params import ParamSpec
from tlk.router import PortOwner
from tlk.session import DeviceInfo, DeviceSession
from tlk.textproto import chunk_setparam, parse_getcfg

FIXTURES = Path(__file__).parent / "fixtures"
SILENCE = 0.05
WHEN = datetime(2026, 12, 2, 14, 5)
VOLUME = 13050  # 100 in the fixture
VOLUME_SPEC = ParamSpec(id=VOLUME, label_en="Volume", ptype="int", min=0, max=100)
INFO = DeviceInfo(
    firmware="55.02.03",
    cfg_version="7.0.47",
    hardware="GH52:1",
    imei="350000000000001",
    spec_id="1",
    fw_revision="05",
    sim1="WORKING",
    raw={},
)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "dati"
    monkeypatch.setenv("TLK_DATA_DIR", str(d))
    return d


@pytest.fixture
def make_session():
    owners: list[PortOwner] = []

    def make(device: FakeDevice) -> DeviceSession:
        owner = PortOwner(device, silence=SILENCE)
        owners.append(owner)
        owner.start()
        return DeviceSession(owner)

    yield make
    for owner in owners:
        owner.stop()


def config_commands(device: FakeDevice) -> list[bytes]:
    """What was sent, without the .log:0/.log:1 the router adds."""
    return [c for c in device.received if c not in (commands.LOG_OFF, commands.LOG_ON)]


def backups(data_dir: Path) -> list[Path]:
    folder = data_dir / "backup"
    return sorted(folder.iterdir()) if folder.is_dir() else []


# --- .cfg files ---------------------------------------------------------------


def test_write_cfg_then_read_cfg_gives_the_same_data(tmp_path):
    cfg = CfgFile(
        header={
            "ConfigurationVersion": "7.0.47",
            "HwVersion": "GH52_1",
            "Title": "CFG for FW 55.02.03++",
            "FmType": "GH5200",
            "SpecId": "1",
        },
        params={102: "0", 2004: "server.example.com", 2001: "", 13050: "100"},
    )
    path = tmp_path / "x.cfg"
    write_cfg(path, cfg)
    assert read_cfg(path) == cfg


def test_write_cfg_uses_the_configurator_layout(tmp_path):
    cfg = CfgFile(
        header={"SpecId": "1", "FmType": "GH5200", "Title": "T", "HwVersion": "GH52_1",
                "ConfigurationVersion": "7.0.47"},
        params={103: "1", 102: "0"},
    )
    path = tmp_path / "x.cfg"
    write_cfg(path, cfg)
    with gzip.open(path, "rb") as f:
        text = f.read().decode("ascii")
    assert text == (
        "ConfigurationVersion:7.0.47;HwVersion:GH52_1;Title:T;FmType:GH5200;SpecId:1;"
        "102:0;103:1;"
    )
    assert not list(tmp_path.glob("*.tmp"))


def write_raw(path: Path, text: bytes) -> Path:
    with gzip.open(path, "wb") as f:
        f.write(text)
    return path


def test_read_cfg_keeps_unknown_header_keys(tmp_path):
    path = write_raw(tmp_path / "x.cfg", b"ConfigurationVersion:7.0.47;Nuova:a:b;102:0;")
    cfg = read_cfg(path)
    assert cfg.header == {"ConfigurationVersion": "7.0.47", "Nuova": "a:b"}
    assert cfg.params == {102: "0"}


@pytest.mark.parametrize(
    "content",
    [
        b"not gzip at all",
        gzip.compress(b"ConfigurationVersion:7.0.47;102:0;")[:-6],  # truncated
        gzip.compress(b"ConfigurationVersion:7.0.47;senza-due-punti;102:0;"),
        gzip.compress(b"ConfigurationVersion:7.0.47;102:0;102:1;"),  # duplicate id
        gzip.compress(b"ConfigurationVersion:7.0.47;"),  # no parameters
        gzip.compress(b":vuoto;102:0;"),  # empty key
        b"",
    ],
)
def test_read_cfg_rejects_malformed_files(tmp_path, content):
    path = tmp_path / "x.cfg"
    path.write_bytes(content)
    with pytest.raises(MissingInput) as exc_info:
        read_cfg(path)
    assert "x.cfg" in exc_info.value.message


def test_read_cfg_rejects_a_missing_file(tmp_path):
    with pytest.raises(MissingInput):
        read_cfg(tmp_path / "manca.cfg")


def test_read_cfg_rejects_a_huge_file(tmp_path, monkeypatch):
    from tlk import cfgfile

    monkeypatch.setattr(cfgfile, "MAX_CFG_BYTES", 100)
    path = write_raw(tmp_path / "x.cfg", b"102:0;" * 100)
    with pytest.raises(MissingInput):
        read_cfg(path)


# --- backup names -------------------------------------------------------------


def test_backup_path_without_imported_model_uses_the_hardware(data_dir):
    assert backup_path(INFO, WHEN) == data_dir / "backup" / "GH52_1-0001_2026-12-02_14-05.cfg"


def test_backup_path_uses_the_fm_type_of_the_imported_model(data_dir):
    models = data_dir / "modelli"
    models.mkdir(parents=True)
    (models / "GH52_1_7.0.47.json").write_text(
        json.dumps({"modello": "GH52:1", "versione_cfg": "7.0.47", "fm_type": "GH5200",
                    "parametri": {}}),
        encoding="utf-8",
    )
    assert backup_path(INFO, WHEN).name == "GH5200-0001_2026-12-02_14-05.cfg"


def test_backup_path_never_reuses_an_existing_name(data_dir):
    first = backup_path(INFO, WHEN)
    first.parent.mkdir(parents=True)
    first.write_bytes(b"old")
    second = backup_path(INFO, WHEN)
    assert second.name == "GH52_1-0001_2026-12-02_14-05_2.cfg"
    second.write_bytes(b"old")
    assert backup_path(INFO, WHEN).name == "GH52_1-0001_2026-12-02_14-05_3.cfg"


def test_backup_path_sanitizes_device_strings(data_dir):
    odd = DeviceInfo("", "", "../GH/52", "12/../34", "", "", "", {})
    path = backup_path(odd, WHEN)
    assert path.parent == data_dir / "backup"
    assert "/" not in path.name and ".." not in path.name


# --- write_config -------------------------------------------------------------


def test_write_config_backs_up_writes_saves_and_verifies(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    report = make_session(device).write_config({VOLUME: "40"}, {VOLUME: VOLUME_SPEC})

    sent = config_commands(device)
    assert sent == [
        commands.CFG_INFO,
        commands.SEC_STATUS,
        commands.CFG_CONNECT,
        commands.CFG_GETCFG,
        b":cfg_setparam:13050:40\r",
        commands.CFG_SAVE,
        commands.CFG_GETCFG,
        commands.CFG_DISCONNECT,
    ]
    assert report.written == {VOLUME: "40"}
    assert report.verified == {VOLUME: True}
    assert report.error is None
    assert report.backup == data_dir / "backup" / report.backup.name
    saved = read_cfg(report.backup)
    assert saved.params[VOLUME] == "100"  # the configuration before the write
    assert len(saved.params) == 6173
    assert saved.header == {
        "ConfigurationVersion": "7.0.47",
        "HwVersion": "GH52_1",
        "Title": "CFG for FW 55.02.03++",
        "FmType": "GH52_1",
        "SpecId": "1",
    }


def test_write_config_normalizes_and_skips_unchanged_values(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    # 14195 is 100 in the fixture: unchanged, not written.
    changes = {VOLUME: " 40 ", 14195: "100"}
    report = make_session(device).write_config(changes, {VOLUME: VOLUME_SPEC})
    assert b":cfg_setparam:13050:40\r" in device.received
    assert report.written == {VOLUME: "40"}
    assert report.verified == {VOLUME: True}


def test_nothing_to_change_sends_no_write_and_makes_no_backup(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    report = make_session(device).write_config({VOLUME: "100"}, None)
    sent = config_commands(device)
    assert not any(c.startswith(b":cfg_setparam") for c in sent)
    assert commands.CFG_SAVE not in sent
    assert sent[-1] == commands.CFG_DISCONNECT
    assert report.backup is None and report.written == {} and report.verified == {}
    assert backups(data_dir) == []


def test_no_changes_touches_nothing(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    session = make_session(device)
    before = list(device.received)  # .log:0 from PortOwner.start()
    report = session.write_config({}, None)
    assert device.received == before
    assert report.backup is None and report.written == {}


def test_write_in_chunks_acknowledged_one_by_one(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    # 2004 has max 55 in reality; 24 domains of 50 chars do not fit in one command.
    changes = {VOLUME: "40", 2004: "a" * 50}
    params = parse_getcfg((FIXTURES / "getcfg.bin").read_bytes())
    string_ids = [pid for pid, v in params.items() if pid not in (10, VOLUME, 2004)][:20]
    for pid in string_ids:
        changes[pid] = "z" * 60
    report = make_session(device).write_config(changes, None)
    chunks = [c for c in device.received if c.startswith(b":cfg_setparam:")]
    assert len(chunks) > 1
    assert all(len(c) < commands.MAX_SETPARAM_LENGTH for c in chunks)
    assert report.written == changes
    assert all(report.verified.values())


def many_changes() -> dict[int, str]:
    """Enough long string values to need more than one setparam command."""
    params = parse_getcfg((FIXTURES / "getcfg.bin").read_bytes())
    ids = [pid for pid in params if pid not in (10, VOLUME)][:25]
    return {pid: "z" * 60 for pid in ids}


def test_cable_pulled_on_a_later_chunk_names_the_block_in_flight(data_dir, make_session):
    changes = many_changes()
    chunks = chunk_setparam(changes)
    assert len(chunks) == 2
    first = [int(p.split(b":")[0]) for p in chunks[0][len(b":cfg_setparam:") : -1].split(b";")]
    in_flight = [pid for pid in changes if pid not in first]
    device = FakeDevice(FIXTURES, disconnect_after=f":cfg_setparam:{in_flight[0]}")
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config(changes, None)
    report = exc_info.value.report
    message = exc_info.value.message
    assert list(report.written) == first
    assert list(report.uncertain) == in_flight
    assert "confermati dal dispositivo: " + ", ".join(map(str, first)) in message
    assert "potrebbero essere stati applicati: " + ", ".join(map(str, in_flight)) in message
    assert "Il salvataggio non è stato confermato" in message
    assert str(report.backup) in message


def test_verified_write_survives_a_failed_disconnect(data_dir, make_session):
    """The link drops on :cfg_disconnect: the write is done, the report says so."""
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_disconnect")
    report = make_session(device).write_config({VOLUME: "40"}, None)
    assert report.written == {VOLUME: "40"}
    assert report.verified == {VOLUME: True}
    assert report.uncertain == {}
    assert report.backup.is_file()
    assert "riletti uguali: 13050" in report.error
    assert "modalità configurazione non è stata confermata" in report.error
    assert "scollegato" in report.error
    assert str(report.backup) in report.error


def test_failed_disconnect_without_a_write_still_raises(data_dir, make_session):
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_disconnect")
    with pytest.raises(ConnectionLost):
        make_session(device).write_config({VOLUME: "100"}, None)  # unchanged


def test_readback_mismatch_carries_the_report(data_dir, make_session):
    device = FakeDevice(FIXTURES, ignore_writes=True)
    with pytest.raises(ReadbackMismatch) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, {VOLUME: VOLUME_SPEC})
    report = exc_info.value.report
    assert report.written == {VOLUME: "40"}
    assert report.verified == {VOLUME: False}
    assert report.error == exc_info.value.message
    assert "13050" in report.error and str(report.backup) in report.error
    assert report.backup.is_file()
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


def test_cable_pulled_after_save_stops_with_a_clear_message(data_dir, make_session):
    """Review Focus 2: no traceback, what was written, where the backup is."""
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_save")
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, {VOLUME: VOLUME_SPEC})
    err = exc_info.value
    report = err.report
    assert report.backup.is_file()
    assert read_cfg(report.backup).params[VOLUME] == "100"
    assert report.written == {VOLUME: "40"}
    assert report.verified == {}
    assert report.error == err.message
    assert "13050" in err.message
    assert str(report.backup) in err.message
    assert "scollegato" in err.message
    assert "salvataggio" in err.message
    assert "Traceback" not in err.message and "Exception" not in err.message
    assert ":40" not in err.message and "=40" not in err.message  # values never echoed


def test_cable_pulled_after_setparam_reports_nothing_confirmed(data_dir, make_session):
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_setparam")
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, None)
    report = exc_info.value.report
    assert report.written == {}
    assert report.uncertain == {VOLUME: "40"}
    assert report.backup.is_file()
    message = exc_info.value.message
    assert str(report.backup) in message
    assert "potrebbero essere stati applicati: 13050" in message


def test_failed_save_stops_with_write_failed(data_dir, make_session):
    device = FakeDevice(FIXTURES, fail_save=True)
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, None)
    report = exc_info.value.report
    assert report.written == {VOLUME: "40"}
    assert "salvataggio" in exc_info.value.message
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT
    assert config_commands(device).count(commands.CFG_GETCFG) == 1  # no readback


def test_short_acknowledgement_stops_before_save(data_dir, make_session):
    device = FakeDevice(FIXTURES, setparam_shortfall=1)
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40", 14195: "200"}, None)
    report = exc_info.value.report
    assert report.written == {}
    assert report.uncertain == {VOLUME: "40", 14195: "200"}
    assert "potrebbero essere stati applicati: 13050, 14195" in exc_info.value.message
    assert commands.CFG_SAVE not in device.received
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


def test_unreadable_reply_to_setparam_is_a_write_failure(data_dir, make_session, monkeypatch):
    monkeypatch.setattr(session_module, "SETPARAM_TIMEOUT", 0.1)
    device = FakeDevice(FIXTURES, mute_setparam=True)
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, None)
    assert exc_info.value.report.written == {}
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


def test_backup_failure_writes_nothing(data_dir, make_session):
    data_dir.mkdir(parents=True)
    (data_dir / "backup").write_text("not a folder")
    device = FakeDevice(FIXTURES)
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, None)
    assert exc_info.value.report.backup is None
    assert "backup" in exc_info.value.message
    assert not any(c.startswith(b":cfg_setparam") for c in device.received)
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


@pytest.mark.parametrize(
    "changes",
    [
        {VOLUME: "150"},  # out of the spec's limits
        {VOLUME: "40", 2001: "a;b"},  # ';' in a value without spec
        {VOLUME: "40", 10: "1234"},  # keyword
        {VOLUME: "40", 2001: "caffè"},  # not ASCII
        {VOLUME: "40", 2001: "x" * 1100},  # longer than one command
    ],
)
def test_invalid_values_are_rejected_before_any_byte(data_dir, make_session, changes):
    device = FakeDevice(FIXTURES)
    session = make_session(device)
    before = list(device.received)  # .log:0 from PortOwner.start()
    with pytest.raises((InvalidValue, ForbiddenCommand)):
        session.write_config(changes, {VOLUME: VOLUME_SPEC})
    assert device.received == before
    assert backups(data_dir) == []


def test_unknown_parameter_is_rejected_before_writing(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    with pytest.raises(InvalidValue) as exc_info:
        make_session(device).write_config({VOLUME: "40", 99999: "1"}, None)
    assert "99999" in exc_info.value.message
    assert not any(c.startswith(b":cfg_setparam") for c in device.received)
    assert backups(data_dir) == []
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


def test_ctrl_c_mid_write_leaves_config_mode_and_reports(data_dir, make_session, monkeypatch):
    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(DeviceSession, "_save", interrupted)
    device = FakeDevice(FIXTURES)
    with pytest.raises(WriteFailed) as exc_info:
        make_session(device).write_config({VOLUME: "40"}, None)
    report = exc_info.value.report
    assert report.written == {VOLUME: "40"}
    assert "interrotta" in exc_info.value.message
    assert str(report.backup) in exc_info.value.message
    assert config_commands(device)[-1] == commands.CFG_DISCONNECT


RATIO = 124  # "0.700000" in the fixture: the device keeps six decimals
RATIO_SPEC = ParamSpec(id=RATIO, label_en="Ratio", ptype="float", min=0, max=10)


def test_fake_device_keeps_decimals_like_the_device(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    report = make_session(device).write_config({RATIO: "0.75"}, {RATIO: RATIO_SPEC})
    assert device.params == {RATIO: "0.750000"}
    assert b":cfg_setparam:124:0.75\r" in device.received
    assert report.verified == {RATIO: True}  # "0.75" reads back "0.750000": equal


def test_a_decimal_equal_to_the_device_value_is_not_written(data_dir, make_session):
    device = FakeDevice(FIXTURES)
    report = make_session(device).write_config({RATIO: "0.7"}, {RATIO: RATIO_SPEC})
    assert not any(c.startswith(b":cfg_setparam") for c in device.received)
    assert report.written == {} and report.backup is None


posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
def test_backups_are_readable_by_the_user_only(data_dir, make_session):
    report = make_session(FakeDevice(FIXTURES)).write_config({VOLUME: "40"}, {VOLUME: VOLUME_SPEC})
    assert mode(report.backup) == 0o600
    assert mode(report.backup.parent) == 0o700 and mode(data_dir) == 0o700
    assert not list(report.backup.parent.glob("*.tmp"))


@posix_only
def test_a_backup_in_a_folder_of_the_user_keeps_the_folder_as_it_is(tmp_path, data_dir):
    folder = tmp_path / "miei"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    path = folder / "copia.cfg"
    write_cfg(path, CfgFile(header={"FmType": "GH5200"}, params={1: "a"}))
    assert mode(path) == 0o600 and mode(folder) == 0o755


@posix_only
def test_data_folders_made_earlier_become_private(data_dir):
    from tlk.metadata.store import private_dir

    (data_dir / "log").mkdir(parents=True, mode=0o755)
    data_dir.chmod(0o755)
    (data_dir / "log").chmod(0o755)
    private_dir(data_dir / "log")
    assert mode(data_dir) == 0o700 and mode(data_dir / "log") == 0o700
