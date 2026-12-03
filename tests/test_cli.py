"""Headless command line: envelope, exit codes, every subcommand on the fake device.

No test opens a real serial port (a real device may be plugged in): every
test uses ``--finto`` or a patched ``find_devices``, and ``SerialTransport.open``
is made to fail if anything tries anyway.
"""

import functools
import gzip
import importlib.metadata
import json
import threading
import time
from pathlib import Path

import pytest

from tlk import cli, commands
from tlk.cfgfile import CfgFile, read_cfg, write_cfg
from tlk.fake import FakeDevice
from tlk.metadata.params import ParamSpec
from tlk.metadata.store import ModelKey, _save
from tlk.router import PortOwner
from tlk.transport import DeviceCandidate, SerialTransport

FIXTURES = Path(__file__).parent / "fixtures"
FINTO = ["--finto", str(FIXTURES)]
IMEI_LAST4 = "0001"  # the fixture IMEI is 350000000000001
STATUS_PAYLOADS = [bytes.fromhex(h) for h in json.loads((FIXTURES / "status_device.json").read_text())]


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    """Data in tmp, no real device, fast port silence."""
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.setattr(cli, "find_devices", lambda: [])

    def no_real_port(self):
        raise AssertionError("a test tried to open a real serial port")

    monkeypatch.setattr(SerialTransport, "open", no_real_port)
    monkeypatch.setattr(cli, "PortOwner", functools.partial(PortOwner, silence=0.05))


@pytest.fixture
def device(monkeypatch):
    """The FakeDevice used by --finto, built by the test (and inspectable)."""
    holder: dict[str, FakeDevice] = {}

    def use(**kwargs) -> FakeDevice:
        kwargs.setdefault("status_payloads", STATUS_PAYLOADS)
        fake = FakeDevice(FIXTURES, **kwargs)
        holder["device"] = fake
        monkeypatch.setattr(cli, "_fake_device", lambda folder: fake)
        return fake

    return use


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1, f"one envelope expected, got: {out!r}"
    envelope = json.loads(lines[0])
    assert set(envelope) == {"ok", "comando", "dati", "errore"}
    return code, envelope


def seed_table(specs: dict[int, ParamSpec]) -> None:
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), specs)


def setparams(fake: FakeDevice) -> list[bytes]:
    return [c for c in fake.received if c.startswith(b":cfg_setparam")]


# --- Step 1 of the brief ------------------------------------------------------------


def test_info_envelope(capsys):
    code, env = run(capsys, *FINTO, "--json", "info")
    assert code == 0
    assert env["ok"] is True and env["comando"] == "info" and env["errore"] is None
    assert env["dati"]["hardware"] == "GH52:1"
    assert env["dati"]["imei"] == "350000000000001"
    assert env["dati"]["protetto"] is False


def test_global_options_after_the_subcommand(capsys):
    code, env = run(capsys, "info", "--json", *FINTO)
    assert code == 0 and env["dati"]["hardware"] == "GH52:1"


def test_scrivi_without_conferma_only_shows_the_change(capsys, device):
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40")
    assert code == 0
    assert env["dati"]["scritto"] is False
    assert env["dati"]["metadati"] is False
    [change] = env["dati"]["modifiche"]
    assert change["id"] == 13050 and change["current"] == "100" and change["target"] == "40"
    assert change["label"] == "Volume"
    assert setparams(fake) == [] and commands.CFG_SAVE not in fake.received


def test_scrivi_with_conferma_writes_and_verifies(capsys, device, tmp_path):
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40", "--conferma")
    assert code == 0
    assert env["dati"]["verified"] == {"13050": True}
    assert env["dati"]["written"] == {"13050": "40"}
    assert env["dati"]["error"] is None and env["dati"]["uncertain"] == {}
    backup = Path(env["dati"]["backup"])
    assert backup.is_file() and backup.is_relative_to(tmp_path / "dati")
    assert fake.params == {13050: "40"}
    assert fake.received[-1] == commands.CFG_DISCONNECT


