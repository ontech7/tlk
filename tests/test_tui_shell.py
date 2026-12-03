"""TUI shell: connection, top status bar, clickable key bar, live log.

No test opens a real serial port (a real device may be plugged in): the app
gets a session factory over a ``FakeDevice``, ``find_devices`` finds nothing
and ``SerialTransport.open`` fails if anything tries anyway.
"""

import json
import os
import stat
import time
from itertools import combinations
from pathlib import Path

import pytest
import textual
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text
from textual.css.query import NoMatches
from textual.errors import NoWidget
from textual.widgets import Button, Checkbox, DataTable, Input, OptionList, Select, Tree

from tlk import commands, fmbx
from tlk.connection import MultipleDevices, open_session
from tlk.errors import NoDevice, PortBusy
from tlk.fake import FakeDevice
from tlk.logparse import parse_line
from tlk.metadata.store import ModelKey, _save
from tlk.transport import DeviceCandidate, SerialTransport, busy_message
from tlk.tui import app as tui_app
from tlk.tui.app import KeyBar, StatusBar, TlkApp
from tlk.tui.connect import ConnectScreen
from tlk.tui.expert import ExpertScreen
from tlk.tui.logview import LogPanel, LogScreen, save_events
from tlk.tui.tasks import TasksScreen

FIXTURES = Path(__file__).parent / "fixtures"
STATUS_PAYLOADS = [bytes.fromhex(h) for h in json.loads((FIXTURES / "status_device.json").read_text())]
LOG_LINES = (FIXTURES / "log_esempio.txt").read_text(encoding="latin-1").splitlines()[1:8]
SERVER_COMMAND_LINE = "[2026.12.02 11:26:44]-[CMD]\tCommand received from server: setparam 2003:segreto123"
SIZE = (160, 50)
BUTTON_REST = 0.3  # a Button ignores clicks for 0.2 s after a press
# Only the status request made on connecting: a periodic one turns the device
# log off for a moment and lines emitted then are lost.
QUIET = 600.0


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    """Data in tmp, no real device."""
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.setattr(tui_app, "find_devices", lambda: [])

    def no_real_port(self):
        raise AssertionError("a test tried to open a real serial port")

    monkeypatch.setattr(SerialTransport, "open", no_real_port)


def seed_model() -> None:
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), {})


class Devices:
    """Session factory over fresh FakeDevices (a PortOwner is single use)."""

    def __init__(self, **kwargs):
        kwargs.setdefault("status_payloads", STATUS_PAYLOADS)
        self.kwargs = kwargs
        self.made: list[FakeDevice] = []

    @property
    def fake(self) -> FakeDevice:
        return self.made[-1]

    def __call__(self):
        fake = FakeDevice(FIXTURES, **self.kwargs)
        self.made.append(fake)
        # The real silence: a request without `until` ends after `silence` with
        # no bytes, counted from the send. With 0.05 s a reader thread starved
        # by a busy event loop read an empty reply («Risposta di info non
        # riconosciuta») and a write never started (fix round 1, flaky test).
        return open_session(fake)


