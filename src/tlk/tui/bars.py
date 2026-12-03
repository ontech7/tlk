"""The parts every screen shares: status bar on top, clickable key bar at the bottom.

Colours follow the approved mockups: dark background, blue accent.
"""

from dataclasses import dataclass

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Static

from tlk.session import DeviceInfo
from tlk.status import DeviceStatus

ACCENT = "#7cb7ff"
DIM = "#8b98a8"
OK = "#4ad07a"
WARN = "#f0b44c"
ERR = "#ff7b72"
CHIP_TEXT = "#0b0f14"

# One spacing scale for every screen: widgets are never glued together.
GAP_X = 2  # columns between widgets side by side (buttons in a row)
GAP_Y = 1  # lines between rows of widgets (field and field, row and row)

DASH = "—"
SIGNAL_BARS = "▁▃▅▇"  # four cells, one per level: none of them fills the whole cell
SEPARATOR = " · "


def runs(*parts: tuple[str, str]) -> Text:
    """``(text, style)`` pieces as one line, none of them starting with a blank.

    Some terminals draw each styled run from its first glyph: the blanks at the
    start of a run vanish and the run looks glued to the previous one
    ("GH5200FW"). A piece's leading blanks go at the end of the previous piece
    instead (same background), where every terminal keeps them.
    """
    pieces: list[list[str]] = []
    for text, style in parts:
        if pieces:
            blanks = len(text) - len(text.lstrip(" "))
            pieces[-1][0] += text[:blanks]
            text = text[blanks:]
        if text:
            pieces.append([text, style])
    return Text.assemble(*((text, style) for text, style in pieces))


def abbreviate_imei(imei: str) -> str:
    """``35000…0001``: first 5 and last 4 digits; a dash when unknown or too short."""
    imei = (imei or "").strip()
    if len(imei) < 10:
        return DASH
    return f"{imei[:5]}…{imei[-4:]}"


def _known(value: object) -> bool:
    return value is not None


@dataclass
class BarState:
    """What the status bar shows (kept by the app, drawn by every screen's bar)."""

    model: str | None = None
    info: DeviceInfo | None = None
    status: DeviceStatus | None = None
    lost: bool = False

    def device_text(self) -> Text:
        if self.info is None:
            return Text("Nessun dispositivo collegato", style=DIM)
        info = self.info
        rev = f" Rev {info.fw_revision}" if info.fw_revision else ""
        return runs(
            (self.model or info.hardware or DASH, f"bold {ACCENT}"),
            (SEPARATOR, DIM),
            (f"FW {info.firmware or DASH}{rev}", ""),
            (SEPARATOR, DIM),
            (f"cfg {info.cfg_version or DASH}", ""),
            (SEPARATOR, DIM),
            (f"IMEI {abbreviate_imei(info.imei)}", ""),
        )

    def network_text(self) -> Text:
        if self.lost:
            return Text("● collegamento perso", style=f"bold {ERR}")
        if self.info is None:
            return Text("")
        status = self.status or DeviceStatus(source="log")
        if status.gprs == 1:
            gprs = ("● GPRS attivo", OK)
        elif status.gprs == 0:
            gprs = ("○ GPRS non attivo", WARN)
        else:
            gprs = (f"GPRS {DASH}", DIM)
        operator = status.operator if _known(status.operator) else DASH
        if isinstance(status.signal, int):
            level = max(0, min(len(SIGNAL_BARS), status.signal))
            signal = [(SIGNAL_BARS[:level], ""), (SIGNAL_BARS[level:], DIM)]
        else:
            signal = [(DASH, DIM)]
        battery = f"{status.battery_pct}%" if _known(status.battery_pct) else DASH
        return runs(
            gprs,
            (SEPARATOR, DIM),
            (f"op. {operator}", ""),
            (SEPARATOR, DIM),
            ("segnale ", ""),
            *signal,
            (SEPARATOR, DIM),
            (f"batt {battery}", ""),
        )


class StatusBar(Horizontal):
    """Model, firmware, short IMEI on the left; GPRS, operator, signal, battery on the right."""

    DEFAULT_CSS = """
    StatusBar {
        height: 1;
        background: #0f1620;
        padding: 0 1;
    }
    StatusBar Static { text-wrap: nowrap; text-overflow: ellipsis; }
    StatusBar #stato-dispositivo { width: 1fr; }
    StatusBar #stato-rete { width: auto; }
    """

    def __init__(self) -> None:
        super().__init__(id="barra-stato")
        self._left = Text("")
        self._right = Text("")
        self._device = Static(id="stato-dispositivo")
        self._network = Static(id="stato-rete")

    def compose(self) -> ComposeResult:
        yield self._device
        yield self._network

    def on_mount(self) -> None:
        state = getattr(self.app, "bar_state", None)
        if state is not None:
            self.show(state)

    def show(self, state: BarState) -> None:
        self._left = state.device_text()
        self._right = state.network_text()
        self._device.update(self._left)
        self._network.update(self._right)

    @property
    def plain(self) -> str:
        return f"{self._left.plain}  {self._right.plain}"


@dataclass(frozen=True)
class Key:
    """A key of the bottom bar: the chip text, what it does, the button id (``tasto-<name>``)."""

    key: str
    label: str
    action: str
    name: str


class KeyBar(Horizontal):
    """Bottom bar: every key is also a button, so the mouse reaches every action."""

    DEFAULT_CSS = """
    KeyBar {
        height: 1;
        background: #121821;
        padding: 0 1;
    }
    KeyBar Button {
        width: auto;
        min-width: 0;
        margin-right: 2;  /* GAP_X */
        background: #121821;
        color: #d5dde6;
    }
    KeyBar Button:hover {
        background: #1b2a3d;
    }
    """

    def __init__(self, keys: list[Key]) -> None:
        super().__init__(id="barra-tasti")
        self._keys = keys

    def compose(self) -> ComposeResult:
        for key in self._keys:
            yield Button(chip(key.key, key.label), id=f"tasto-{key.name}", action=key.action, compact=True)


CHIP = f"bold {CHIP_TEXT} on {ACCENT}"
CHIP_PAD = f"not bold {CHIP_TEXT} on {ACCENT}"  # its own run: blank, never trimmed away
GAP = "not bold"  # the blank between key and label, a run of its own too


def chip(key: str, label: str) -> Text:
    """``[ esc ] indietro``: the key in a box, one blank, the label.

    Every blank is in a run that has no glyph after it, so no terminal can
    drop it and glue the box to its label.
    """
    return Text.assemble((" ", CHIP_PAD), (f"{key}", CHIP), (" ", CHIP_PAD), (" ", GAP), (label, ""))


QUIT_KEY = Key("q", "esci", "app.quit", "esci")
LOG_KEY = Key("l", "log", "app.log", "log")
BACK_KEY = Key("esc", "indietro", "app.back", "indietro")


class BaseScreen(Screen):
    """A screen with the status bar on top and its keys at the bottom."""

    KEYS: list[Key] = [LOG_KEY, QUIT_KEY]

    def compose(self) -> ComposeResult:
        yield StatusBar()
        yield from self.compose_body()
        yield KeyBar(self.KEYS)

    def compose_body(self) -> ComposeResult:
        yield from ()

    def on_screen_resume(self) -> None:
        state = getattr(self.app, "bar_state", None)
        if state is not None:
            for bar in self.query(StatusBar):
                bar.show(state)