def test_scrivi_out_of_range_is_exit_20_before_config_mode(capsys, device):
    seed_table({2005: ParamSpec(id=2005, label_en="Port", ptype="int", min=0, max=65535)})
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "2005=70000")
    assert code == 20
    assert env["ok"] is False and env["dati"] is None
    assert env["errore"]["codice"] == "valore_non_valido"
    assert "65535" in env["errore"]["messaggio"]
    assert commands.CFG_CONNECT not in fake.received


def test_leggi_on_a_protected_device_is_exit_12(capsys, device):
    fake = device(protected=True)
    code, env = run(capsys, *FINTO, "--json", "leggi")
    assert code == 12
    assert env["errore"]["codice"] == "dispositivo_protetto"
    assert commands.CFG_CONNECT not in fake.received


def test_no_device_is_exit_10_with_the_checks(capsys):
    code, env = run(capsys, "--json", "info")
    assert code == 10
    assert env["errore"]["codice"] == "nessun_dispositivo"
    message = env["errore"]["messaggio"]
    assert "cavo" in message and "driver" in message


def test_two_devices_without_porta_is_exit_2_with_the_list(capsys, monkeypatch):
    found = [
        DeviceCandidate("/dev/cu.usbmodem1", "GH5200", 0x0E8D, 0x0023, 0),
        DeviceCandidate("/dev/cu.usbmodem2", "GH5200", 0x0E8D, 0x0023, 0),
    ]
    monkeypatch.setattr(cli, "find_devices", lambda: found)
    code, env = run(capsys, "--json", "info")
    assert code == 2
    assert env["errore"]["codice"] == "input_mancante"
    assert "--porta" in env["errore"]["messaggio"]
    assert "/dev/cu.usbmodem1" in env["errore"]["messaggio"]
    assert [d["port"] for d in env["dati"]["dispositivi"]] == [
        "/dev/cu.usbmodem1",
        "/dev/cu.usbmodem2",
    ]


# --- the other subcommands -------------------------------------------------------------


def test_rileva_with_finto_and_without_devices(capsys):
    code, env = run(capsys, *FINTO, "--json", "rileva")
    assert code == 0 and len(env["dati"]["dispositivi"]) == 1
    code, env = run(capsys, "--json", "rileva")
    assert code == 10


def test_stato_uses_the_fmbx_status(capsys, device):
    device()
    code, env = run(capsys, *FINTO, "--json", "stato")
    assert code == 0
    assert env["dati"]["source"] == "fmbx"
    json.dumps(env)  # every value is plain JSON (bytes turned into text)


def test_finto_loads_the_status_fixture():
    fake = cli._fake_device(FIXTURES)
    assert fake.status_payloads


def test_leggi_selected_ids(capsys):
    code, env = run(capsys, *FINTO, "--json", "leggi", "2004", "2005", "99999")
    assert code == 0
    assert env["dati"]["parametri"] == {"2004": "server.example.com", "2005": "5070"}
    assert env["dati"]["mancanti"] == [99999]


def test_leggi_rejects_a_non_numeric_id(capsys):
    code, env = run(capsys, *FINTO, "--json", "leggi", "abc")
    assert code == 2


def test_scrivi_bad_pairs(capsys):
    assert run(capsys, *FINTO, "--json", "scrivi", "13050")[0] == 2
    assert run(capsys, *FINTO, "--json", "scrivi", "x=1")[0] == 2
    assert run(capsys, *FINTO, "--json", "scrivi", "10=segreto")[0] == 2
    assert run(capsys, *FINTO, "--json", "scrivi", "2004=a;b")[0] == 20


def test_scrivi_splits_on_the_first_equal_sign(capsys, device):
    device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "2004=a=b")
    assert code == 0
    assert env["dati"]["modifiche"][0]["target"] == "a=b"