async def wait_for(pilot, condition, timeout: float = 5.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        await pilot.pause(0.05)
    raise AssertionError(f"timed out waiting for {what}")


async def at_home(pilot, app: TlkApp) -> None:
    """The tasks screen is shown and laid out (its bar shows the device)."""
    await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks screen")
    await wait_for(pilot, lambda: app.screen.query(StatusBar), what="tasks screen composed")
    bar = app.screen.query_one(StatusBar)
    await wait_for(pilot, lambda: "IMEI" in bar.plain, what="device in the bar")
    await pilot.pause(0.1)


# What a user clicks or types into: never glued to one another.
INTERACTIVE = (Button, Input, Select, Checkbox, DataTable, OptionList, Tree)


def spacing_problems(screen) -> list[str]:
    """Interactive widgets that overlap or touch (less than one free cell between them).

    Only what is visible counts (the part of a widget its scroll container shows).
    Two widgets side by side need a free column between them, one above the
    other a free line.
    """
    found = []
    for widget in screen.query("*"):
        if not isinstance(widget, INTERACTIVE) or not widget.display:
            continue
        if any(isinstance(parent, INTERACTIVE) for parent in widget.ancestors):
            continue  # a part of a widget (the inside of a Select)
        try:
            region = screen.find_widget(widget).visible_region
        except (NoWidget, NoMatches):
            continue
        if region.area:
            found.append((widget, region))
    problems = []
    for (a, ra), (b, rb) in combinations(found, 2):
        rows = ra.y < rb.bottom and rb.y < ra.bottom
        cols = ra.x < rb.right and rb.x < ra.right
        name = f"{a!r} {ra} / {b!r} {rb}"
        if rows and cols:
            problems.append(f"overlap: {name}")
        elif rows and max(rb.x - ra.right, ra.x - rb.right) < 1:
            problems.append(f"no column between: {name}")
        elif cols and max(rb.y - ra.bottom, ra.y - rb.bottom) < 1:
            problems.append(f"no line between: {name}")
    return problems


def glued_runs(text: Text) -> list[str]:
    """Runs (one style each) that start with a blank and go on with a glyph.

    Some terminals draw a run from its first glyph: those blanks vanish and the
    run looks glued to the previous one ("GH5200FW", a key box touching its
    label). The first run of the line may start with blanks.
    """
    segments = [seg for seg in text.render(Console(width=10_000)) if seg.text and seg.text != "\n"]
    return [
        repr(seg.text)
        for seg in segments[1:]
        if seg.text[0] == " " and seg.text.strip(" ")
    ]


def inner_problems(screen) -> list[str]:
    """Inside a widget: a label touching its button's edge, a box touching its
    label, status bar runs that some terminals glue together."""
    problems = []
    for widget in screen.query("*"):
        if not widget.display or not widget.region.area:
            continue
        if isinstance(widget, Button) and not widget.compact:
            # Two blanks at least on each side of the label.
            if widget.region.width - cell_len(widget.label.plain) < 4:
                problems.append(f"label touches the edge: {widget!r} {widget.label.plain!r}")
        elif isinstance(widget, Checkbox):
            if "▌  " not in widget.render().plain:
                problems.append(f"box touches the label: {widget!r}")
        elif isinstance(widget, StatusBar):
            for text in (widget._left, widget._right):
                problems += [f"status bar run {run} starts with a blank" for run in glued_runs(text)]
    return problems


def assert_spaced(screen) -> None:
    problems = spacing_problems(screen) + inner_problems(screen)
    assert not problems, "\n".join(problems)


def table_text(panel: LogPanel) -> str:
    table = panel.query_one("#log-tabella")
    rows = [" | ".join(str(cell) for cell in table.get_row_at(i)) for i in range(table.row_count)]
    return "\n".join(rows)


async def open_log_with_events(pilot, app: TlkApp, fake: FakeDevice, lines: list[str]) -> LogPanel:
    await pilot.click("#tasto-log")
    await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
    # The router turns the device log on for the panel; a status request turns
    # it off for a moment, so emit only while it is on.
    await wait_for(
        pilot, lambda: commands.LOG_ON in fake.received and fake.log_enabled, what="device log on"
    )
    fake.emit_log(lines)
    panel = app.screen.query_one(LogPanel)
    await wait_for(pilot, lambda: panel.query_one("#log-tabella").row_count > 0, what="log rows")
    return panel


# --- start ------------------------------------------------------------------------


async def test_with_a_device_the_tasks_screen_opens_and_the_bar_shows_the_model():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        bar = app.screen.query_one(StatusBar)
        await wait_for(pilot, lambda: "batt 99%" in bar.plain, what="status in the bar")
        text = bar.plain
        assert "GH5200" in text
        assert "55.02.03" in text
        assert "35000…0001" in text and "350000000000001" not in text
        assert "GPRS attivo" in text and "22210" in text
        assert app.screen.query_one("#tasto-log")
    assert not devices.fake._is_open, "the port must be closed when the app exits"


async def test_without_metadata_the_bar_shows_the_hardware_string():
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        assert "GH52:1" in app.screen.query_one(StatusBar).plain


async def test_unknown_status_values_show_a_dash():
    # No FMBX and no log events: every status field is unknown.
    app = TlkApp(Devices(status_payloads=None))
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        # The status arrives (from the log fallback, after the FMBX timeout) all unknown.
        await wait_for(pilot, lambda: app.bar_state.status is not None, timeout=8, what="status")
        await pilot.pause()
        bar = app.screen.query_one(StatusBar)
        assert "batt —" in bar.plain and "GPRS —" in bar.plain and "segnale —" in bar.plain


async def test_expert_flag_opens_the_expert_screen():
    app = TlkApp(Devices(), start_expert=True, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")


# --- connection ---------------------------------------------------------------------


def test_tlk_factory_opens_the_fake_device_of_finto():
    session = tui_app.session_factory(finto=str(FIXTURES))()
    try:
        assert session.info().imei == "350000000000001"
    finally:
        session.close()
    assert not session.alive


def test_tlk_factory_without_devices_raises_no_device():
    with pytest.raises(NoDevice):
        tui_app.session_factory()()


async def test_without_devices_the_connect_screen_lists_the_checks():
    calls = []

    def factory():
        calls.append(1)
        raise NoDevice()

    app = TlkApp(factory)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "nessuno")
        text = app.screen.plain
        for check in ("cavo", "acceso", "Windows", "driver", "occupata"):
            assert check in text, check
        await pilot.click("#riprova")
        await wait_for(pilot, lambda: len(calls) == 2, what="retry")


async def test_two_devices_are_listed_and_one_can_be_picked():
    candidates = [
        DeviceCandidate("/dev/finta-a", "GH5200 A", 0x0E8D, 0x0023, 0),
        DeviceCandidate("/dev/finta-b", "GH5200 B", 0x0E8D, 0x0023, 0),
    ]
    devices = Devices()
    picked = []

    def factory():
        raise MultipleDevices(candidates)

    def for_port(port):
        picked.append(port)
        return devices()

    app = TlkApp(factory, session_for_port=for_port)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "piu")
        assert "/dev/finta-a" in app.screen.plain and "/dev/finta-b" in app.screen.plain
        await pilot.click("#dispositivo-1")
        await at_home(pilot, app)
        assert picked == ["/dev/finta-b"]


