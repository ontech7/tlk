"""Tasks screen: server, profiles, backup and restore, diagnosis.

Same rules as test_tui_shell: no test opens a real serial port, the app gets a
session factory over a ``FakeDevice``. Server presets come from a
``server.yaml`` written in the test data folder (test data only: the tool
itself knows no server).
"""

import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
import yaml
from textual.widgets import Input, OptionList, Select

from tlk import commands, fmbx
from tlk.cfgfile import CfgFile, write_cfg
from tlk.metadata.params import ParamSpec
from tlk.metadata.store import ModelKey, _save, data_dir
from tlk.transport import SerialTransport
from tlk.tui import app as tui_app
from tlk.tui import tasks as tui_tasks
from tlk.tui.app import TlkApp
from tlk.tui.connect import ConnectScreen
from tlk.tui.tasks import TasksScreen
from tlk.tui.writeflow import ConfirmScreen, DiffTable, FilePickerScreen

from test_tui_shell import (  # noqa: F401
    BUTTON_REST,
    FIXTURES,
    QUIET,
    STATUS_PAYLOADS,
    SIZE,
    Devices,
    assert_spaced,
    at_home,
    seed_model,
    wait_for,
)

PRESETS = [
    {"nome": "Server di prova", "server": "server.example.com", "porta": 5070, "protocollo": 0},
    {"nome": "Server di produzione", "server": "produzione.example.org", "porta": 5027, "protocollo": 0,
     "nota": "solo dopo il collaudo"},
]
PDP_REJECTED = (
    "[2026.12.02 10:18:22]-[NETWORK]\tERROR @ network.c(0):pdp activation failed! "
    "acc id: 52, error cause: 3105, evt_sending: enabled"
)
OPERATOR_LINE = '[2026.12.02 10:18:20]-[ATCMD]\t+COPS: 0,2,"22210",0'


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    """Data in tmp, no real device, a short diagnosis."""
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.setattr(tui_app, "find_devices", lambda: [])

    def no_real_port(self):
        raise AssertionError("a test tried to open a real serial port")

    monkeypatch.setattr(SerialTransport, "open", no_real_port)
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 1.5)


def write_presets(presets=PRESETS) -> None:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "server.yaml").write_text(yaml.safe_dump(presets, allow_unicode=True), encoding="utf-8")


def text_of(widget) -> str:
    content = widget.content
    return content.plain if hasattr(content, "plain") else str(content)


def setparams(fake) -> list[bytes]:
    return [data for data in fake.received if data.startswith(b":cfg_setparam")]


async def open_task(pilot, app: TlkApp, number: str, panel: str) -> None:
    """Choose a task with its number and wait until its panel is idle."""
    await pilot.press(number)
    await wait_for(pilot, lambda: app.screen.query(panel), what=f"panel {panel}")
    await idle(pilot, app)


async def idle(pilot, app: TlkApp, timeout: float = 10.0) -> None:
    screen = app.get_screen("compiti")
    await wait_for(pilot, lambda: screen.busy is None, timeout=timeout, what="the device job")
    await pilot.pause(0.05)


async def click(pilot, selector: str) -> None:
    await pilot.click(selector)
    await pilot.pause(BUTTON_REST)


async def confirm(pilot, app: TlkApp, kind: str = "scrittura") -> ConfirmScreen:
    """The confirmation of ``kind`` is open and armed (its confirm button usable)."""
    await wait_for(
        pilot,
        lambda: isinstance(app.screen, ConfirmScreen) and app.screen.kind == kind and app.screen.armed,
        what=f"confirmation {kind}",
    )
    screen = app.screen
    await pilot.pause(BUTTON_REST)
    return screen


def no_fmbx_in_config_mode(fake) -> bool:
    """No status frame between a :cfg_connect and its :cfg_disconnect."""
    inside = False
    for data in fake.received:
        if data == commands.CFG_CONNECT:
            inside = True
        elif data == commands.CFG_DISCONNECT:
            inside = False
        elif inside and data.startswith(fmbx.MAGIC):
            return False
    return True


def outcome_ready(app: TlkApp) -> bool:
    """The outcome is shown, no job runs and its buttons are laid out and enabled."""
    screen = app.screen
    buttons = list(screen.query("#compito-esito Button"))
    return (
        bool(screen.query("#esito-testo"))
        and not getattr(screen, "busy", None)
        and bool(buttons)
        and all(not b.disabled and b.region.area and not b.has_class("-active") for b in buttons)
    )


async def outcome(pilot, app: TlkApp) -> str:
    await wait_for(pilot, lambda: outcome_ready(app), timeout=15, what="outcome ready for a click")
    return text_of(app.screen.query_one("#esito-testo"))


async def click_row(pilot, table: DiffTable, pid: int) -> None:
    index = next(i for i, row in enumerate(table.diff_rows) if row.id == pid)
    # Laid out down to that row before clicking it.
    await wait_for(pilot, lambda: table.region.height > 1 + index, what="table laid out")
    await pilot.pause(0.05)
    await pilot.click(table, offset=(1, 1 + index))  # the header is the first line
    await pilot.pause()


# --- 1: collega a un server -------------------------------------------------------------