def test_scrivi_unknown_id_is_rejected_in_the_preview(capsys):
    code, env = run(capsys, *FINTO, "--json", "scrivi", "99999=1")
    assert code == 20


def test_scrivi_reports_metadata(capsys):
    seed_table({13050: ParamSpec(id=13050, label_en="Volume", ptype="int", min=0, max=100)})
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=040", "2004=x")
    assert code == 0
    assert env["dati"]["metadati"] is True
    assert env["dati"]["senza_metadati"] == [2004]
    targets = {c["id"]: c["target"] for c in env["dati"]["modifiche"]}
    assert targets == {13050: "40", 2004: "x"}


def test_write_failure_envelope_carries_the_report(capsys, device):
    device(ignore_writes=True)
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40", "--conferma")
    assert code == 31
    assert env["ok"] is False and env["errore"]["codice"] == "rilettura_diversa"
    assert env["dati"]["verified"] == {"13050": False}
    assert env["dati"]["backup"]


def test_write_cable_pulled_envelope(capsys, device):
    device(disconnect_after=":cfg_save")
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40", "--conferma")
    assert code == 30
    assert env["dati"]["written"] == {"13050": "40"}
    assert "Backup" in env["errore"]["messaggio"]


def write_profile(tmp_path, body: str) -> Path:
    path = tmp_path / "profilo.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_confronta_profile(capsys, tmp_path):
    path = write_profile(
        tmp_path, "modello: GH52:1\nparametri:\n  - {id: 13050, valore: 40}\n  - {id: 2005, valore: 5070}\n"
    )
    code, env = run(capsys, *FINTO, "--json", "confronta", str(path))
    assert code == 0
    assert [c["id"] for c in env["dati"]["modifiche"]] == [13050]
    assert env["dati"]["uguali"] == 1


def test_applica_preview_and_write(capsys, device, tmp_path):
    path = write_profile(tmp_path, "modello: GH52:1\nparametri:\n  - {id: 13050, valore: 40}\n")
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "applica", str(path))
    assert code == 0 and env["dati"]["scritto"] is False and setparams(fake) == []
    code, env = run(capsys, *FINTO, "--json", "applica", str(path), "--conferma")
    assert code == 0 and env["dati"]["verified"] == {"13050": True}


def test_applica_other_model_is_refused(capsys, tmp_path):
    seed_table({})
    path = write_profile(tmp_path, "modello: FMB920\nparametri:\n  - {id: 13050, valore: 40}\n")
    code, env = run(capsys, *FINTO, "--json", "applica", str(path), "--conferma")
    assert code == 2 and "FMB920" in env["errore"]["messaggio"]


def test_applica_rejects_device_specific_ids(capsys, tmp_path):
    path = write_profile(tmp_path, "modello: GH52:1\nparametri:\n  - {id: 2001, valore: apn}\n")
    code, env = run(capsys, *FINTO, "--json", "applica", str(path))
    assert code == 20


def test_backup_to_a_file(capsys, tmp_path):
    target = tmp_path / "copia.cfg"
    code, env = run(capsys, *FINTO, "--json", "backup", str(target))
    assert code == 0 and env["dati"]["file"] == str(target)
    cfg = read_cfg(target)
    assert cfg.params[2005] == "5070" and cfg.header["HwVersion"] == "GH52_1"
    # never overwrites
    code, env = run(capsys, *FINTO, "--json", "backup", str(target))
    assert code == 2


def test_backup_default_path_has_the_imei_digits(capsys, tmp_path):
    code, env = run(capsys, *FINTO, "--json", "backup")
    assert code == 0
    path = Path(env["dati"]["file"])
    assert path.is_file() and f"-{IMEI_LAST4}_" in path.name


def make_backup(tmp_path, name: str, changes: dict[int, str]) -> Path:
    """A .cfg like a tlk backup of the fixture device, with some values changed."""
    source = tmp_path / "sorgente.cfg"
    assert cli.main([*FINTO, "--json", "backup", str(source)]) == 0
    cfg = read_cfg(source)
    cfg.params.update(changes)
    path = tmp_path / name
    write_cfg(path, cfg)
    return path


