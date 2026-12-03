"""Live device log (variant B): time, category, message; filters, pause, save, hints.

The panel turns the device log on only while it is attached (the router
turns it on for a subscriber); when it is detached the app sends one request
so the router turns it off again.

Messages are masked like the headless ``log`` (server commands, logins and
passwords): the original line, which can hold credentials, is shown only for
the selected row and only on request.
"""

import os
import threading
from bisect import bisect_left, bisect_right
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import get_args

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, DataTable, Static

from tlk.logparse import Category, LogEvent, parse_line
from tlk.metadata.store import PRIVATE_FILE_MODE, data_dir, private_dir
from tlk.redact import safe_message
from tlk.session import DeviceSession
from tlk.tui.bars import (
    ACCENT,
    BACK_KEY,
    DIM,
    ERR,
    GAP_X,
    GAP_Y,
    OK,
    QUIT_KEY,
    WARN,
    BaseScreen,
    chip,
)

CATEGORIES: tuple[str, ...] = get_args(Category)
CATEGORY_STYLES = {
    "rete": ACCENT,
    "record": OK,
    "modem": WARN,
    "gps": DIM,
    "comando": "#c79bff",
    "sonno": DIM,
    "errore": ERR,
    "altro": DIM,
}
EVENTS_KEPT = 2000
TUI_HOW_TO_SEE = "premi o per vederlo"


def event_message(event: LogEvent) -> str:
    return safe_message(event.message, TUI_HOW_TO_SEE)


def short_time(event: LogEvent) -> str:
    """``10:18:22`` from ``2026.12.02 10:18:22``."""
    return event.time.split(" ")[-1] if event.time else ""