async def test_server_form_is_filled_from_the_device_and_secrets_stay_hidden():
    seed_model()
    write_presets()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        screen = app.screen
        assert screen.query_one("#campo-server", Input).value == "server.example.com"
        assert screen.query_one("#campo-porta", Input).value == "5070"
        assert screen.query_one("#campo-protocollo", Select).value == "0"
        assert screen.query_one("#campo-password", Input).password
        assert screen.query_one("#preset-1") and screen.query_one("#preset-2")


async def test_server_task_port_out_of_range_shows_the_error_and_writes_nothing():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.focus()
        porta.value = ""
        await pilot.press(*"70000")
        await pilot.pause()
        assert "65535" in text_of(app.screen.query_one("#errore-porta"))
        await click(pilot, "#scrivi")
        assert isinstance(app.screen, TasksScreen)
        assert not setparams(devices.fake)


async def test_typing_in_the_form_does_not_trigger_the_screen_keys():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        apn = app.screen.query_one("#campo-apn", Input)
        apn.focus()
        apn.value = ""
        await pilot.press(*"web.omnitel.it", *"1592lq")
        await pilot.pause()
        assert isinstance(app.screen, TasksScreen) and app.screen.query("#compito-server")
        assert apn.value == "web.omnitel.it1592lq"


async def test_preset_button_and_confirm_write_server_and_port_and_show_them_verified():
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        devices.fake.params.update({2004: "altro.example.org", 2005: "5027"})
        await open_task(pilot, app, "1", "#compito-server")
        assert app.screen.query_one("#campo-server", Input).value == "altro.example.org"
        await click(pilot, "#preset-1")
        assert app.screen.query_one("#campo-server", Input).value == "server.example.com"
        assert app.screen.query_one("#campo-porta", Input).value == "5070"
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert "server.example.com" in dialog.plain and "5070" in dialog.plain
        assert "2001" not in dialog.plain  # only the changed fields
        await click(pilot, "#conferma-si")
        text = await outcome(pilot, app)
        assert "Scrittura riuscita" in text
        assert "2004" in text and "2005" in text and "riletto uguale" in text
        assert "backup" in text.lower()
    assert setparams(devices.fake) == [b":cfg_setparam:2004:server.example.com;2005:5070\r"]


async def test_password_is_never_shown_in_the_confirmation_nor_in_the_outcome():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        app.screen.query_one("#campo-password", Input).value = "segreto123"
        await pilot.pause()
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert "segreto123" not in dialog.plain and "(riservato)" in dialog.plain
        await click(pilot, "#conferma-si")
        text = await outcome(pilot, app)
        assert "segreto123" not in text and "(riservato)" in text
    assert devices.fake.params[2003] == "segreto123"


async def test_without_server_file_a_hint_says_where_to_put_it():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        assert not app.screen.query("#preset-1")
        assert "server.yaml" in text_of(app.screen.query_one("#preset-suggerimento"))


async def test_an_invalid_server_file_is_explained_and_the_form_still_works():
    seed_model()
    write_presets([{"nome": "Rotto", "porta": "non un numero"}])
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        assert not app.screen.query("#preset-1")
        assert "server.yaml" in text_of(app.screen.query_one("#preset-avviso"))
        assert not app.screen.query_one("#campo-server", Input).disabled


async def test_vodafone_operator_gets_the_2g_apn_hint():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await wait_for(pilot, lambda: app.bar_state.status is not None, what="status")
        await open_task(pilot, app, "1", "#compito-server")
        note = text_of(app.screen.query_one("#nota-apn"))
        assert "web.omnitel.it" in note and "3105" in note


async def test_a_readback_mismatch_offers_to_restore_the_backup_just_made():
    seed_model()
    write_presets()
    devices = Devices(ignore_writes=True)
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        await click(pilot, "#preset-2")
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        text = await outcome(pilot, app)
        assert "rilettura non coincide" in text and "riletto diverso" in text
        await click(pilot, "#ripristina-backup")
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        await idle(pilot, app)
        # The device never changed: the backup equals it.
        assert "Nessuna differenza" in text_of(app.screen.query_one("#ripristino-riepilogo"))


def record_toasts(app: TlkApp) -> list[str]:
    """Every notification the app raises (``app._notifications`` drops them after 5 s)."""
    raised: list[str] = []
    notify = app.notify

    def recording(message, *args, **kwargs):
        raised.append(str(message))
        return notify(message, *args, **kwargs)

    app.notify = recording
    return raised


def write_trace(app: TlkApp, devices: Devices, toasts: list[str]) -> str:
    """What a write that did not get through left behind, for the failure message."""
    screen = app.get_screen("compiti")
    notices = [text_of(widget) for widget in screen.query("#avviso-compito")]
    sent = [data for fake in devices.made for data in fake.received if not data.startswith(fmbx.MAGIC)]
    return (
        f"stack={app.screen_stack} panel={screen.panel} busy={screen.busy} "
        f"notice={notices} toasts={toasts} devices={len(devices.made)} sent={sent}"
    )


async def until_traced(pilot, condition, trace, timeout: float = 5.0, what: str = "condition") -> None:
    """``wait_for``, and on a timeout the trace says where the flow stopped."""
    try:
        await wait_for(pilot, condition, timeout=timeout, what=what)
    except AssertionError as exc:
        raise AssertionError(f"{exc}: {trace()}") from None