def test_ripristina_same_device(capsys, device, tmp_path):
    path = make_backup(tmp_path, f"GH5200-{IMEI_LAST4}_2026-12-02_10-00.cfg", {13050: "40", 10: "x"})
    capsys.readouterr()
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path))
    assert code == 0
    assert [c["id"] for c in env["dati"]["modifiche"]] == [13050]
    assert env["dati"]["scritto"] is False and setparams(fake) == []
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--conferma")
    assert code == 0 and env["dati"]["written"] == {"13050": "40"}
    for command in setparams(fake):
        pairs = command[len(b":cfg_setparam:") : -1].split(b";")
        assert not any(pair.startswith(b"10:") for pair in pairs)


def test_ripristina_other_imei_needs_the_flag(capsys, device, tmp_path):
    path = make_backup(tmp_path, "GH5200-9999_2026-12-02_10-00.cfg", {13050: "40", 2001: "altro"})
    capsys.readouterr()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--conferma")
    assert code == 2 and "--imei-diverso" in env["errore"]["messaggio"]
    device()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--imei-diverso")
    assert code == 0
    assert [c["id"] for c in env["dati"]["modifiche"]] == [13050]
    assert 2001 in env["dati"]["esclusi"]


def test_ripristina_unknown_origin_needs_the_flag(capsys, tmp_path):
    path = make_backup(tmp_path, "configurazione.cfg", {13050: "40"})
    capsys.readouterr()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path))
    assert code == 2 and "--imei-diverso" in env["errore"]["messaggio"]


def test_ripristina_other_model_is_refused(capsys, tmp_path):
    path = tmp_path / f"FMB920-{IMEI_LAST4}_2026-12-02_10-00.cfg"
    write_cfg(path, CfgFile(header={"HwVersion": "FMB9_1"}, params={13050: "40"}))
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--imei-diverso")
    assert code == 2 and "FMB9:1" in env["errore"]["messaggio"]


def test_ripristina_bad_file(capsys, tmp_path):
    path = tmp_path / "rotto.cfg"
    path.write_bytes(b"non gzip")
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path))
    assert code == 2


def test_diagnosi_reads_the_configuration_by_default(capsys, device):
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "0")
    assert code == 0
    assert env["dati"]["risultati"] and {"severity", "title", "detail"} <= set(env["dati"]["risultati"][0])
    assert env["dati"]["configurazione_letta"] is True
    assert commands.CFG_CONNECT in fake.received
    assert fake.received[-1] == commands.CFG_DISCONNECT


def test_diagnosi_senza_configurazione_never_enters_config_mode(capsys, device):
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "0", "--senza-configurazione")
    assert code == 0 and env["dati"]["configurazione_letta"] is False
    assert commands.CFG_CONNECT not in fake.received


def test_diagnosi_on_a_protected_device_skips_the_configuration(capsys, device):
    fake = device(protected=True)
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "0")
    assert code == 0
    assert env["dati"]["protetto"] is True and env["dati"]["configurazione_letta"] is False
    assert commands.CFG_CONNECT not in fake.received


LOG_LINES = (FIXTURES / "log_esempio.txt").read_text(encoding="latin-1").splitlines()[1:8]


def emit_when_log_on(fake: FakeDevice, lines: list[str]) -> threading.Thread:
    """Send log lines once tlk has turned the device log back on."""

    def worker():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if commands.LOG_ON in fake.received and fake.log_enabled:
                fake.emit_log(lines)
                return
            time.sleep(0.01)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def test_diagnosi_reads_the_log_and_never_shows_raw(capsys, device):
    fake = device(status_payloads=None)  # no FMBX: the status comes from the log
    emit_when_log_on(fake, LOG_LINES)
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "1")
    assert code == 0 and env["dati"]["eventi_letti"] >= len(LOG_LINES)
    text = json.dumps(env, ensure_ascii=False)
    assert "pdp activation failed" not in text and "login: , pass:" not in text
    assert any(r["severity"] == "problema" for r in env["dati"]["risultati"])


