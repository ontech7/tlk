"""Start-up splash: the ``TLK`` wordmark is written, then one line per real check.

A line appears only when its check has really finished (port opened, device
answered, metadata looked up, first status read): nothing here is timed to
look busy. The splash never talks to the device; the app feeds it the results
of the connect worker and the first status (``post_line``). Skipping it
(Invio, Esc, space, a click, the «Salta» button) only stops the animation: the
connection goes on and the app moves to the first screen.
"""

import math
import os
import time
from datetime import datetime, timedelta

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.events import Click
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Button, Static

from tlk.status import DeviceStatus
from tlk.tui.bars import ACCENT, DIM, GAP_X, OK, WARN

WORDMARK = "\n".join(
    (
        "████████╗██╗     ██╗  ██╗",
        "╚══██╔══╝██║     ██║ ██╔╝",
        "   ██║   ██║     █████╔╝",
        "   ██║   ██║     ██╔═██╗",
        "   ██║   ███████╗██║  ██╗",
        "   ╚═╝   ╚══════╝╚═╝  ╚═╝",
    )
)
REVEAL_SECONDS = 0.6  # the wordmark is written left to right in this time
HOLD_SECONDS = 0.3  # after the last check, before the first screen (at most 0.4)
BLINK_SECONDS = 0.5
FRAME_SECONDS = 1 / 30
LABEL_WIDTH = 16
# The order of the lines is the order of the checks.
LINE_KEYS = ("porta", "modello", "parametri", "collegamento")


def reduced_motion() -> bool:
    return os.environ.get("TLK_MOVIMENTO_RIDOTTO") == "1"


def _line(label: str, *value: str | tuple[str, str]) -> Text:
    text = Text()
    text.append(f"› {label}".ljust(LABEL_WIDTH), style=DIM)
    text.append_text(Text.assemble(*value))
    return text


def _ok() -> tuple[str, str]:
    return ("ok", OK)


def port_line(port: str) -> Text:
    return _line("porta USB", f"{port or 'aperta'} ", _ok())


def model_line(model: str, firmware: str) -> Text:
    return _line("modello", f"{model} · firmware {firmware or '—'} ", _ok())


def parameters_line(described: bool, cfg_version: str) -> Text:
    if described:
        return _line("parametri", f"descrizioni per cfg {cfg_version} ", _ok())
    return _line("parametri", ("solo ID numerici", f"dim {WARN}"))


def _last_response(epoch: object, now: datetime) -> str | None:
    """When the device last heard from the server, in local time; ``None`` if not a usable epoch.

    Only the fact is stated: nothing says how fresh it is. Older than 24 h
    adds the date.
    """
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= 0:
        return None
    try:
        moment = datetime.fromtimestamp(epoch).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    if now - moment > timedelta(hours=24):
        return f"il {moment:%d/%m} alle {moment:%H:%M}"
    return f"alle {moment:%H:%M}"


def link_line(status: DeviceStatus | None, now: datetime | None = None) -> Text:
    """What the first status really says; never more than that."""
    gprs = None if status is None else status.gprs
    if gprs not in (0, 1) or isinstance(gprs, bool):
        return _line("collegamento", ("stato non ancora letto", DIM))
    if gprs == 0:
        return _line("collegamento", ("GPRS non attivo", WARN))
    when = _last_response(status.last_server_response, now or datetime.now().astimezone())
    if when is None:
        return _line("collegamento", "GPRS attivo ", _ok())
    return _line("collegamento", "GPRS attivo ", _ok(), f" · ultima risposta del server {when}")