async def test_a_pulled_cable_during_the_write_keeps_the_outcome_with_the_backup():
    seed_model()
    write_presets()
    devices = Devices(disconnect_after=":cfg_setparam")
    app = TlkApp(devices, status_interval=0.3)
    toasts = record_toasts(app)

    def trace() -> str:
        return write_trace(app, devices, toasts)

    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        await click(pilot, "#preset-2")
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        await until_traced(
            pilot, lambda: any(setparams(fake) for fake in devices.made), trace, what="the setparam"
        )
        await idle(pilot, app, timeout=20)
        screen = app.get_screen("compiti")
        await until_traced(pilot, lambda: screen.query("#esito-testo"), trace, what="outcome kept")
        text = text_of(screen.query_one("#esito-testo"))
        assert "Scrittura interrotta" in text and "backup" in text.lower()
        assert any("backup" in str(n.message).lower() for n in app._notifications)


# --- 2 and 3: profili ---------------------------------------------------------------------


def write_profile(name: str = "profilo.yaml", model: str = "GH5200") -> Path:
    folder = data_dir() / "profili"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(
        yaml.safe_dump(
            {"modello": model, "nome": "Profilo di prova",
             "parametri": [{"id": 102, "valore": 3}, {"id": 13050, "valore": 40}, {"id": 2004, "valore": "server.example.com"}]}
        ),
        encoding="utf-8",
    )
    return path


async def choose_file(pilot, app: TlkApp, button: str, path: Path) -> None:
    await click(pilot, button)
    await wait_for(pilot, lambda: isinstance(app.screen, FilePickerScreen), what="file picker")
    app.screen.query_one("#file-percorso", Input).value = str(path)
    await click(pilot, "#file-apri")
    await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back from the picker")
    await idle(pilot, app)


async def test_apply_profile_unticked_row_is_not_written():
    seed_model()
    path = write_profile()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "2", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", path)
        table = app.screen.query_one("#differenze", DiffTable)
        assert [row.id for row in table.diff_rows] == [102, 13050]  # 2004 is already equal
        await click_row(pilot, table, 13050)
        assert [row.id for row in table.selected()] == [102]
        await wait_for(pilot, lambda: "1 parametro" in str(app.screen.query_one("#scrivi").label),
                       what="write button count")
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert "13050" not in dialog.plain
        await click(pilot, "#conferma-si")
        assert "Scrittura riuscita" in await outcome(pilot, app)
    assert setparams(devices.fake) == [b":cfg_setparam:102:3\r"]


async def test_compare_profile_shows_the_table_without_a_write_button():
    seed_model()
    path = write_profile()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "3", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", path)
        assert len(app.screen.query_one("#differenze", DiffTable).diff_rows) == 2
        assert not app.screen.query("#scrivi")
    assert not setparams(devices.fake)


async def test_profile_for_another_model_is_refused():
    seed_model()
    path = write_profile(model="FMB920")
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "2", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", path)
        assert "FMB920" in text_of(app.screen.query_one("#avviso-compito"))
        assert not app.screen.query("#differenze")


# --- 4: backup e ripristino ---------------------------------------------------------------


async def test_save_backup_writes_a_cfg_in_the_data_folder():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "4", "#compito-backup")
        await click(pilot, "#salva-backup")
        await idle(pilot, app)
        files = list((data_dir() / "backup").glob("*.cfg"))
        assert len(files) == 1 and "0001" in files[0].name
        assert files[0].name in text_of(app.screen.query_one("#backup-esito"))


def other_device_backup() -> Path:
    path = data_dir() / "altrove" / f"GH5200-9999_{datetime(2026, 12, 1, 10, 0):%Y-%m-%d_%H-%M}.cfg"
    write_cfg(
        path,
        CfgFile(
            header={"ConfigurationVersion": "7.0.47", "HwVersion": "GH52_1"},
            params={13050: "40", 2001: "altro.apn", 2003: "altrapassword", 802: "1234", 10: "chiave"},
        ),
    )
    return path


async def test_restore_from_another_imei_asks_a_second_confirmation_and_skips_sim_ids():
    seed_model()
    path = other_device_backup()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "4", "#compito-backup")
        await choose_file(pilot, app, "#ripristina-da-file", path)
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        await idle(pilot, app)
        table = app.screen.query_one("#differenze", DiffTable)
        assert [row.id for row in table.diff_rows] == [13050]
        summary = text_of(app.screen.query_one("#ripristino-riepilogo"))
        assert "9999" in summary and "2001" in summary  # the IMEI and the skipped ids
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        second = await confirm(pilot, app, kind="imei")
        assert "9999" in second.plain
        await click(pilot, "#conferma-si")
        assert "Scrittura riuscita" in await outcome(pilot, app)
    sent = b"".join(setparams(devices.fake))
    assert sent == b":cfg_setparam:13050:40\r"


async def test_restore_from_another_imei_declined_writes_nothing():
    seed_model()
    path = other_device_backup()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "4", "#compito-backup")
        await choose_file(pilot, app, "#ripristina-da-file", path)
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        await idle(pilot, app)
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        await confirm(pilot, app, kind="imei")
        await click(pilot, "#conferma-no")
        await pilot.pause(0.3)
        assert isinstance(app.screen, TasksScreen) and app.screen.query("#compito-ripristino")
    assert not setparams(devices.fake)


# --- 5: perché non si collega? --------------------------------------------------------------


