"""Start-up splash: the wordmark, then one line per real check.

Same rules as test_tui_shell: no test opens a real serial port, the app gets a
session factory over a ``FakeDevice``.
"""

import threading
import time
from datetime import datetime, timedelta

import pytest

from tlk import cli
from tlk.errors import NoDevice
from tlk.metadata.store import ModelKey, _save
from tlk.session import DeviceSession
from tlk.status import DeviceStatus
from tlk.transport import SerialTransport
from tlk.tui import app as tui_app
from tlk.tui import splash as tui_splash
from tlk.tui.app import TlkApp
from tlk.tui.connect import ConnectScreen
from tlk.tui.splash import SplashScreen, link_line
from tlk.tui.tasks import TasksScreen

from test_tui_shell import QUIET, SIZE, Devices, assert_spaced, at_home, seed_model, wait_for  # noqa: F401


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    """Data in tmp, no real device, the splash fast and waiting for the user by default."""
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.delenv("TLK_MOVIMENTO_RIDOTTO", raising=False)
    monkeypatch.setattr(tui_app, "find_devices", lambda: [])

    def no_real_port(self):
        raise AssertionError("a test tried to open a real serial port")

    monkeypatch.setattr(SerialTransport, "open", no_real_port)
    monkeypatch.setattr(tui_splash, "REVEAL_SECONDS", 0.0)
    monkeypatch.setattr(tui_splash, "HOLD_SECONDS", 60.0)  # tests move on by hand


def splash_app(factory, **kwargs) -> TlkApp:
    return TlkApp(factory, animazione=True, status_interval=QUIET, **kwargs)


def on_splash(app: TlkApp) -> bool:
    return isinstance(app.screen, SplashScreen)


# --- the lines ------------------------------------------------------------------------


async def test_every_check_appears_with_its_real_value():
    seed_model()
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        splash = app.screen
        await wait_for(pilot, lambda: "collegamento" in splash.plain, what="the last check")
        text = splash.plain
        assert "porta USB" in text and "finto" in text  # the fake's port name
        assert "GH5200 · firmware 55.02.03 ok" in text
        assert "descrizioni per cfg 7.0.47 ok" in text
        assert "GPRS attivo ok · ultima risposta del server" in text
        assert "server risponde" not in text
        # Still on the splash (the hold is long here): nothing moved on by itself.
        assert on_splash(app)


async def test_without_a_metadata_table_the_parameters_line_says_ids_only():
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app) and "collegamento" in app.screen.plain, what="all checks")
        text = app.screen.plain
        assert "solo ID numerici" in text
        assert "descrizioni per cfg" not in text
        assert "GH52:1 · firmware 55.02.03 ok" in text  # no table: the hardware string


async def test_gprs_off_is_not_an_ok(monkeypatch):
    monkeypatch.setattr(DeviceSession, "status", lambda self, timeout=3.0: DeviceStatus(gprs=0, source="fmbx"))
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app) and "collegamento" in app.screen.plain, what="the last check")
        line = next(ln for ln in app.screen.plain.splitlines() if "collegamento" in ln)
        assert "GPRS non attivo" in line
        assert "ok" not in line and "server risponde" not in line


NOW = datetime(2026, 12, 2, 15, 0).astimezone()


def link(**fields) -> str:
    return link_line(DeviceStatus(source="fmbx", **fields), NOW).plain


def local(moment: datetime, fmt: str) -> str:
    return moment.strftime(fmt)


def test_the_last_server_response_is_a_time_not_a_claim():
    when = NOW - timedelta(hours=2)
    text = link(gprs=1, last_server_response=int(when.timestamp()))
    assert text.endswith(f"GPRS attivo ok · ultima risposta del server alle {local(when, '%H:%M')}")
    assert "risponde" not in text


def test_an_old_response_carries_its_date():
    when = NOW - timedelta(days=3)
    text = link(gprs=1, last_server_response=int(when.timestamp()))
    assert f"ultima risposta del server il {local(when, '%d/%m')} alle {local(when, '%H:%M')}" in text