def test_log_collects_events_for_some_seconds(capsys, device):
    fake = device()
    emit_when_log_on(fake, LOG_LINES)
    code, env = run(capsys, *FINTO, "--json", "log", "--secondi", "1", "--categorie", "rete")
    assert code == 0
    events = env["dati"]["eventi"]
    assert events and all(e["categoria"] == "rete" for e in events)
    assert set(events[0]) == {"ora", "categoria", "messaggio", "suggerimento"}
    assert fake.log_enabled is False  # turned off again before closing


def test_log_segui_json_lines_and_grezzo(capsys, device):
    fake = device()
    emit_when_log_on(fake, LOG_LINES)
    code = cli.main([*FINTO, "--json", "log", "--segui", "--secondi", "1", "--grezzo"])
    assert code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(lines) >= len(LOG_LINES)
    assert all("grezzo" in line for line in lines)
    assert lines[0]["grezzo"] == LOG_LINES[0]


def test_ctrl_c_during_diagnosi_turns_the_log_off(capsys, device, monkeypatch):
    fake = device()

    def interrupted(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupted)
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "5")
    assert code == 130 and env["errore"]["codice"] == "interrotto"
    assert commands.LOG_ON in fake.received and fake.log_enabled is False


def test_ctrl_c_during_log_turns_the_log_off(capsys, device, monkeypatch):
    fake = device()

    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.queue.Queue, "get", interrupted)
    code, env = run(capsys, *FINTO, "--json", "log", "--secondi", "5")
    assert code == 130
    assert commands.LOG_ON in fake.received and fake.log_enabled is False


def test_log_unknown_category(capsys):
    code, env = run(capsys, *FINTO, "--json", "log", "--secondi", "0", "--categorie", "boh")
    assert code == 2


def test_modelli_and_importa(capsys, tmp_path):
    code, env = run(capsys, "--json", "modelli")
    assert code == 0 and env["dati"]["modelli"] == []
    seed_table({})
    code, env = run(capsys, "--json", "modelli")
    assert env["dati"]["modelli"] == [{"hw": "GH52:1", "cfg_version": "7.0.47", "fm_type": "GH5200"}]
    code, env = run(capsys, "--json", "importa-configurator", str(tmp_path / "manca.zip"))
    assert code == 2


def test_bad_arguments_give_an_envelope(capsys):
    code, env = run(capsys, "--json", "sconosciuto")
    assert code == 2 and env["errore"]["codice"] == "input_mancante"
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "-1")
    assert code == 2


def test_busy_port_is_exit_11(capsys, device):
    device(busy=True)
    code, env = run(capsys, *FINTO, "--json", "info")
    assert code == 11 and env["errore"]["codice"] == "porta_occupata"


def test_human_mode_error_is_one_line_without_traceback(capsys, device):
    device(protected=True)
    code = cli.main([*FINTO, "leggi"])
    captured = capsys.readouterr()
    assert code == 12
    assert "Traceback" not in captured.err
    assert len(captured.err.strip().splitlines()) == 1
    assert "keyword" in captured.err


def test_human_mode_success(capsys):
    code = cli.main([*FINTO, "info"])
    out = capsys.readouterr().out
    assert code == 0 and "GH52:1" in out and "{" not in out
    code = cli.main([*FINTO, "stato"])
    out = capsys.readouterr().out
    assert code == 0 and "Operatore: 22210" in out and "UTC" in out


def test_unexpected_error_still_gives_one_envelope(capsys, monkeypatch):
    def broken(args):
        raise RuntimeError("guasto")

    monkeypatch.setitem(cli.COMMANDS, "modelli", broken)
    code, env = run(capsys, "--json", "modelli")
    assert code == 1 and env["errore"]["codice"] == "errore_interno"