async def test_diagnosis_with_pdp_3105_shows_the_apn_problem():
    seed_model()
    devices = Devices(status_payloads=None)  # status from the log: gprs 0 after the rejection
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        # The first FMBX request times out: wait for it, it holds the log.
        await wait_for(pilot, lambda: app.bar_state.status is not None, timeout=8, what="status")
        await pilot.press("5")
        await wait_for(pilot, lambda: app.screen.query("#diagnosi-avanzamento"), what="progress bar")
        fake = devices.fake
        await wait_for(pilot, lambda: commands.LOG_ON in fake.received and fake.log_enabled, what="log on")
        fake.emit_log([OPERATOR_LINE, PDP_REJECTED])
        await idle(pilot, app, timeout=15)
        text = text_of(app.screen.query_one("#diagnosi-risultati"))
        assert "PROBLEMA" in text and "APN" in text and "3105" in text
        assert "web.omnitel.it" in text
        assert "pdp activation failed" not in text  # translated, never the raw line
        await wait_for(pilot, lambda: not fake.log_enabled, what="device log off again")


async def test_diagnosis_can_be_interrupted(monkeypatch):
    seed_model()
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 30)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("5")
        await wait_for(pilot, lambda: app.screen.query("#interrompi-diagnosi"), what="stop button")
        await wait_for(pilot, lambda: commands.LOG_ON in devices.fake.received, what="log on")
        await click(pilot, "#interrompi-diagnosi")
        await idle(pilot, app, timeout=5)
        assert "interrotta" in text_of(app.screen.query_one("#diagnosi-risultati")).lower()
        await wait_for(pilot, lambda: not devices.fake.log_enabled, what="device log off again")
        assert not any(data == commands.CFG_CONNECT for data in devices.fake.received)


# --- navigation ---------------------------------------------------------------------------


async def test_menu_is_locked_while_a_device_job_runs_and_escape_closes_the_task(monkeypatch):
    seed_model()
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 30)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("5")
        await wait_for(pilot, lambda: app.screen.busy is not None, what="job running")
        # Started from the panel's own on_mount: its buttons are disabled too.
        assert app.screen.query_one("#ripeti-diagnosi").disabled
        assert not app.screen.query_one("#interrompi-diagnosi").disabled
        await pilot.press("1")
        await pilot.pause()
        assert app.screen.query("#compito-diagnosi") and not app.screen.query("#compito-server")
        await click(pilot, "#interrompi-diagnosi")
        await idle(pilot, app)
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.screen.query("#compito-diagnosi"), what="task closed")
        assert isinstance(app.screen, TasksScreen) and app.screen.query("#compiti-benvenuto")


async def test_a_pulled_cable_during_the_diagnosis_frees_the_tasks_at_once(monkeypatch):
    seed_model()
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 60)
    devices = Devices(disconnect_after=".log:1")  # pulled when the diagnosis turns the log on
    app = TlkApp(devices, status_interval=0.3)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("5")
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "perso",
            what="connection lost",
        )
        tasks = app.get_screen("compiti")
        await wait_for(pilot, lambda: tasks.busy is None, timeout=5, what="diagnosis given up")
        assert not tasks.query("#compito-diagnosi")  # no timer left ticking for the old device
        devices.kwargs.pop("disconnect_after")
        retry = app.screen.query_one("#riprova")
        await wait_for(pilot, lambda: retry.display and retry.region.height > 0, what="retry button")
        await pilot.pause(BUTTON_REST)
        await pilot.click("#riprova")
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        assert app.screen.query_one("#campo-porta", Input).value == "5070"


async def test_quitting_during_the_diagnosis_closes_cleanly(monkeypatch):
    seed_model()
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 60)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("5")
        await wait_for(pilot, lambda: commands.LOG_ON in devices.fake.received, what="log on")
        started = time.monotonic()
        await pilot.press("q")
    assert time.monotonic() - started < 10
    assert not devices.fake._is_open


# --- fix round 1: double clicks, gates, spacing ------------------------------------------------


async def ready_server_write(pilot, app: TlkApp, devices) -> None:
    """Task 1 with a preset that changes the server: «Scrivi» is ready to be clicked."""
    devices.fake.params.update({2004: "altro.example.org"})
    await open_task(pilot, app, "1", "#compito-server")
    await click(pilot, "#preset-1")
    app.screen.query_one("#scrivi").scroll_visible(animate=False)
    await pilot.pause(0.2)


@pytest.mark.parametrize("size", [(200, 64), (200, 66), (120, 36)])
async def test_a_double_click_on_write_never_confirms(size):
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await ready_server_write(pilot, app, devices)
        await pilot.double_click("#scrivi")
        await pilot.pause(1.0)
        assert not setparams(devices.fake)
        assert sum(isinstance(s, ConfirmScreen) for s in app.screen_stack) == 1


@pytest.mark.parametrize("size", [(200, 64), (120, 36)])
async def test_two_quick_clicks_on_the_same_spot_never_confirm(size):
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await ready_server_write(pilot, app, devices)
        spot = app.screen.query_one("#scrivi").region
        await pilot.click("#scrivi")
        await pilot.pause(0.15)
        await pilot.click(offset=(spot.x + 2, spot.y + 1))
        await pilot.pause(1.0)
        await idle(pilot, app)
    assert not setparams(devices.fake)