@pytest.mark.parametrize("epoch", [0, -5, None])
def test_no_usable_response_time_adds_nothing(epoch):
    assert link(gprs=1, last_server_response=epoch).endswith("GPRS attivo ok")


@pytest.mark.parametrize("gprs", [2, 7, None, -1])
def test_gprs_other_than_0_or_1_is_unknown(gprs):
    text = link(gprs=gprs, last_server_response=int(NOW.timestamp()))
    assert text.endswith("stato non ancora letto") and "ok" not in text


async def test_unknown_status_is_never_a_claim(monkeypatch):
    monkeypatch.setattr(DeviceSession, "status", lambda self, timeout=3.0: DeviceStatus(source="log"))
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app) and "collegamento" in app.screen.plain, what="the last check")
        line = next(ln for ln in app.screen.plain.splitlines() if "collegamento" in ln)
        assert "stato non ancora letto" in line
        assert "ok" not in line and "GPRS attivo" not in line


async def test_a_status_that_never_comes_does_not_hold_the_splash(monkeypatch):
    monkeypatch.setattr(tui_app, "SPLASH_STATUS_WAIT", 0.2)

    def slow_status(self, timeout=3.0):
        time.sleep(1.0)
        return DeviceStatus(gprs=1, source="fmbx")

    monkeypatch.setattr(DeviceSession, "status", slow_status)
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app) and "collegamento" in app.screen.plain, timeout=0.9, what="the last line")
        assert "stato non ancora letto" in app.screen.plain
        await pilot.press("enter")
        await at_home(pilot, app)


# --- leaving the splash ---------------------------------------------------------------


async def test_after_the_last_check_the_tasks_screen_follows(monkeypatch):
    monkeypatch.setattr(tui_splash, "HOLD_SECONDS", 0.05)
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        assert not any(isinstance(s, SplashScreen) for s in app.screen_stack)


async def test_a_click_skips_and_the_connection_completes():
    seed_model()
    devices = Devices()
    app = splash_app(devices)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.click()  # anywhere
        await at_home(pilot, app)
        assert app.session is not None
        assert "GH5200" in app.screen.query_one("StatusBar").plain
    assert not devices.fake._is_open


@pytest.mark.parametrize("key", ["enter", "escape", "space"])
async def test_keys_skip(key):
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.press(key)
        await at_home(pilot, app)


async def test_the_skip_button_skips():
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.click("#salta")
        await at_home(pilot, app)


async def test_skipping_before_the_device_answers_shows_connect_then_the_tasks():
    release = threading.Event()
    inner = Devices()

    def slow():
        release.wait(5)
        return inner()

    app = splash_app(slow)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.press("enter")
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen), what="connect screen")
        assert app.screen.state == "cerco"  # still connecting: skipping cancels nothing
        release.set()
        await at_home(pilot, app)
    release.set()


async def test_skipping_never_cancels_and_late_lines_are_dropped():
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.press("enter")
        await at_home(pilot, app)
        await pilot.pause(0.2)  # the first status arrives: nothing breaks
        assert isinstance(app.screen, TasksScreen)


# --- switched off / errors ------------------------------------------------------------


async def test_without_animation_it_goes_straight_to_the_tasks():
    app = TlkApp(Devices(), animazione=False, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        assert not any(isinstance(s, SplashScreen) for s in app.screen_stack)
        await at_home(pilot, app)


async def test_no_device_goes_to_connect_without_waiting_for_the_animation(monkeypatch):
    monkeypatch.setattr(tui_splash, "REVEAL_SECONDS", 30.0)

    def nobody():
        raise NoDevice("nessuno")

    app = splash_app(nobody)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "nessuno", timeout=3, what="connect screen")
        assert not any(isinstance(s, SplashScreen) for s in app.screen_stack)


