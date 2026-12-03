"""Connection screen: looking for the device, none found, busy port, several devices, lost."""

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Button, Static

from tlk.transport import DeviceCandidate
from tlk.tui.bars import ACCENT, DIM, ERR, GAP_Y, QUIT_KEY, BaseScreen, Key

CHECKS = (
    "Controlla:\n"
    "  • il cavo USB: alcuni cavi portano solo la corrente, non i dati\n"
    "  • che il dispositivo sia acceso\n"
    "  • su Windows, che il driver USB di Teltonika sia installato\n"
    "  • che la porta non sia occupata da un altro programma "
    "(il Configurator di Teltonika, un altro tlk, screen)"
)

_TITLES = {
    "cerco": "Cerco il dispositivo…",
    "nessuno": "Nessun dispositivo trovato",
    "occupata": "La porta è occupata",
    "piu": "Più dispositivi collegati: scegli quale usare",
    "perso": "Collegamento perso",
    "errore": "Non riesco a collegarmi",
}


class ConnectScreen(BaseScreen):
    """What to check when no device answers; the list when there are several.

    ``state``: ``cerco``, ``nessuno``, ``occupata``, ``piu``, ``perso``, ``errore``.
    """

    KEYS = [Key("r", "riprova", "screen.retry", "riprova"), QUIT_KEY]
    BINDINGS = [Binding("r", "retry", "riprova", show=False)]

    DEFAULT_CSS = f"""
    ConnectScreen #collegamento-corpo {{
        padding: 1 3;
        height: 1fr;
    }}
    ConnectScreen #collegamento-titolo {{ text-style: bold; color: {ACCENT}; margin-bottom: {GAP_Y}; }}
    ConnectScreen #collegamento-messaggio {{ margin-bottom: {GAP_Y}; }}
    ConnectScreen #collegamento-controlli {{ color: #d5dde6; margin-bottom: {GAP_Y}; }}
    ConnectScreen #collegamento-dispositivi {{ height: auto; }}
    ConnectScreen #collegamento-dispositivi Button {{ width: auto; min-width: 30; margin-bottom: {GAP_Y}; }}
    ConnectScreen #riprova {{ width: auto; }}
    """

    def __init__(self, state: str = "cerco", message: str = "", devices: list[DeviceCandidate] | None = None):
        super().__init__(id="collegamento")
        self.state = state
        self._message = message
        self._devices = list(devices or [])
        self._texts: list[str] = []
        self.show(state, message, devices)

    def compose_body(self) -> ComposeResult:
        with Vertical(id="collegamento-corpo"):
            yield Static(id="collegamento-titolo")
            yield Static(id="collegamento-messaggio")
            yield Static(id="collegamento-controlli")
            yield Vertical(id="collegamento-dispositivi")
            yield Button("Riprova", id="riprova", variant="primary")

    def on_mount(self) -> None:
        self._draw()

    def show(self, state: str, message: str = "", devices: list[DeviceCandidate] | None = None) -> None:
        """Change what the screen says. Widgets are only updated or hidden, never removed."""
        self.state = state
        self._message = message
        self._devices = list(devices or [])
        title = _TITLES.get(state, _TITLES["errore"])
        checks = CHECKS if state in ("nessuno", "perso", "errore") else ""
        self._texts = [title, message, checks, *(f"{d.port} {d.description}" for d in self._devices)]
        if self.is_mounted:
            self._draw()

    def _draw(self) -> None:
        state = self.state
        title, message, checks = self._texts[:3] if self._texts else (_TITLES["cerco"], "", "")
        self.query_one("#collegamento-titolo", Static).update(Text(title))
        style = ERR if state in ("perso", "errore", "occupata") else DIM
        self.query_one("#collegamento-messaggio", Static).update(Text(message, style=style))
        self.query_one("#collegamento-controlli", Static).update(Text(checks))
        box = self.query_one("#collegamento-dispositivi", Vertical)
        buttons = list(box.query(Button))
        new = []
        for i, device in enumerate(self._devices):
            label = Text(f"{device.port}  {device.description}".rstrip())
            if i < len(buttons):
                buttons[i].label = label
                buttons[i].name = device.port
                buttons[i].display = True
            else:
                new.append(Button(label, id=f"dispositivo-{i}", name=device.port))
        for button in buttons[len(self._devices):]:
            button.display = False
        if new:
            box.mount_all(new)
        retry = self.query_one("#riprova", Button)
        retry.label = "Ricollega" if state == "perso" else "Riprova"
        retry.display = state != "cerco"

    @property
    def plain(self) -> str:
        return "\n".join(self._texts)

    def action_retry(self) -> None:
        if self.state != "cerco":
            self.app.connect()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if button.id == "riprova":
            event.stop()
            self.action_retry()
        elif button.id and button.id.startswith("dispositivo-") and button.name:
            event.stop()
            self.app.connect_port(button.name)