@pytest.mark.parametrize("size", [(120, 36), (200, 64)])
async def test_a_quick_second_click_never_passes_the_imei_confirmation(size):
    seed_model()
    path = other_device_backup()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "4", "#compito-backup")
        await choose_file(pilot, app, "#ripristina-da-file", path)
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        await idle(pilot, app)
        await click(pilot, "#scrivi")
        first = await confirm(pilot, app)
        spot = first.query_one("#conferma-si").region
        await pilot.click("#conferma-si")
        await pilot.pause(0.15)
        imei = app.screen
        assert isinstance(imei, ConfirmScreen) and imei.kind == "imei"
        assert imei.query_one("#conferma-si").region != spot  # visibly elsewhere
        await pilot.click(offset=(spot.x + 2, spot.y + 1))
        await pilot.pause(1.0)
        await idle(pilot, app)
    assert not setparams(devices.fake)


async def test_w_pressed_twice_opens_one_confirmation():
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await ready_server_write(pilot, app, devices)
        app.screen.query_one("#scrivi").focus()
        await pilot.press("w", "w")
        await pilot.pause(0.3)
        assert sum(isinstance(s, ConfirmScreen) for s in app.screen_stack) == 1


async def test_no_status_request_while_a_task_is_in_config_mode():
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=0.05)  # the status would be asked all the time
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await ready_server_write(pilot, app, devices)
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        assert "Scrittura riuscita" in await outcome(pilot, app)
        assert any(data.startswith(fmbx.MAGIC) for data in devices.fake.received)
    assert no_fmbx_in_config_mode(devices.fake)


async def test_log_and_expert_wait_while_a_task_holds_the_device(monkeypatch):
    seed_model()
    monkeypatch.setattr(tui_tasks, "DIAGNOSIS_SECONDS", 30)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("5")
        await wait_for(pilot, lambda: app.screen.busy is not None, what="job running")
        await click(pilot, "#tasto-log")
        await click(pilot, "#tasto-esperto")
        await pilot.press("l")
        await pilot.pause(0.2)
        assert isinstance(app.screen, TasksScreen)
        await click(pilot, "#interrompi-diagnosi")
        await idle(pilot, app)


async def test_escape_in_a_field_goes_to_the_menu_and_leaving_with_edits_asks():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.focus()
        porta.value = "5027"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query("#compito-server") and app.focused.id == "compiti-elenco"
        await pilot.press("escape")
        leave = await confirm(pilot, app, kind="abbandona")
        assert "non sono ancora stati scritti" in leave.plain
        await click(pilot, "#conferma-no")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back to the task")
        assert app.screen.query("#compito-server")
        await pilot.press("escape")
        await confirm(pilot, app, kind="abbandona")
        await click(pilot, "#conferma-si")
        await wait_for(pilot, lambda: app.screen.query("#compiti-benvenuto"), what="task closed")


async def test_left_from_a_panel_goes_back_to_the_menu_but_not_out_of_a_field():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.focus()
        await pilot.press("left")
        await pilot.pause()
        assert app.focused is porta  # the field keeps its arrow
        app.screen.query_one("#rileggi").focus()
        await pilot.pause()
        await pilot.press("left")
        await wait_for(pilot, lambda: app.focused.id == "compiti-elenco", what="menu focused")
        assert app.screen.query("#compito-server")  # the task stays open


async def test_the_apn_hint_disappears_when_the_apn_is_already_right():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await wait_for(pilot, lambda: app.bar_state.status is not None, what="status")
        devices.fake.params[2001] = "web.omnitel.it"
        await open_task(pilot, app, "1", "#compito-server")
        assert not app.screen.query_one("#apn-suggerimenti").display
        assert "già corretto" in text_of(app.screen.query_one("#nota-apn"))
        app.screen.query_one("#campo-apn", Input).value = "mobile.vodafone.it"
        await pilot.pause()
        assert app.screen.query_one("#apn-suggerimenti").display


def seed_port_metadata() -> None:
    spec = ParamSpec(id=2005, label_en="Port", ptype="int", min=0, max=65535)
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), {2005: spec})


async def test_the_confirmation_shows_the_value_that_will_be_written():
    seed_port_metadata()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.value = "05070"  # the device has 5070: the same once normalized
        await click(pilot, "#scrivi")
        assert isinstance(app.screen, TasksScreen)
        assert "Nessuna modifica" in text_of(app.screen.query_one("#avviso-compito"))
        porta.value = "05027"
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert "5070 → 5027" in dialog.plain and "05027" not in dialog.plain


@pytest.mark.parametrize(
    ("presets", "expected"),
    [
        ([], "vuoto"),
        ([{"nome": "A", "server": "a.example.org", "porta": "5027", "protocollo": 0}], "senza virgolette"),
        ([{"nome": "A", "server": "a.example.org", "porta": 5027, "protocollo": True}], "0 (TCP) o 1 (UDP)"),
        ([{"nome": "A", "server": "a.example.org", "porta": 5027, "protocollo": 0.0}], "0 (TCP) o 1 (UDP)"),
    ],
)
def test_server_file_problems_are_explained(presets, expected):
    write_presets(presets)
    found, problem = tui_tasks.load_presets()
    assert found == [] and expected in problem


async def test_a_changed_secret_says_it_differs_without_showing_it():
    seed_model()
    path = data_dir() / "backup" / "GH5200-0001_2026-12-01_10-00.cfg"  # this device's backup
    write_cfg(
        path,
        CfgFile(header={"HwVersion": "GH52_1"}, params={2003: "altrapassword", 13050: "40"}),
    )
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await app.get_screen("compiti").start_restore(path)
        await wait_for(pilot, lambda: app.screen.query("#differenze"), what="differences")
        await idle(pilot, app)
        table = app.screen.query_one("#differenze", DiffTable)
        secret = next(row for row in table.diff_rows if row.id == 2003)
        assert secret.current == "(riservato)" and secret.target == "(riservato, diverso)"
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert "(riservato, diverso)" in dialog.plain and "altrapassword" not in dialog.plain