async def test_a_failure_after_opening_the_port_hands_over_too():
    def broken():
        session = Devices()()
        session.info = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
        return session

    app = splash_app(broken)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "errore", timeout=3, what="connect screen")
        assert not any(isinstance(s, SplashScreen) for s in app.screen_stack)
    app.close_session()


# --- the wordmark ---------------------------------------------------------------------


async def test_the_wordmark_is_drawn_in_full():
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await wait_for(pilot, lambda: app.screen.wordmark_plain == tui_splash.WORDMARK, what="wordmark revealed")


async def test_reveal_goes_left_to_right(monkeypatch):
    monkeypatch.setattr(tui_splash, "REVEAL_SECONDS", 0.5)
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        splash = app.screen
        await wait_for(pilot, lambda: 0 < len(splash.wordmark_plain.replace(" ", "").replace("\n", "")) < len(tui_splash.WORDMARK.replace(" ", "").replace("\n", "")), what="a partial reveal")
        partial = splash.wordmark_plain
        # What is shown is a left prefix of every row.
        for shown, full in zip(partial.split("\n"), tui_splash.WORDMARK.split("\n")):
            assert shown.rstrip() == full[: len(shown.rstrip())]
        await wait_for(pilot, lambda: splash.wordmark_plain == tui_splash.WORDMARK, what="the whole wordmark")


async def test_reduced_motion_shows_everything_at_once(monkeypatch):
    monkeypatch.setenv("TLK_MOVIMENTO_RIDOTTO", "1")
    monkeypatch.setattr(tui_splash, "REVEAL_SECONDS", 30.0)
    app = splash_app(Devices())
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        assert app.screen.wordmark_plain == tui_splash.WORDMARK
        assert app.screen.cursor_visible
        await wait_for(pilot, lambda: "collegamento" in app.screen.plain, what="the checks")
        await pilot.pause(0.8)  # a blinking cursor would have gone off by now
        assert app.screen.cursor_visible


# --- command line ---------------------------------------------------------------------


def test_the_flag_is_a_global_option():
    parser = cli.build_parser()
    assert parser.parse_args([]).senza_animazione is False
    assert parser.parse_args(["--senza-animazione"]).senza_animazione is True
    assert parser.parse_args(["info", "--senza-animazione"]).senza_animazione is True


def test_the_flag_reaches_the_tui(monkeypatch):
    seen = {}

    class FakeTui:
        @staticmethod
        def run(**kwargs):
            seen.update(kwargs)
            return 0

    monkeypatch.setattr(cli, "_load_tui", lambda: FakeTui)
    assert cli.main(["--senza-animazione"]) == 0
    assert seen["animazione"] is False
    assert cli.main([]) == 0
    assert seen["animazione"] is True


@pytest.mark.parametrize("env,value,expected", [("TLK_SENZA_ANIMAZIONE", "1", False), ("TLK_SENZA_ANIMAZIONE", "0", True), ("OTHER", "1", True)])
def test_the_environment_switches_it_off(monkeypatch, env, value, expected):
    monkeypatch.delenv("TLK_SENZA_ANIMAZIONE", raising=False)
    monkeypatch.setenv(env, value)
    created = {}

    class Stop(Exception):
        pass

    class Spy(TlkApp):
        def __init__(self, *args, **kwargs):
            created.update(kwargs)
            raise Stop

    monkeypatch.setattr(tui_app, "TlkApp", Spy)
    with pytest.raises(Stop):
        tui_app.run()
    assert created["animazione"] is expected
    created.clear()
    with pytest.raises(Stop):
        tui_app.run(animazione=False)
    assert created["animazione"] is False


async def test_splash_keeps_widgets_apart():
    app = splash_app(Devices())
    async with app.run_test(size=(120, 36)) as pilot:
        await wait_for(pilot, lambda: on_splash(app), what="splash")
        await pilot.pause(0.2)
        assert_spaced(app.screen)