async def test_busy_port_is_explained_on_the_connect_screen():
    def factory():
        raise PortBusy(busy_message("/dev/finta"))

    app = TlkApp(factory)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "occupata")
        assert "Configurator" in app.screen.plain


async def test_lost_connection_is_shown_and_reconnect_works():
    seed_model()
    # The cable "is pulled" when the log is turned on; the second device is fine.
    devices = Devices(disconnect_after=".log:1")
    app = TlkApp(devices, status_interval=0.2)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.click("#tasto-log")
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "perso",
            what="connection lost",
        )
        assert "collegamento perso" in app.screen.query_one(StatusBar).plain
        devices.kwargs.pop("disconnect_after")
        retry = app.screen.query_one("#riprova")
        # Hidden while connecting: click only once it is laid out again.
        await wait_for(pilot, lambda: retry.display and retry.region.height > 0, what="retry button")
        await pilot.pause(BUTTON_REST)
        await pilot.click("#riprova")
        await wait_for(pilot, lambda: not isinstance(app.screen, ConnectScreen), what="reconnected")
        assert len(devices.made) == 2
        bar = app.screen.query_one(StatusBar)
        await wait_for(pilot, lambda: "collegamento perso" not in bar.plain, what="bar restored")


# --- log ------------------------------------------------------------------------------


async def test_log_button_opens_the_log_with_translated_events():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        panel = await open_log_with_events(pilot, app, devices.fake, LOG_LINES)
        await wait_for(pilot, lambda: "RETE" in table_text(panel), what="network events")
        text = table_text(panel)
        assert "La rete rifiuta la connessione dati" in text  # the hint of cause 3105
        assert "pdp activation failed" not in text.lower()  # translated, not the raw line
        assert "login: ," not in text and "pass:" not in text


async def test_log_key_l_opens_the_log_too():
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("l")
        await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")


async def test_log_filters_toggle_with_a_click():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        panel = await open_log_with_events(pilot, app, devices.fake, LOG_LINES)
        await wait_for(pilot, lambda: "RETE" in table_text(panel), what="network events")
        button = panel.query_one("#filtro-rete")
        assert button.has_class("attivo")
        await pilot.click("#filtro-rete")
        await pilot.pause(BUTTON_REST)
        assert not button.has_class("attivo")
        table = panel.query_one("#log-tabella")
        assert "RETE" not in [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
        await pilot.click("#filtro-rete")
        await pilot.pause()
        assert button.has_class("attivo") and "RETE" in table_text(panel)


async def test_server_commands_are_masked_and_the_original_line_only_on_request():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        panel = await open_log_with_events(pilot, app, devices.fake, [SERVER_COMMAND_LINE])
        assert "segreto123" not in table_text(panel)
        original = panel.query_one("#log-riga-originale")
        assert not original.display
        await pilot.click("#log-grezzo")
        await pilot.pause()
        assert original.display and "segreto123" in panel.original_text
        # New lines arrive: the original line stays open (the table stops following the tail).
        table = panel.query_one("#log-tabella")
        rows = table.row_count
        await wait_for(pilot, lambda: devices.fake.log_enabled, what="device log on")
        devices.fake.emit_log(LOG_LINES[:2])
        await wait_for(pilot, lambda: table.row_count > rows, what="more rows")
        await pilot.pause()
        assert original.display and table.cursor_row == 0
        # Another row selected: the original line is hidden again.
        table.move_cursor(row=table.row_count - 1)
        await pilot.pause()
        assert not original.display and panel.original_text == ""


async def test_pause_stops_the_table_and_resume_shows_what_arrived():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        panel = await open_log_with_events(pilot, app, devices.fake, LOG_LINES[:1])
        table = panel.query_one("#log-tabella")
        await pilot.click("#log-pausa")
        await pilot.pause(BUTTON_REST)
        assert panel.paused
        rows = table.row_count
        await wait_for(pilot, lambda: devices.fake.log_enabled, what="device log on")
        devices.fake.emit_log(LOG_LINES[1:4])
        await wait_for(pilot, lambda: len(panel.events) > 1, what="events while paused")
        assert table.row_count == rows
        await pilot.click("#log-pausa")
        await pilot.pause()
        assert table.row_count > rows


# --- log: following the tail ---------------------------------------------------------------

SMALL = (160, 24)  # a short table: a few lines are enough to scroll it


def numbered(start: int, count: int) -> list[str]:
    """Log lines whose message tells them apart («battito 17»)."""
    return [f"[2026.12.02 10:18:{i % 60:02d}]-[SLEEP]\tbattito {i}" for i in range(start, start + count)]


def row_message(table, row: int) -> str:
    return str(table.get_row_at(row)[2])


def first_visible(table) -> str:
    return row_message(table, int(table.scroll_y))


def at_bottom(table) -> bool:
    return table.scroll_y >= table.max_scroll_y - 1


async def log_with_lines(pilot, app, devices, count: int):
    """The log open with ``count`` numbered lines, all in the table."""
    panel = await open_log_with_events(pilot, app, devices.fake, numbered(0, count))
    table = panel.query_one("#log-tabella")
    await wait_for(pilot, lambda: table.row_count == count, what="all the rows")
    await wait_for(pilot, lambda: at_bottom(table) and table.max_scroll_y > 5, what="table at the bottom")
    return panel, table


async def emit_more(pilot, devices, panel, table, start: int, count: int) -> None:
    await wait_for(pilot, lambda: devices.fake.log_enabled, what="device log on")
    devices.fake.emit_log(numbered(start, count))
    await wait_for(
        pilot, lambda: panel._event_base + len(panel.events) >= start + count, what="the new events"
    )
    await pilot.pause(0.3)  # layout and scroll settle


async def test_the_log_follows_the_tail_while_the_view_is_at_the_bottom():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 60)
        await emit_more(pilot, devices, panel, table, 60, 20)
        assert table.row_count == 80
        assert at_bottom(table)
        assert table.cursor_row == 79
        assert row_message(table, 79) == "battito 79"
        assert not panel.query_one("#log-segui").display