@pytest.mark.parametrize("size", [(120, 36), (160, 50)])
async def test_task_screens_and_dialogs_keep_widgets_apart(size):
    seed_model()
    write_presets()
    profile = write_profile()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        assert_spaced(app.screen)
        devices.fake.params.update({2004: "altro.example.org"})
        await open_task(pilot, app, "1", "#compito-server")
        assert_spaced(app.screen)
        await click(pilot, "#preset-1")
        app.screen.query_one("#scrivi").scroll_visible(animate=False)
        await pilot.pause(0.2)
        assert_spaced(app.screen)
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        assert_spaced(app.screen)
        await click(pilot, "#conferma-si")
        await outcome(pilot, app)
        assert_spaced(app.screen)
        await pilot.press("escape")
        await open_task(pilot, app, "4", "#compito-backup")
        assert_spaced(app.screen)
        await click(pilot, "#ripristina-da-file")
        await wait_for(pilot, lambda: isinstance(app.screen, FilePickerScreen), what="file picker")
        await pilot.pause(0.3)
        assert_spaced(app.screen)
        await click(pilot, "#file-annulla")
        await open_task(pilot, app, "2", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", profile)
        assert_spaced(app.screen)
        await pilot.press("escape")
        await pilot.pause(0.2)
        await click(pilot, "#tasto-indietro")  # the menu has the focus: Esc from the chip
        await pilot.press("5")
        await wait_for(pilot, lambda: app.screen.query("#diagnosi-avanzamento"), what="diagnosis")
        assert_spaced(app.screen)
        await idle(pilot, app)
        assert_spaced(app.screen)


async def test_the_imei_dialog_keeps_widgets_apart():
    seed_model()
    path = other_device_backup()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=(120, 36)) as pilot:
        await at_home(pilot, app)
        await app.get_screen("compiti").start_restore(path)
        await wait_for(pilot, lambda: app.screen.query("#differenze"), what="differences")
        await idle(pilot, app)
        assert_spaced(app.screen)
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        await confirm(pilot, app, kind="imei")
        assert_spaced(app.screen)


async def test_the_confirmation_ignores_its_button_until_armed():
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await ready_server_write(pilot, app, devices)
        await pilot.click("#scrivi")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen), what="confirmation")
        dialog = app.screen
        assert not dialog.armed and dialog.query_one("#conferma-si").disabled
        await pilot.click("#conferma-si")  # too early: ignored
        await pilot.press("enter")  # the focus is on «Annulla»: closes, writes nothing
        await pilot.pause(0.3)
        assert not setparams(devices.fake)
        assert isinstance(app.screen, TasksScreen)
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        assert "Scrittura riuscita" in await outcome(pilot, app)


# --- fix round 2 ----------------------------------------------------------------------------


def restore_backup() -> Path:
    """A backup of this device (same model, no IMEI warning) that differs from it."""
    path = data_dir() / "backup" / f"GH5200_{datetime(2026, 12, 2, 9, 0):%Y-%m-%d_%H-%M}.cfg"
    write_cfg(path, CfgFile(header={"HwVersion": "GH52_1"}, params={13050: "40", 102: "3"}))
    return path