def test_human_mode_warns_when_leaving_config_mode_is_unconfirmed(capsys, monkeypatch, device):
    from tlk.session import DeviceSession, WriteReport

    def fake_write(self, changes, specs):
        return WriteReport(
            backup=Path("/tmp/b.cfg"),
            written={13050: "40"},
            verified={13050: True},
            error="L'uscita dalla modalità configurazione non è stata confermata",
        )

    monkeypatch.setattr(DeviceSession, "write_config", fake_write)
    code = cli.main([*FINTO, "scrivi", "13050=40", "--conferma"])
    out = capsys.readouterr().out
    assert code == 0 and "Attenzione" in out and "non è stata confermata" in out


def test_keyboard_interrupt_is_a_clean_exit(capsys, monkeypatch):
    from tlk.session import DeviceSession

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(DeviceSession, "info", interrupted)
    code, env = run(capsys, *FINTO, "--json", "info")
    assert code == 130 and env["errore"]["codice"] == "interrotto"


def test_without_subcommand_and_without_tui(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_load_tui", lambda: None)
    code = cli.main([])
    assert code == 2
    assert "interfaccia" in capsys.readouterr().err


def test_python_dash_m_entry_point():
    import importlib.util

    assert importlib.util.find_spec("tlk.__main__") is not None


# --- fix round 1 --------------------------------------------------------------------


def test_json_without_subcommand_never_starts_the_tui(capsys, monkeypatch):
    def tui_started():
        raise AssertionError("the TUI must not start with --json")

    monkeypatch.setattr(cli, "_load_tui", tui_started)
    code, env = run(capsys, "--json")
    assert code == 2 and "sottocomando" in env["errore"]["messaggio"]


def test_avvisi_reach_the_json(capsys, tmp_path):
    path = write_profile(tmp_path, "modello: GH5200\nparametri:\n  - {id: 13050, valore: 40}\n")
    code, env = run(capsys, *FINTO, "--json", "confronta", str(path))
    assert code == 0
    assert any("Non posso verificare" in a for a in env["dati"]["avvisi"])
    code, env = run(capsys, *FINTO, "--json", "info")
    assert env["dati"]["avvisi"] == []


def test_write_warnings_reach_the_json(capsys, monkeypatch):
    from tlk.session import DeviceSession, WriteReport

    def fake_write(self, changes, specs):
        return WriteReport(
            backup=Path("/tmp/b.cfg"),
            written={13050: "40"},
            uncertain={2004: "x"},
            verified={13050: True},
            error="L'uscita dalla modalità configurazione non è stata confermata",
        )

    monkeypatch.setattr(DeviceSession, "write_config", fake_write)
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40", "--conferma")
    assert code == 0
    assert env["dati"]["error"] and env["dati"]["uncertain"] == {"2004": "x"}
    avvisi = " ".join(env["dati"]["avvisi"])
    assert "non è stata confermata" in avvisi and "2004" in avvisi


SECRET = "segreto-apn"


def test_secrets_are_masked_unless_named(capsys, device, tmp_path):
    # ripristina of a file with another APN password: the preview never shows it.
    path = make_backup(tmp_path, f"GH5200-{IMEI_LAST4}_2026-12-02_10-00.cfg", {2003: SECRET, 802: "1234"})
    capsys.readouterr()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path))
    assert code == 0 and SECRET not in json.dumps(env)
    changes = {c["id"]: c for c in env["dati"]["modifiche"]}
    assert changes[2003]["target"] == "(riservato)" and changes[2003]["current"] == "(riservato)"
    assert changes[802]["target"] == "(riservato)"
    cli.main([*FINTO, "ripristina", str(path)])
    assert SECRET not in capsys.readouterr().out
    # confronta with the same file
    code, env = run(capsys, *FINTO, "--json", "confronta", str(path))
    assert SECRET not in json.dumps(env)
    # the written report of a real restore
    device()
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--conferma")
    assert code == 0 and SECRET not in json.dumps(env)
    assert env["dati"]["written"]["2003"] == "(riservato)"