@pytest.mark.parametrize("how", ["pageup", "wheel", "arrow-up"])
async def test_scrolled_up_the_log_stays_where_it_is_and_end_follows_again(how):
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 60)
        if how == "pageup":
            await pilot.press("pageup")
        elif how == "wheel":
            for _ in range(8):
                table.scroll_up(animate=False)
        else:
            await pilot.press("up")
        await pilot.pause(0.3)
        top, y, cursor = first_visible(table), table.scroll_y, table.cursor_row
        await emit_more(pilot, devices, panel, table, 60, 20)
        assert table.row_count == 80
        assert first_visible(table) == top and table.scroll_y == y, "the view moved"
        assert table.cursor_row == cursor, "the selected row changed"
        hint = panel.query_one("#log-in-fondo")
        bar = panel.query_one("#log-segui")
        assert bar.display and "20 nuovi eventi" in str(hint.label)
        assert "End per tornare in fondo" in str(hint.label)
        assert_spaced(app.screen)
        # End: the tail is followed again and the hint is gone.
        await pilot.press("end")
        await wait_for(pilot, lambda: at_bottom(table) and not bar.display, what="following again")
        await emit_more(pilot, devices, panel, table, 80, 5)
        assert at_bottom(table) and row_message(table, table.row_count - 1) == "battito 84"
        assert table.cursor_row == table.row_count - 1 and not bar.display


async def test_scrolling_back_to_the_bottom_or_clicking_the_hint_follows_again():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 60)
        hint = panel.query_one("#log-in-fondo")
        bar = panel.query_one("#log-segui")
        for _ in range(8):
            table.scroll_up(animate=False)
        await pilot.pause(0.3)
        await emit_more(pilot, devices, panel, table, 60, 3)
        assert bar.display and "3 nuovi eventi" in str(hint.label)
        # The wheel back to the bottom.
        table.scroll_end(animate=False)
        await wait_for(pilot, lambda: not bar.display, what="hint gone at the bottom")
        await emit_more(pilot, devices, panel, table, 63, 5)
        assert at_bottom(table) and row_message(table, table.row_count - 1) == "battito 67"
        # Up again, then a click on the hint.
        for _ in range(8):
            table.scroll_up(animate=False)
        await pilot.pause(0.3)
        await emit_more(pilot, devices, panel, table, 68, 1)
        assert bar.display and "1 nuovo evento" in str(hint.label)
        await pilot.click("#log-in-fondo")
        await wait_for(pilot, lambda: at_bottom(table) and not bar.display, what="click follows again")
        assert table.cursor_row == table.row_count - 1


async def test_the_explicit_pause_is_separate_from_the_scroll_hint():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 60)
        for _ in range(8):
            table.scroll_up(animate=False)
        await pilot.pause(0.3)
        top, y = first_visible(table), table.scroll_y
        await pilot.click("#log-pausa")
        await pilot.pause(BUTTON_REST)
        await emit_more(pilot, devices, panel, table, 60, 10)
        assert table.row_count == 60 and panel.paused
        await pilot.click("#log-pausa")
        await wait_for(pilot, lambda: table.row_count == 70, what="rows after resuming")
        await pilot.pause(0.3)
        assert first_visible(table) == top and table.scroll_y == y, "resuming moved the view"
        assert "10 nuovi eventi" in str(panel.query_one("#log-in-fondo").label)