async def open_write_flow(pilot, app: TlkApp, devices, flow: str) -> None:
    """The panel of ``flow`` with «Scrivi» ready to be clicked."""
    if flow == "server":
        await ready_server_write(pilot, app, devices)
    elif flow == "profilo":
        await open_task(pilot, app, "2", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", write_profile())
    else:
        await app.get_screen("compiti").start_restore(restore_backup())
        await wait_for(pilot, lambda: app.screen.query("#differenze"), what="differences")
        await idle(pilot, app)
    app.screen.query_one("#scrivi").scroll_visible(animate=False)
    await pilot.pause(0.2)


@pytest.mark.parametrize("size", [(120, 36), (140, 40), (160, 38), (160, 40), (200, 64)])
@pytest.mark.parametrize("flow", ["server", "profilo", "ripristino"])
async def test_the_armed_confirm_button_is_never_where_write_was(size, flow):
    seed_model()
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await open_write_flow(pilot, app, devices, flow)
        write = app.screen.query_one("#scrivi").region
        await click(pilot, "#scrivi")
        dialog = await confirm(pilot, app)
        assert not dialog.query_one("#conferma-si").region.overlaps(write), (size, flow)
        # A late second click on the old «Scrivi» spot (dialog armed) writes nothing.
        await pilot.click(offset=(write.x + 2, write.y + 1))
        await pilot.pause(0.3)
        assert not setparams(devices.fake)


async def test_the_menu_highlights_the_open_task():
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        menu = app.screen.query_one("#compiti-elenco", OptionList)

        def highlighted() -> str:
            return menu.get_option_at_index(menu.highlighted).id

        await open_task(pilot, app, "4", "#compito-backup")
        assert highlighted() == "compito-4"
        await open_task(pilot, app, "1", "#compito-server")
        assert highlighted() == "compito-1"
        await app.get_screen("compiti").start_restore(restore_backup())
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore")
        assert highlighted() == "compito-4"


async def test_a_value_equal_once_validated_is_not_an_edit():
    seed_model()
    seed_port_metadata()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.focus()
        porta.value = "0" + porta.value  # 05070 is still 5070
        await pilot.pause()
        await pilot.press("escape")  # from the field to the menu
        await pilot.press("escape")  # leaves without asking
        await wait_for(pilot, lambda: app.screen.query("#compiti-benvenuto"), what="task closed")
        assert not any(isinstance(s, ConfirmScreen) for s in app.screen_stack)


@pytest.mark.parametrize("size", [(120, 36), (160, 50)])
async def test_the_leave_dialog_keeps_widgets_apart(size):
    seed_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        porta = app.screen.query_one("#campo-porta", Input)
        porta.focus()
        porta.value = "5027"
        await pilot.press("escape")
        await pilot.press("escape")
        await confirm(pilot, app, kind="abbandona")
        assert_spaced(app.screen)


async def test_turning_the_log_off_waits_for_a_task_in_config_mode():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        session = app.session
        end = app.begin_device_job()  # a task holds the device (as between setparam and save)
        sent = len(devices.fake.received)
        worker = threading.Thread(target=app._log_off, args=(session,))
        worker.start()
        await pilot.pause(0.4)
        assert devices.fake.received[sent:] == []  # nothing while the task holds the device
        end()
        await wait_for(pilot, lambda: not worker.is_alive(), what="the log off")
        assert devices.fake.received[sent:]  # then its request (the router turns the log off)


@pytest.mark.parametrize("size", [(120, 36), (140, 40), (160, 38), (200, 64)])
async def test_a_late_click_on_the_first_confirm_spot_cancels_the_imei_dialog(size):
    seed_model()
    path = other_device_backup()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        await at_home(pilot, app)
        await app.get_screen("compiti").start_restore(path)
        await wait_for(pilot, lambda: app.screen.query("#differenze"), what="differences")
        await idle(pilot, app)
        await click(pilot, "#scrivi")
        first = await confirm(pilot, app)
        spot = first.query_one("#conferma-si").region
        await click(pilot, "#conferma-si")
        imei = await confirm(pilot, app, kind="imei")  # armed: only the position protects
        assert not imei.query_one("#conferma-si").region.overlaps(spot)
        assert imei.query_one("#conferma-no").region.overlaps(spot)
        await pilot.click(offset=(spot.x + 2, spot.y + 1))
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="dialog cancelled")
        await pilot.pause(0.3)
        assert not setparams(devices.fake)


# --- quitting during a write ---------------------------------------------------------------


class HeldSetparam:
    """Session factory over a FakeDevice whose setparam replies wait for ``release()``."""

    def __init__(self) -> None:
        self.made: list = []
        self.released = threading.Event()

    @property
    def fake(self):
        return self.made[-1]

    def release(self) -> None:
        self.released.set()
        fake = self.fake
        with fake._data:
            fake._buffer += fake.held
            fake.held = b""
            fake._data.notify_all()

    def __call__(self):
        from tlk.connection import open_session
        from tlk.fake import FakeDevice

        released = self.released

        class Held(FakeDevice):
            held = b""

            def _reply(self, data: bytes) -> bytes:
                reply = super()._reply(data)
                if data.startswith(b":cfg_setparam") and not released.is_set():
                    self.held += reply
                    return b""
                return reply

        fake = Held(FIXTURES, status_payloads=STATUS_PAYLOADS)
        self.made.append(fake)
        return open_session(fake)


def after_first_setparam(fake) -> list[bytes]:
    first = next(i for i, data in enumerate(fake.received) if data.startswith(b":cfg_setparam"))
    return fake.received[first:]


def inside_config_mode(sent: list[bytes]) -> list[bytes]:
    """The commands up to the first :cfg_disconnect, without the log switches."""
    end = sent.index(commands.CFG_DISCONNECT)
    return [d for d in sent[:end] if d not in (commands.LOG_OFF, commands.LOG_ON)]


async def start_server_write(pilot, app: TlkApp, devices) -> None:
    await at_home(pilot, app)
    await open_task(pilot, app, "1", "#compito-server")
    await click(pilot, "#preset-2")
    await click(pilot, "#scrivi")
    await confirm(pilot, app)
    await click(pilot, "#conferma-si")
    await wait_for(pilot, lambda: setparams(devices.fake), what="setparam sent")


async def test_quit_during_a_write_waits_for_its_end_and_tells_the_outcome():
    seed_model()
    write_presets()
    devices = HeldSetparam()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await start_server_write(pilot, app, devices)
        sent_before = len(devices.fake.received)
        await pilot.press("q")
        dialog = await confirm(pilot, app, kind="esci")
        assert "Sto scrivendo sul dispositivo: aspetta la fine" in dialog.plain
        await pilot.press("q")  # a second q opens nothing more
        await pilot.pause(0.2)
        assert sum(isinstance(s, ConfirmScreen) for s in app.screen_stack) == 1
        assert len(devices.fake.received) == sent_before  # nothing sent meanwhile
        await click(pilot, "#conferma-si")
        assert app.is_running and app.writing  # waiting, the write is not cut short
        devices.release()
        await wait_for(pilot, lambda: app._exit, timeout=10, what="the app exiting")
    fake = devices.fake
    sent = after_first_setparam(fake)
    assert inside_config_mode(sent) == [sent[0], commands.CFG_SAVE, commands.CFG_GETCFG]
    assert not fake.config_mode
    notice = app.exit_notice()
    assert notice.startswith("Scrittura completata") and "Backup della configurazione precedente" in notice
    assert app.return_code == 0