class SplashScreen(Screen):
    DEFAULT_CSS = f"""
    SplashScreen #splash-corpo {{ height: 1fr; padding: 0 8; align: left middle; }}
    SplashScreen #splash-riga {{ height: 6; width: auto; margin-bottom: 2; }}
    SplashScreen #splash-marchio {{ width: auto; height: 6; color: {ACCENT}; text-style: bold; }}
    SplashScreen #splash-cursore {{
        width: 2; height: 6; color: {ACCENT}; content-align: left bottom; padding-left: 1;
    }}
    SplashScreen #splash-controlli {{ height: auto; }}
    SplashScreen #splash-piede {{ height: 1; background: #0f1620; padding: 0 1; }}
    SplashScreen #salta {{ width: auto; min-width: 0; margin-right: {GAP_X}; }}
    SplashScreen #splash-nota {{ width: 1fr; color: {DIM}; }}
    """
    BINDINGS = [
        Binding("enter", "skip", "salta", show=False),
        Binding("escape", "skip", "salta", show=False),
        Binding("space", "skip", "salta", show=False),
    ]

    def __init__(self) -> None:
        super().__init__(id="avvio")
        self._reduced = reduced_motion()
        self._columns = 0  # revealed columns of the wordmark
        self._revealed = False
        self._lines: dict[str, Text] = {}
        self._splash_timers: list[Timer] = []
        self._started = 0.0
        self._hold_started = False
        self._skipped = False
        self.cursor_visible = True

    def compose(self) -> ComposeResult:
        with Vertical(id="splash-corpo"):
            with Horizontal(id="splash-riga"):
                yield Static(id="splash-marchio")
                yield Static("█", id="splash-cursore")
            yield Static(id="splash-controlli")
        with Horizontal(id="splash-piede"):
            yield Button("Salta", id="salta", variant="primary", compact=True)
            yield Static("Le righe compaiono man mano che i controlli finiscono davvero", id="splash-nota")

    def on_mount(self) -> None:
        self._started = time.monotonic()
        if self._reduced or REVEAL_SECONDS <= 0:
            self._set_columns(self._width())
        else:
            self._draw_wordmark()
            self._splash_timers.append(self.set_interval(FRAME_SECONDS, self._tick))
        if not self._reduced:
            self._splash_timers.append(self.set_interval(BLINK_SECONDS, self._blink))

    # --- the wordmark -----------------------------------------------------------------

    @staticmethod
    def _width() -> int:
        return max(len(row) for row in WORDMARK.split("\n"))

    def _tick(self) -> None:
        progress = (time.monotonic() - self._started) / REVEAL_SECONDS
        self._set_columns(min(self._width(), math.ceil(progress * self._width())))

    def _set_columns(self, columns: int) -> None:
        self._columns = columns
        self._draw_wordmark()
        if columns >= self._width() and not self._revealed:
            self._revealed = True
            self._draw_lines()
            self._maybe_hold()

    def _draw_wordmark(self) -> None:
        if self.is_mounted:
            self.query_one("#splash-marchio", Static).update(Text(self.wordmark_plain))

    def _blink(self) -> None:
        self.cursor_visible = not self.cursor_visible
        self.query_one("#splash-cursore", Static).styles.visibility = (
            "visible" if self.cursor_visible else "hidden"
        )

    @property
    def wordmark_plain(self) -> str:
        return "\n".join(row[: self._columns] for row in WORDMARK.split("\n"))

    # --- the checks -------------------------------------------------------------------

    def has_line(self, key: str) -> bool:
        return key in self._lines

    def post_line(self, key: str, line: Text) -> None:
        """A check finished. Shown once the wordmark is written; the last one starts the hold."""
        if self._skipped or key in self._lines:
            return
        self._lines[key] = line
        self._draw_lines()
        self._maybe_hold()

    def _draw_lines(self) -> None:
        if self.is_mounted and self._revealed:
            shown = Text("\n").join(self._lines[key] for key in LINE_KEYS if key in self._lines)
            self.query_one("#splash-controlli", Static).update(shown)

    @property
    def plain(self) -> str:
        """The lines on screen (none before the wordmark is written)."""
        if not self._revealed:
            return ""
        return "\n".join(self._lines[key].plain for key in LINE_KEYS if key in self._lines)

    def _maybe_hold(self) -> None:
        if self._revealed and "collegamento" in self._lines and not self._hold_started and not self._skipped:
            self._hold_started = True
            self._splash_timers.append(self.set_timer(HOLD_SECONDS, self.skip))

    # --- leaving ----------------------------------------------------------------------

    def skip(self) -> None:
        """Stop the animation and hand over to the first screen; the connection is untouched."""
        if self._skipped:
            return
        self._skipped = True
        for timer in self._splash_timers:
            timer.stop()
        self._splash_timers.clear()
        self.app.leave_splash(self)

    def action_skip(self) -> None:
        self.skip()

    def on_click(self, event: Click) -> None:
        event.stop()
        self.skip()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.skip()