async def test_trimming_the_table_while_scrolled_up_never_jumps_to_the_bottom(monkeypatch):
    from tlk.tui import logview

    monkeypatch.setattr(logview, "EVENTS_KEPT", 40)  # the table is rebuilt after 20 dropped events
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 40)
        # The user reads rows around «battito 25»; the cursor is on the first of them.
        table.scroll_to(y=25, animate=False)
        table.move_cursor(row=25, animate=False)
        await pilot.pause(0.3)
        assert first_visible(table) == "battito 25" and not at_bottom(table)
        await emit_more(pilot, devices, panel, table, 40, 22)  # 22 dropped: one rebuild
        assert panel._table_base >= 20, "the table was not rebuilt"
        assert first_visible(table) == "battito 25", "the anchor row left the screen"
        assert row_message(table, table.cursor_row) == "battito 25", "the selected row changed"
        assert not at_bottom(table) and panel.query_one("#log-segui").display
        # An anchor that is gone (the oldest rows were dropped): still no jump to the bottom.
        await emit_more(pilot, devices, panel, table, 62, 25)
        assert not at_bottom(table), "jumped to the bottom"
        assert panel.query_one("#log-segui").display


async def test_trimming_the_table_at_the_bottom_keeps_following(monkeypatch):
    from tlk.tui import logview

    monkeypatch.setattr(logview, "EVENTS_KEPT", 40)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 40)
        await emit_more(pilot, devices, panel, table, 40, 30)
        assert panel._table_base >= 20
        assert at_bottom(table) and row_message(table, table.row_count - 1) == "battito 69"
        assert table.cursor_row == table.row_count - 1
        assert not panel.query_one("#log-segui").display


def mixed(start: int, count: int, *, hints: bool = False) -> list[str]:
    """Numbered lines of two categories (errore / sonno); with ``hints`` every event has a hint row."""
    out = []
    for i in range(start, start + count):
        if hints:
            out.append(f"[2026.12.02 10:18:{i % 60:02d}]-[CMD]\tCommand not found! From:2 numero {i}")
        elif i % 2:
            out.append(f"[2026.12.02 10:18:{i % 60:02d}]-[NETWORK]\tERROR @ x.c(1):riga errore {i}")
        else:
            out.append(f"[2026.12.02 10:18:{i % 60:02d}]-[SLEEP]\tbattito {i}")
    return out


def record_painted_scroll(monkeypatch) -> list[float]:
    """The scroll_y of the log table at every paint of it."""
    painted: list[float] = []
    original = DataTable.render_lines

    def render_lines(self, crop):
        if self.id == "log-tabella":
            painted.append(round(self.scroll_y, 2))
        return original(self, crop)

    monkeypatch.setattr(DataTable, "render_lines", render_lines)
    return painted


async def mixed_log(pilot, app, devices, count: int, *, hints: bool = False):
    panel = await open_log_with_events(pilot, app, devices.fake, mixed(0, count, hints=hints))
    table = panel.query_one("#log-tabella")
    await wait_for(
        pilot,
        lambda: panel._event_base + len(panel.events) >= count and at_bottom(table) and table.max_scroll_y > 5,
        what="the log at the bottom",
    )
    await pilot.pause(0.3)
    return panel, table


async def test_a_filter_toggle_scrolled_up_paints_only_the_final_position(monkeypatch):
    painted = record_painted_scroll(monkeypatch)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await mixed_log(pilot, app, devices, 80)
        table.scroll_to(y=20, animate=False)
        await pilot.pause(0.3)
        top = first_visible(table)
        painted.clear()
        panel.toggle_filter("errore")  # half of the rows go
        await pilot.pause(0.5)
        assert not at_bottom(table) and table.scroll_y != 20, "the check would prove nothing"
        assert painted and set(painted) == {round(table.scroll_y, 2)}, f"intermediate frames: {painted}"
        # The anchor was a hidden event or the next visible one: the top row is at or after it.
        assert int(first_visible(table).split()[-1]) >= int(top.split()[-1])


async def test_a_trim_scrolled_up_paints_only_the_final_position(monkeypatch):
    from tlk.tui import logview

    monkeypatch.setattr(logview, "EVENTS_KEPT", 40)
    painted = record_painted_scroll(monkeypatch)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 40)
        table.scroll_to(y=25, animate=False)
        table.move_cursor(row=25, animate=False)
        await pilot.pause(0.3)
        painted.clear()
        await emit_more(pilot, devices, panel, table, 40, 22)
        assert panel._table_base >= 20, "the table was not rebuilt"
        assert first_visible(table) == "battito 25"
        # «battito 25» is row 5 once the 20 oldest events are gone: 25 before, 5 after, nothing else.
        assert table.scroll_y == 5 and painted, painted
        assert set(painted) <= {25.0, 5.0} and painted == sorted(painted, reverse=True), (
            f"intermediate frames: {painted}"
        )