async def test_quit_during_a_write_that_fails_prints_the_report(monkeypatch, capsys):
    from tlk import session as session_module

    monkeypatch.setattr(session_module, "SETPARAM_TIMEOUT", 1.0)
    seed_model()
    write_presets()
    devices = Devices(mute_setparam=True)  # setparam never answered: the write fails
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await start_server_write(pilot, app, devices)
        await pilot.press("ctrl+c")
        await confirm(pilot, app, kind="esci")
        await click(pilot, "#conferma-si")
        await wait_for(pilot, lambda: app._exit, timeout=10, what="the app exiting")
    sent = after_first_setparam(devices.fake)
    assert inside_config_mode(sent) == [sent[0]]  # no :cfg_info:? in config mode, no save
    assert not devices.fake.config_mode
    assert app.return_code == 30
    tui_app.print_exit_notice(app)
    printed = capsys.readouterr().err
    assert "Scrittura interrotta" in printed and "2004" in printed
    assert "Backup della configurazione precedente" in printed


async def test_staying_lets_the_write_end_and_show_its_outcome():
    seed_model()
    write_presets()
    devices = HeldSetparam()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await start_server_write(pilot, app, devices)
        await pilot.press("q")
        await confirm(pilot, app, kind="esci")
        await click(pilot, "#conferma-no")
        devices.release()
        await wait_for(pilot, lambda: app.screen.query("#compito-esito"), timeout=10, what="outcome")
        assert app.is_running and app.exit_notice() is None
    assert not devices.fake.config_mode


async def test_quit_during_a_read_asks_then_leaves_config_mode():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    gate = threading.Event()

    def read(session) -> None:
        with session.config_mode():
            gate.wait(5)

    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        app.get_screen("compiti").run_job("Leggo…", read, lambda _: None)
        await wait_for(pilot, lambda: devices.fake.config_mode, what="config mode")
        mark = len(devices.fake.received)
        await pilot.press("q")
        dialog = await confirm(pilot, app, kind="esci")
        assert "Sto parlando con il dispositivo" in dialog.plain
        await click(pilot, "#conferma-si")
        await wait_for(pilot, lambda: app._exit, what="the app exiting")
    gate.set()
    sent = devices.fake.received[mark:]
    assert commands.CFG_INFO not in sent  # no log-off request in the middle of the job
    assert sent == [commands.CFG_DISCONNECT] and not devices.fake.config_mode


# --- without the model's metadata ---------------------------------------------------------


async def test_without_metadata_the_server_task_reads_but_does_not_write():
    write_presets()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "1", "#compito-server")
        assert app.screen.query_one("#campo-server", Input).value == "server.example.com"
        write = app.screen.query_one("#scrivi")
        assert write.disabled
        assert "tlk importa-configurator" in text_of(app.screen.query_one("#avviso-compito"))
        await click(pilot, "#rileggi")  # a job ends: the button stays disabled
        await idle(pilot, app)
        assert app.screen.query_one("#scrivi").disabled
        await click(pilot, "#preset-2")
        app.screen.query_one("#compito-server").action_write()  # what w does
        await pilot.pause(0.2)
        assert not isinstance(app.screen, ConfirmScreen)
    assert not setparams(devices.fake)


async def test_without_metadata_applying_a_profile_shows_the_differences_only():
    path = write_profile()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "2", "#compito-profilo")
        await choose_file(pilot, app, "#scegli-profilo", path)
        assert app.screen.query_one("#differenze", DiffTable).diff_rows
        assert app.screen.query_one("#scrivi").disabled
        summary = text_of(app.screen.query_one("#profilo-riepilogo"))
        assert "tlk importa-configurator" in summary
    assert not setparams(devices.fake)


async def test_without_metadata_backup_and_restore_stay_available():
    path = other_device_backup()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_task(pilot, app, "4", "#compito-backup")
        await choose_file(pilot, app, "#ripristina-da-file", path)
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        await idle(pilot, app)
        assert not app.screen.query_one("#scrivi").disabled
        await click(pilot, "#scrivi")
        await confirm(pilot, app)
        await click(pilot, "#conferma-si")
        await confirm(pilot, app, kind="imei")
        await click(pilot, "#conferma-si")
        assert "Scrittura riuscita" in await outcome(pilot, app)
    assert setparams(devices.fake) == [b":cfg_setparam:13050:40\r"]


async def test_closed_in_the_middle_of_a_write_the_outcome_is_still_printed(capsys):
    seed_model()
    write_presets()
    devices = Devices(mute_setparam=True)  # the write is still waiting when the app goes
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await start_server_write(pilot, app, devices)
        assert app.writing
    # The app is gone (as after a crash): closing the session cut the write short.
    tui_app.print_exit_notice(app)
    printed = capsys.readouterr().err
    assert "Scrittura interrotta" in printed and "2004" in printed
    assert "Backup della configurazione precedente" in printed
    assert app.write_exit_code() == 30
    sent = after_first_setparam(devices.fake)
    assert inside_config_mode(sent) == [sent[0]] and not devices.fake.config_mode