def test_secrets_shown_when_named(capsys):
    code, env = run(capsys, *FINTO, "--json", "scrivi", f"2003={SECRET}")
    assert env["dati"]["modifiche"][0]["target"] == SECRET
    code, env = run(capsys, *FINTO, "--json", "leggi", "2003")
    assert env["dati"]["parametri"] == {"2003": "X"}
    code, env = run(capsys, *FINTO, "--json", "leggi")
    assert env["dati"]["parametri"]["2003"] == "(riservato)"
    assert env["dati"]["parametri"]["2004"] == "server.example.com"


def test_malformed_pair_does_not_echo_the_value(capsys):
    code, env = run(capsys, *FINTO, "--json", "scrivi", f"x2003={SECRET}")
    assert code == 2 and SECRET not in json.dumps(env)
    code, env = run(capsys, *FINTO, "--json", "scrivi", f"2003{SECRET}")
    assert code == 2 and SECRET not in json.dumps(env)


SERVER_COMMAND = f"[2026.12.02 10:20:00]-[CMD]\tsetparam 2003:{SECRET} received from server"
APN_LOGIN = f"[2026.12.02 10:20:01]-[NETWORK]\tattempting to activate pdp with account id: 52, login: utente, pass: {SECRET}"


def test_log_hides_server_commands_and_credentials(capsys, device):
    fake = device()
    emit_when_log_on(fake, [SERVER_COMMAND, APN_LOGIN])
    code, env = run(capsys, *FINTO, "--json", "log", "--secondi", "1")
    assert code == 0 and len(env["dati"]["eventi"]) == 2
    text = json.dumps(env, ensure_ascii=False)
    assert SECRET not in text and "utente" not in text
    assert "--grezzo" in env["dati"]["eventi"][0]["messaggio"]


def test_log_grezzo_shows_everything(capsys, device):
    fake = device()
    emit_when_log_on(fake, [SERVER_COMMAND])
    code, env = run(capsys, *FINTO, "--json", "log", "--secondi", "1", "--grezzo")
    assert SECRET in env["dati"]["eventi"][0]["grezzo"]


def test_stato_on_a_protected_device(capsys, device):
    fake = device(protected=True)
    code, env = run(capsys, *FINTO, "--json", "stato")
    assert code == 0 and env["dati"]["source"] == "fmbx"
    assert commands.CFG_CONNECT not in fake.received


def test_info_on_a_protected_device_names_what_is_possible(capsys, device):
    device(protected=True)
    cli.main([*FINTO, "info"])
    assert "stato" in capsys.readouterr().out


def test_options_cannot_be_abbreviated(capsys, device):
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "13050=40", "--conf")
    assert code == 2 and setparams(fake) == []
    code, env = run(capsys, "--fint", str(FIXTURES), "--json", "info")
    assert code == 2


def test_argument_errors_name_the_command(capsys):
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "x")
    assert code == 2 and env["comando"] == "diagnosi"


def test_diagnosi_survives_a_configuration_read_failure(capsys, device, monkeypatch):
    from tlk.errors import ResponseTimeout
    from tlk.session import DeviceSession

    def timeout(self):
        raise ResponseTimeout("Il dispositivo non ha risposto entro 30 s")

    device()
    monkeypatch.setattr(DeviceSession, "read_config", timeout)
    code, env = run(capsys, *FINTO, "--json", "diagnosi", "--secondi", "0")
    assert code == 0 and env["dati"]["configurazione_letta"] is False
    assert any("configurazione" in a for a in env["dati"]["avvisi"])