async def test_resuming_from_the_pause_paints_only_the_final_position(monkeypatch):
    painted = record_painted_scroll(monkeypatch)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await log_with_lines(pilot, app, devices, 60)
        table.scroll_to(y=30, animate=False)
        await pilot.pause(0.3)
        await pilot.click("#log-pausa")
        await pilot.pause(BUTTON_REST)
        await emit_more(pilot, devices, panel, table, 60, 10)
        painted.clear()
        await pilot.click("#log-pausa")
        await wait_for(pilot, lambda: table.row_count == 70, what="rows after resuming")
        await pilot.pause(0.3)
        assert table.scroll_y == 30 and set(painted) == {30.0}, f"intermediate frames: {painted}"


async def test_two_rebuilds_in_a_row_keep_the_anchor():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await mixed_log(pilot, app, devices, 80)
        table.scroll_to(y=20, animate=False)
        table.move_cursor(row=20, animate=False)
        await pilot.pause(0.3)
        top, y = first_visible(table), table.scroll_y
        panel.toggle_filter("errore")
        panel.toggle_filter("errore")  # hidden, then shown again: the same rows as at first
        await pilot.pause(0.5)
        assert table.row_count == 80
        assert first_visible(table) == top and table.scroll_y == y, "the anchor was lost"
        assert table.cursor_row == 20 and not at_bottom(table)


async def test_with_hint_rows_at_the_tail_the_cursor_on_the_last_event_still_follows():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        await at_home(pilot, app)
        panel, table = await mixed_log(pilot, app, devices, 40, hints=True)
        assert table.row_count == 80, "every event should have a hint row"
        bar = panel.query_one("#log-segui")
        await pilot.press("up")  # from the hint row to the row of the same event
        await pilot.pause(0.2)
        assert panel._follow and not bar.display, "one row up inside the last event stopped the tail"
        devices.fake.emit_log(mixed(40, 1, hints=True))
        await wait_for(pilot, lambda: table.row_count == 82, what="the new event")
        await pilot.pause(0.3)
        assert at_bottom(table) and table.cursor_row == 81 and not bar.display
        await pilot.press("up", "up")  # now into the previous event
        await pilot.pause(0.2)
        assert not panel._follow and bar.display