def save_events(events: list[LogEvent]) -> Path:
    """The masked events as text in the data folder's ``log`` (never the raw lines)."""
    folder = private_dir(data_dir() / "log")
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = folder / f"log_{stamp}.txt"
    n = 1
    while path.exists():
        path = folder / f"log_{stamp}_{n}.txt"
        n += 1
    lines = []
    for event in events:
        lines.append(f"[{event.time or '-'}] {event.category}: {event_message(event)}")
        if event.hint:
            lines.append(f"    → {event.hint}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return path


class LogTable(DataTable):
    """The log table: End goes to the newest event (the horizontal End is of no use here)."""

    BINDINGS = [
        Binding("end", "follow", "in fondo", show=False),
        Binding("ctrl+end", "follow", "in fondo", show=False),
    ]

    class Follow(Message):
        """The user asked to go back to the newest event."""

    # While > 0 the table does not scroll to the cursor: a rebuild puts the view
    # where it wants it in one go, and a deferred scroll to the cursor would
    # paint it somewhere else for a frame.
    freeze_cursor_scroll = 0

    def action_follow(self) -> None:
        self.post_message(self.Follow())

    def _scroll_cursor_into_view(self, animate: bool = False) -> None:
        if not self.freeze_cursor_scroll:
            super()._scroll_cursor_into_view(animate)

    def settle(self) -> None:
        """Compute the scrollable size now, as DataTable does on idle (its private
        steps, copied): only then can the view be scrolled in the same tick as
        the rows are added, with no intermediate position ever painted."""
        if self._require_update_dimensions:
            self._require_update_dimensions = False
            new_rows = self._new_rows.copy()
            self._new_rows.clear()
            self._update_dimensions(new_rows)


class LogPanel(Vertical):
    """Reusable live log: filters, pause, save, original line on request.

    The table follows the newest event only while the view is at the bottom
    (scroll offset within a row of the maximum); scrolled up, new events are
    appended without moving the view or the selected row, and a hint counts
    them until the user goes back to the bottom (End, the hint, the wheel).

    The screen that hosts it calls ``app.register_log_panel(panel)`` when it is
    shown and ``app.unregister_log_panel(panel)`` when it is hidden: the
    device log is on only while a panel is visible.
    """

    class Line(Message):
        """A raw log line, posted from the port reader thread."""

        def __init__(self, line: str) -> None:
            super().__init__()
            self.line = line

    BINDINGS = [
        Binding("space", "pause", "pausa", show=False),
        Binding("s", "save", "salva", show=False),
        Binding("o", "original", "riga originale", show=False),
        Binding("end", "follow", "in fondo", show=False),
    ]

    DEFAULT_CSS = f"""
    LogPanel {{ height: 1fr; padding: 0 1 {GAP_Y} 1; }}
    LogPanel .log-riga {{ height: 1; margin-top: {GAP_Y}; }}
    LogPanel .log-riga Static {{ width: auto; color: {DIM}; }}
    LogPanel .log-riga Button {{
        width: auto; min-width: 0; margin-right: {GAP_X}; background: #0b0f14; color: {DIM};
    }}
    LogPanel .log-riga Button.attivo {{ color: {ACCENT}; text-style: bold; }}
    LogPanel .log-riga Button:hover {{ background: #1b2a3d; }}
    LogPanel #log-azioni Button {{ margin-right: 3; }}
    LogPanel #log-tabella {{ height: 1fr; margin-top: {GAP_Y}; background: #080b10; border: round #263140; }}
    /* A long line made an empty full-width bar under the table: no horizontal
       scrollbar (← → still scroll; «o» shows the whole line). */
    LogPanel #log-tabella {{ scrollbar-size-horizontal: 0; }}
    LogPanel #log-segui {{ display: none; }}
    LogPanel #log-in-fondo {{ margin-right: 0; }}
    LogPanel #log-riga-originale {{
        height: auto; max-height: 6; padding: 0 1; margin-top: {GAP_Y}; border: round {WARN}; color: #d5dde6;
    }}
    """

    def __init__(self, *, id: str | None = "pannello-log") -> None:
        super().__init__(id=id)
        self.events: deque[LogEvent] = deque(maxlen=EVENTS_KEPT)
        self.hidden: set[str] = set()
        self.paused = False
        self._row_events: list[int] = []  # table row → index in the event counter
        self._follow = True  # the view is at the bottom: new events are followed
        self._seen_upto = -1  # counter of the last event seen when the view left the bottom
        self._unseen = 0  # events added since then
        self._own_cursor = -1  # the row we moved the cursor to last (the user did not)
        self._rebuilding = 0
        self._event_base = 0  # counter of the first event still in `events`
        self._table_base = 0  # counter of the first event when the table was last rebuilt
        self._original_for: int | None = None
        self._original_text = ""
        self._lock = threading.Lock()
        self._generation = 0
        self._unsubscribe = None

    # --- layout -----------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="log-filtri", classes="log-riga"):
            yield Static("filtri: ")
            for category in CATEGORIES:
                yield Button(category, id=f"filtro-{category}", classes="filtro attivo", compact=True)
        with Horizontal(id="log-azioni", classes="log-riga"):
            yield Button(self._key_label("spazio", "pausa"), id="log-pausa", compact=True)
            yield Button(self._key_label("s", "salva"), id="log-salva", compact=True)
            yield Button(self._key_label("o", "riga originale"), id="log-grezzo", compact=True)
        table = LogTable(id="log-tabella", cursor_type="row", zebra_stripes=False)
        table.add_column("ora", width=8, key="ora")
        table.add_column("categoria", width=9, key="categoria")
        table.add_column("messaggio", key="messaggio")
        yield table
        with Horizontal(id="log-segui", classes="log-riga"):
            yield Button(self._hint_text(), id="log-in-fondo", compact=True)
        original = Static(id="log-riga-originale")
        original.display = False
        yield original

    @staticmethod
    def _key_label(key: str, label: str) -> Text:
        return chip(key, label)

    def on_mount(self) -> None:
        table = self.query_one("#log-tabella", DataTable)
        self.watch(table, "scroll_y", self._on_scroll_y, init=False)

    def on_unmount(self) -> None:
        self.detach()
        unregister = getattr(self.app, "unregister_log_panel", None)
        if unregister is not None:
            unregister(self)

    # --- subscription -----------------------------------------------------------------

    def attach(self, session: DeviceSession) -> None:
        """Listen to ``session``'s log (subscribing writes to the port: done off the UI thread)."""
        self.detach()
        with self._lock:
            generation = self._generation
        self.run_worker(
            lambda: self._subscribe(session, generation), thread=True, group="log-iscrizione"
        )

    def _subscribe(self, session: DeviceSession, generation: int) -> None:
        unsubscribe = session.subscribe_log(self._line_from_reader)
        with self._lock:
            if generation == self._generation:
                self._unsubscribe = unsubscribe
                return
        unsubscribe()  # detached meanwhile

    def detach(self) -> bool:
        """Stop listening. True if a subscription was dropped."""
        with self._lock:
            self._generation += 1
            unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is None:
            return False
        unsubscribe()
        return True

    def _line_from_reader(self, line: str) -> None:
        # Port reader thread: post_message is thread safe and never blocks.
        try:
            self.post_message(self.Line(line))
        except RuntimeError:
            pass  # the app is shutting down

    # --- events -------------------------------------------------------------------------

    def on_log_panel_line(self, message: Line) -> None:
        message.stop()
        self.add_event(parse_line(message.line))

    def add_event(self, event: LogEvent) -> None:
        follow = self._follow  # decided before the rows are added
        if len(self.events) == self.events.maxlen:
            self._event_base += 1
        self.events.append(event)
        if self.paused:
            return
        if self._event_base - self._table_base >= EVENTS_KEPT // 2:
            # Events dropped from `events` are still rows: rebuild now and
            # then, not at every event (hint rows make the table longer).
            self._rebuild()
        elif event.category not in self.hidden:
            table = self.query_one("#log-tabella", DataTable)
            cursor_at_end = self._cursor_on_last_event(table)
            self._add_rows(self._event_base + len(self.events) - 1, event)
            if follow:
                self._follow_tail(table, cursor_at_end)
            else:
                self._unseen += 1
                self._update_hint()

    def _add_rows(self, number: int, event: LogEvent) -> None:
        table = self.query_one("#log-tabella", DataTable)
        style = CATEGORY_STYLES.get(event.category, DIM)
        table.add_row(
            Text(short_time(event), style=DIM),
            Text(event.category.upper(), style=style),
            Text(event_message(event)),
        )
        self._row_events.append(number)
        if event.hint:
            table.add_row(Text(""), Text(""), Text(f"↳ {event.hint}", style=WARN))
            self._row_events.append(number)

    def _move_cursor_to(self, table: DataTable, row: int, *, scroll: bool = True) -> None:
        """Move the cursor ourselves (not the user: its highlight must not stop the following)."""
        self._own_cursor = row
        table.move_cursor(row=row, animate=False, scroll=scroll)

    def _cursor_on_last_event(self, table: DataTable) -> bool:
        """The cursor is on the newest event (its hint row counts as the event)."""
        rows = self._row_events
        row = table.cursor_row
        return not rows or row >= len(rows) - 1 or rows[row] == rows[-1]

    def _follow_tail(self, table: DataTable, cursor_at_end: bool) -> None:
        """Show the newest row. The cursor goes with it if it was on the last row,
        and never while an original line is open (moving it would hide the line)."""
        if cursor_at_end and self._original_for is None:
            self._move_cursor_to(table, table.row_count - 1)
        # Also when the cursor moved: right after a rebuild its own scroll is frozen.
        table.scroll_end(animate=False)

    def _row_ref(self, row: int) -> tuple[int, int] | None:
        """(event counter, position among the rows of that event) of a table row."""
        if not (0 <= row < len(self._row_events)):
            return None
        number = self._row_events[row]
        return number, row - bisect_left(self._row_events, number)

    def _find_row(self, ref: tuple[int, int]) -> int:
        """The row of ``ref``, or of the nearest event after it if it is gone."""
        number, k = ref
        low = bisect_left(self._row_events, number)
        if low >= len(self._row_events):
            return len(self._row_events) - 1
        if self._row_events[low] != number:
            return low
        return min(low + k, bisect_right(self._row_events, number) - 1)

    def _rebuild(self) -> None:
        table = self.query_one("#log-tabella", LogTable)
        follow = self._follow
        anchor = cursor = None
        if not follow and table.row_count:
            anchor = self._row_ref(min(int(table.scroll_y), table.row_count - 1))
            cursor = self._row_ref(table.cursor_row)
        # All in this tick: rows, size, cursor and scroll. Nothing in between is
        # painted (clear() alone would show the top of the table for a frame).
        self._rebuilding += 1
        table.freeze_cursor_scroll += 1
        try:
            table.clear()
            self._row_events = []
            self._table_base = self._event_base
            for i, event in enumerate(self.events):
                if event.category not in self.hidden:
                    self._add_rows(self._event_base + i, event)
            self.hide_original()
            table.settle()
            last = len(self._row_events) - 1
            y: float = 0
            if last >= 0 and (follow or anchor is None):
                self._move_cursor_to(table, last)
                y = table.max_scroll_y
            elif last >= 0:
                y = self._find_row(anchor)
                found = self._find_row(cursor) if cursor is not None else int(y)
                self._move_cursor_to(table, found, scroll=False)
                self._unseen = sum(
                    1
                    for i, event in enumerate(self.events)
                    if self._event_base + i > self._seen_upto and event.category not in self.hidden
                )
            table.scroll_to(y=y, animate=False, immediate=True, force=True)
        finally:
            self._rebuilding -= 1
        # The cursor's own scrolls, already queued (and themselves deferred once), run
        # before this: then thaw.
        self.call_after_refresh(self.call_after_refresh, self._thaw, table)
        self._on_scroll_y(table.scroll_y)  # at the bottom after all? then follow again
        self._update_hint()

    def _thaw(self, table: LogTable) -> None:
        table.freeze_cursor_scroll -= 1

    # --- following ----------------------------------------------------------------------

    @staticmethod
    def _hint_text(unseen: int = 0) -> str:
        if unseen == 0:
            news = "nessun nuovo evento"
        elif unseen == 1:
            news = "1 nuovo evento"
        else:
            news = f"{unseen} nuovi eventi"
        return f"↓ in pausa lo scorrimento: {news} · End per tornare in fondo"

    def _update_hint(self) -> None:
        row = self.query_one("#log-segui")
        row.display = not self._follow
        if not self._follow:
            self.query_one("#log-in-fondo", Button).label = self._hint_text(self._unseen)

    def _set_follow(self, follow: bool) -> None:
        if follow == self._follow:
            return
        self._follow = follow
        self._unseen = 0
        if not follow:
            self._seen_upto = self._event_base + len(self.events) - 1
        self._update_hint()

    def _on_scroll_y(self, value: float) -> None:
        if self._rebuilding:
            return
        table = self.query_one("#log-tabella", DataTable)
        self._set_follow(value >= table.max_scroll_y - 1)

    def on_log_table_follow(self, message: LogTable.Follow) -> None:
        message.stop()
        self.action_follow()

    def action_follow(self) -> None:
        """Back to the newest event: the view and (unless an original line is open) the cursor."""
        table = self.query_one("#log-tabella", DataTable)
        self._set_follow(True)
        if table.row_count:
            if self._original_for is None:
                self._move_cursor_to(table, table.row_count - 1)
            table.scroll_end(animate=False)
        table.focus()

    def _event_at_cursor(self) -> tuple[int, LogEvent] | None:
        table = self.query_one("#log-tabella", DataTable)
        row = table.cursor_row
        if not (0 <= row < len(self._row_events)):
            return None
        number = self._row_events[row]
        index = number - self._event_base
        if not (0 <= index < len(self.events)):
            return None
        return number, self.events[index]

    # --- original line ----------------------------------------------------------------

    @property
    def original_text(self) -> str:
        return self._original_text

    def hide_original(self) -> None:
        self._original_for = None
        self._original_text = ""
        original = self.query_one("#log-riga-originale", Static)
        original.update("")
        original.display = False

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        current = self._event_at_cursor()
        if self._original_for is not None and (current is None or current[0] != self._original_for):
            self.hide_original()
        # Highlights arrive after the fact: judge by where the cursor is now.
        # Where we put it ourselves, while following, is not the user's doing.
        table = event.data_table
        if self._rebuilding or (self._follow and table.cursor_row == self._own_cursor):
            return
        # An older row selected stops the following; the last row resumes it
        # once the view is at the bottom too.
        if not self._cursor_on_last_event(table):
            self._set_follow(False)
        elif table.scroll_y >= table.max_scroll_y - 1:
            self._set_follow(True)

    # --- actions ----------------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id.startswith("filtro-"):
            event.stop()
            self.toggle_filter(button_id.removeprefix("filtro-"))
        elif button_id == "log-in-fondo":
            event.stop()
            self.action_follow()
        elif button_id == "log-pausa":
            event.stop()
            self.action_pause()
        elif button_id == "log-salva":
            event.stop()
            self.action_save()
        elif button_id == "log-grezzo":
            event.stop()
            self.action_original()

    def toggle_filter(self, category: str) -> None:
        button = self.query_one(f"#filtro-{category}", Button)
        if category in self.hidden:
            self.hidden.discard(category)
            button.add_class("attivo")
        else:
            self.hidden.add(category)
            button.remove_class("attivo")
        if not self.paused:
            self._rebuild()

    def action_pause(self) -> None:
        self.paused = not self.paused
        button = self.query_one("#log-pausa", Button)
        button.label = self._key_label("spazio", "riprendi" if self.paused else "pausa")
        button.set_class(self.paused, "attivo")
        if not self.paused:
            self._rebuild()

    def action_save(self) -> None:
        if not self.events:
            self.notify("Il log è vuoto: niente da salvare.", title="Log")
            return
        try:
            path = save_events(list(self.events))
        except OSError as exc:
            self.notify(f"Non riesco a salvare il log: {exc.strerror or exc}", severity="error", title="Log")
            return
        self.notify(f"Log salvato in {path}", title="Log")

    def action_original(self) -> None:
        current = self._event_at_cursor()
        original = self.query_one("#log-riga-originale", Static)
        if current is None:
            self.notify("Seleziona prima una riga del log.", title="Riga originale")
            return
        if self._original_for == current[0]:
            self.hide_original()
            return
        number, event = current
        self._original_for = number
        self._original_text = event.raw
        text = Text("Riga originale (può contenere password): ", style=WARN)
        text.append(event.raw.replace("\t", "  "))
        original.update(text)
        original.display = True


class LogScreen(BaseScreen):
    """The log on the whole screen."""

    KEYS = [BACK_KEY, QUIT_KEY]
    AUTO_FOCUS = "#log-tabella"

    def __init__(self) -> None:
        super().__init__(id="log")

    def compose_body(self):
        yield LogPanel()

    def on_screen_resume(self) -> None:
        super().on_screen_resume()
        register = getattr(self.app, "register_log_panel", None)
        if register is not None:
            register(self.query_one(LogPanel))

    def on_screen_suspend(self) -> None:
        panel = self.query_one(LogPanel)
        panel.hide_original()  # never left on screen behind another one
        unregister = getattr(self.app, "unregister_log_panel", None)
        if unregister is not None:
            unregister(panel)