def test_ripristina_without_device_imei(capsys, monkeypatch, tmp_path):
    import dataclasses

    from tlk.session import DeviceSession

    path = make_backup(tmp_path, f"GH5200-{IMEI_LAST4}_2026-12-02_10-00.cfg", {13050: "40"})
    capsys.readouterr()
    real_info = DeviceSession.info
    monkeypatch.setattr(
        DeviceSession, "info", lambda self: dataclasses.replace(real_info(self), imei=None)
    )
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path))
    assert code == 2 and env["errore"]["codice"] == "input_mancante"
    assert "IMEI" in env["errore"]["messaggio"]


def test_secrets_are_masked_in_a_failed_write_report(capsys, device, tmp_path):
    path = make_backup(tmp_path, f"GH5200-{IMEI_LAST4}_2026-12-02_10-00.cfg", {2003: SECRET})
    capsys.readouterr()
    device(ignore_writes=True)
    code, env = run(capsys, *FINTO, "--json", "ripristina", str(path), "--conferma")
    assert code == 31 and SECRET not in json.dumps(env)
    assert env["dati"]["written"]["2003"] == "(riservato)"


def test_scrivi_a_decimal_equal_to_the_device_value_is_no_change(capsys, device):
    seed_table({124: ParamSpec(id=124, label_en="Ratio", ptype="float", min=0, max=10)})
    fake = device()
    code, env = run(capsys, *FINTO, "--json", "scrivi", "124=0.7")
    assert code == 0 and env["dati"]["modifiche"] == []
    code, env = run(capsys, *FINTO, "--json", "scrivi", "124=0.7", "--conferma")
    assert code == 0 and env["dati"]["written"] == {}
    assert setparams(fake) == []


def test_confronta_compares_decimals_as_numbers(capsys, device, tmp_path):
    seed_table({124: ParamSpec(id=124, label_en="Ratio", ptype="float", min=0, max=10)})
    device()
    profile = tmp_path / "p.yaml"
    profile.write_text('modello: GH52:1\nparametri:\n  - {id: 124, valore: "0.7"}\n', encoding="utf-8")
    code, env = run(capsys, *FINTO, "--json", "confronta", str(profile))
    assert code == 0
    assert env["dati"]["modifiche"] == [] and env["dati"]["uguali"] == 1


def test_sms_login_and_password_are_secrets(capsys, device, tmp_path):
    code, env = run(capsys, *FINTO, "--json", "leggi")
    assert env["dati"]["parametri"]["3003"] == "(riservato)"
    assert env["dati"]["parametri"]["3004"] == "(riservato)"
    code, env = run(capsys, *FINTO, "--json", "leggi", "3003", "3004")
    assert env["dati"]["parametri"] == {"3003": "X", "3004": "X"}
    device()
    profile = tmp_path / "sms.yaml"
    profile.write_text(
        'modello: GH52:1\nparametri:\n  - {id: 3003, valore: "smsuser"}\n  - {id: 3004, valore: "smspass"}\n',
        encoding="utf-8",
    )
    code, env = run(capsys, *FINTO, "--json", "confronta", str(profile))
    assert code == 0
    text = json.dumps(env)
    assert "smsuser" not in text and "smspass" not in text
    assert {c["target"] for c in env["dati"]["modifiche"]} == {"(riservato)"}


def test_leggi_never_shows_the_keyword(capsys, device):
    fake = device()
    getcfg = fake._replies[commands.CFG_GETCFG]
    # In place of 138: the count at the end of the reply stays right.
    fake._replies[commands.CFG_GETCFG] = getcfg.replace(b"\r138:2\r", b"\r10:parolachiave\r", 1)
    code, env = run(capsys, *FINTO, "--json", "leggi")
    assert code == 0
    assert "10" not in env["dati"]["parametri"] and "parolachiave" not in json.dumps(env)
    code, env = run(capsys, *FINTO, "--json", "leggi", "10")
    assert code == 2 and env["errore"]["codice"] == "input_mancante"
    assert "parolachiave" not in json.dumps(env)


def test_version_prints_the_installed_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"tlk {importlib.metadata.version('tlk')}"