async def test_save_writes_the_masked_log_in_the_data_folder(tmp_path):
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_log_with_events(pilot, app, devices.fake, [*LOG_LINES, SERVER_COMMAND_LINE])
        await wait_for(pilot, lambda: len(app.screen.query_one(LogPanel).events) > len(LOG_LINES))
        await pilot.click("#log-salva")
        await pilot.pause()
    files = list((tmp_path / "dati" / "log").glob("*.txt"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "La rete rifiuta la connessione dati" in text
    assert "segreto123" not in text and "pass:" not in text


async def test_closing_the_log_turns_the_device_log_off():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_log_with_events(pilot, app, devices.fake, LOG_LINES[:1])
        await pilot.click("#tasto-indietro")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back to tasks")
        await wait_for(pilot, lambda: not devices.fake.log_enabled, what="device log off")


async def test_log_keys_space_s_o(tmp_path):
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        panel = await open_log_with_events(pilot, app, devices.fake, [SERVER_COMMAND_LINE])
        await pilot.press("space")
        assert panel.paused
        await pilot.press("space")
        assert not panel.paused
        await pilot.press("o")
        assert "segreto123" in panel.original_text
        await pilot.press("o")
        assert panel.original_text == ""
        # After a click on a filter the focus is on that button: the keys still work.
        await pilot.click("#filtro-gps")
        await pilot.pause(BUTTON_REST)
        await pilot.press("s")
        await pilot.pause()
        assert list((tmp_path / "dati" / "log").glob("log_*.txt"))
        await pilot.press("space")
        assert panel.paused


async def test_escape_goes_back_from_log_and_expert():
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("l")
        await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back from log")
        await pilot.press("9")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
        screen = app.screen
        await wait_for(pilot, lambda: screen.loaded, timeout=10, what="configuration read")
        await pilot.press("escape")  # the table goes back to the sections, they go back to the tasks
        await wait_for(pilot, lambda: screen.query_one("#esperto-sezioni").has_focus, what="sections")
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back from expert")


async def test_r_retries_on_the_connect_screen():
    calls = []

    def factory():
        calls.append(1)
        raise NoDevice()

    app = TlkApp(factory)
    async with app.run_test(size=SIZE) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "nessuno")
        await pilot.press("r")
        await wait_for(pilot, lambda: len(calls) == 2, what="retry with r")


def fmbx_requests(fake: FakeDevice) -> int:
    return sum(1 for data in fake.received if data.startswith(fmbx.MAGIC))


def test_the_session_remembers_that_fmbx_is_missing():
    fake = FakeDevice(FIXTURES)  # no FMBX status: frames get no answer
    session = open_session(fake, silence=0.05)
    try:
        assert not session.fmbx_missing
        session.status(timeout=0.3)
        assert session.fmbx_missing
        sent = len(fake.received)
        assert session.status_from_log().source == "log"
        assert len(fake.received) == sent, "status_from_log must not send anything"
    finally:
        session.close()


async def test_without_fmbx_the_open_log_is_never_interrupted(monkeypatch):
    monkeypatch.setattr(tui_app, "FMBX_RETRY", 0.5)
    devices = Devices(status_payloads=None)
    app = TlkApp(devices, status_interval=0.2)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await wait_for(pilot, lambda: app.session.fmbx_missing, timeout=8, what="FMBX timed out")
        fake = devices.fake
        panel = await open_log_with_events(pilot, app, fake, LOG_LINES)
        asked = fmbx_requests(fake)
        bar = app.screen.query_one(StatusBar)
        # The bar comes from the log events, and no request turns the log off.
        await wait_for(pilot, lambda: "GPRS non attivo" in bar.plain, what="status from the log")
        await pilot.pause(1.5)
        assert fmbx_requests(fake) == asked and fake.log_enabled
        fake.emit_log(LOG_LINES[:2])  # still on: nothing lost
        await wait_for(pilot, lambda: len(panel.events) >= len(LOG_LINES) + 2, what="later lines")
        # Without a log panel FMBX is asked again (here after FMBX_RETRY = 0.5 s).
        await pilot.click("#tasto-indietro")
        await wait_for(pilot, lambda: fmbx_requests(fake) > asked, timeout=8, what="FMBX asked again")


async def test_without_fmbx_and_without_log_fmbx_is_asked_at_most_every_minute():
    devices = Devices(status_payloads=None)
    app = TlkApp(devices, status_interval=0.2)  # FMBX_RETRY stays 60 s
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await wait_for(pilot, lambda: app.session.fmbx_missing, timeout=8, what="FMBX timed out")
        await wait_for(pilot, lambda: not app._status_running, what="probe finished")
        asked = fmbx_requests(devices.fake)
        sent = len(devices.fake.received)
        await pilot.pause(1.5)  # about seven refreshes
        assert fmbx_requests(devices.fake) == asked
        assert len(devices.fake.received) == sent, "the refreshes must not send anything"
        assert app.bar_state.status is not None and app.bar_state.status.source == "log"


async def test_a_pulled_cable_is_noticed_by_the_refresh_without_any_request():
    devices = Devices(status_payloads=None)
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await wait_for(pilot, lambda: app.session.fmbx_missing, timeout=8, what="FMBX timed out")
        await wait_for(pilot, lambda: not app._status_running, what="probe finished")
        fake = devices.fake
        session = app.session
        with fake._data:  # the cable is pulled: the next read fails
            fake._disconnected = True
            fake._data.notify_all()
        await wait_for(pilot, lambda: not session.alive, what="reader stopped")
        sent = len(fake.received)
        app.refresh_status()
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "perso",
            what="connection lost",
        )
        assert len(fake.received) == sent


async def test_a_bug_in_a_handler_prints_no_traceback_and_no_raw_line(monkeypatch, capsys, tmp_path):
    # TlkApp overrides Textual's private App._handle_exception: guard the version.
    assert textual.__version__.startswith("8.2.")
    assert "_handle_exception" in vars(TlkApp)

    def buggy_add_event(self, event):
        secret = event.raw  # a local Textual would print with show_locals=True
        raise RuntimeError(f"bug ({len(secret)} caratteri)")

    monkeypatch.setattr(LogPanel, "add_event", buggy_add_event)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    with pytest.raises(RuntimeError, match="bug"):  # run_test re-raises it for the test
        async with app.run_test(size=SIZE) as pilot:
            await at_home(pilot, app)
            await pilot.click("#tasto-log")
            await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
            await wait_for(pilot, lambda: devices.fake.log_enabled, what="device log on")
            devices.fake.emit_log([SERVER_COMMAND_LINE])
            await wait_for(pilot, lambda: app.return_code == 1, what="the crash")
    captured = capsys.readouterr()
    shown = captured.out + captured.err
    assert "Errore interno di tlk" in shown
    assert "Traceback" not in shown and "segreto123" not in shown
    assert not devices.fake._is_open, "the port is closed after a crash too"
    error_log = (tmp_path / "dati" / "log" / "tlk-errori.log").read_text(encoding="utf-8")
    assert "RuntimeError" in error_log and "segreto123" not in error_log


def test_error_log_is_rotated(monkeypatch, tmp_path):
    monkeypatch.setattr(tui_app, "LOG_MAX_BYTES", 200)
    for _ in range(10):
        tui_app.record_error(RuntimeError("x" * 100))
    folder = tmp_path / "dati" / "log"
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["tlk-errori.log", "tlk-errori.log.1", "tlk-errori.log.2", "tlk-errori.log.3"]


@pytest.mark.parametrize("key", ["q", "ctrl+c"])
async def test_quitting_with_the_log_open_turns_it_off_and_closes_the_port(key):
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await open_log_with_events(pilot, app, devices.fake, LOG_LINES[:1])
        await pilot.press(key)
        await pilot.pause()
    fake = devices.fake
    assert not fake.log_enabled
    assert not fake._is_open


async def test_quit_button_in_the_key_bar():
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        assert app.screen.query_one(KeyBar)
        await pilot.click("#tasto-esci")
        await pilot.pause()
    assert not devices.fake._is_open


# --- spacing ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(120, 36), SIZE])
async def test_connect_and_log_screens_keep_widgets_apart(size):
    candidates = [
        DeviceCandidate("/dev/finta-a", "GH5200 A", 0x0E8D, 0x0023, 0),
        DeviceCandidate("/dev/finta-b", "GH5200 B", 0x0E8D, 0x0023, 0),
    ]

    def factory():
        raise MultipleDevices(candidates)

    app = TlkApp(factory, session_for_port=lambda port: Devices()())
    async with app.run_test(size=size) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen) and app.screen.state == "piu")
        await pilot.pause(0.1)
        assert_spaced(app.screen)
        await pilot.click("#dispositivo-0")
        await at_home(pilot, app)
        assert_spaced(app.screen)
        await pilot.press("l")
        await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
        await pilot.pause(0.1)
        assert_spaced(app.screen)


async def test_the_spacing_check_finds_glued_buttons():
    from textual.app import App
    from textual.containers import Horizontal

    class Glued(App):
        def compose(self):
            with Horizontal():
                yield Button("uno", id="uno")
                yield Button("due", id="due")

    app = Glued()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        assert any("no column between" in p for p in spacing_problems(app.screen))


async def test_the_inner_check_finds_glued_labels_boxes_and_runs():
    from textual.app import App

    class Tight(App):
        CSS = "Button { width: 17; min-width: 0; }"  # one blank each side only

        def compose(self):
            yield Button("Salva un backup", id="stretto")
            yield Checkbox("Mostra utente e password")

    app = Tight()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        problems = inner_problems(app.screen)
        assert any("label touches the edge" in p for p in problems)
        assert any("box touches the label" in p for p in problems)
    assert glued_runs(Text.assemble(("GH5200", "bold"), ("  FW 55.02.03", "")))
    assert not glued_runs(Text.assemble(("GH5200  ", "bold"), ("FW 55.02.03", "")))


async def test_bar_texts_and_key_chips_keep_their_blanks_in_any_terminal():
    from tlk.tui.bars import SIGNAL_BARS, chip

    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        bar = app.screen.query_one(StatusBar)
        await wait_for(pilot, lambda: "batt 99%" in bar.plain, what="status in the bar")
        assert "GH5200 · FW 55.02.03" in bar.plain
        assert "GPRS attivo · op. 22210 · segnale " in bar.plain
        signal = bar.plain.split("segnale ")[1].split(" · ")[0]
        assert len(signal) == 4 and set(signal) <= set(SIGNAL_BARS)  # four cells, no stray block
        assert not glued_runs(bar._left) and not glued_runs(bar._right)
        # Key chips: one blank between the box and its label, in a run of its own.
        assert chip("esc", "indietro").plain == " esc  indietro"
        assert not glued_runs(chip("esc", "indietro"))
        labels = [button.label.plain for button in app.screen.query_one(KeyBar).query(Button)]
        assert " esc  indietro" in labels
        await pilot.press("l")
        await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
        await pilot.pause(0.1)
        toolbar = [button.label.plain for button in app.screen.query("#log-azioni Button").results(Button)]
        assert " spazio  pausa" in toolbar
        assert_spaced(app.screen)


async def test_a_long_log_line_leaves_no_empty_bar_under_the_table():
    seed_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=(140, 44)) as pilot:
        await at_home(pilot, app)
        long_line = "[2026.12.02 10:18:21]-[ATCMD]\tRisposta lunghissima " + "x" * 300
        panel = await open_log_with_events(pilot, app, devices.fake, [long_line])
        table = panel.query_one("#log-tabella", DataTable)
        assert table.virtual_size.width > table.size.width  # wider than the table
        assert table.scrollbar_size_horizontal == 0  # but no bar takes a line for it


async def test_notices_with_brackets_are_never_markup(tmp_path, monkeypatch):
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "[x] dati"))
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("l")
        await wait_for(pilot, lambda: isinstance(app.screen, LogScreen), what="log screen")
        panel = app.screen.query_one(LogPanel)
        panel.events.append(parse_line("[2026.12.02 10:00:00]-[GSM]\tciao"))
        panel.action_save()
        await pilot.pause()
        [notice] = [n for n in app._notifications if "Log salvato" in n.message]
        assert "[x] dati" in notice.message and notice.markup is False
        app.screen.notify("Errore: [bold]non è markup[/bold]")
        assert all(n.markup is False for n in app._notifications)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_error_log_and_saved_log_are_private():
    path = tui_app.record_error(ValueError("x"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    saved = save_events([parse_line("[2026.12.02 10:00:00]-[GSM]\tciao")])
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
