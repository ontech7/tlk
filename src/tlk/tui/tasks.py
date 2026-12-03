"""Tasks screen (variant C, the home): the guided tasks.

Stable names: ``TasksScreen`` (screen id ``compiti``), the list
``#compiti-elenco`` with options ``compito-<n>`` and the panel container
``#compiti-dettaglio``, where each task shows its panel
(``#compito-server``, ``#compito-profilo``, ``#compito-backup``,
``#compito-ripristino``, ``#compito-diagnosi``, ``#compito-esito``).

Serial I/O runs only in thread workers started by ``run_job`` (shared with
the expert screen, ``tlk.tui.jobs``): one at a time, with the menu and the
panel buttons disabled meanwhile. Every write goes through a confirmation
with the list of changes, then ``write_config`` (backup, write, readback),
then the outcome panel; after a readback mismatch the outcome offers to
restore the backup just made.

Server presets are not in the code: they come from ``server.yaml`` in the
data folder (a list of ``{nome, server, porta, protocollo, nota?}``).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.geometry import Size
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Input, OptionList, ProgressBar, Select, Static
from textual.message import Message
from textual.widgets.option_list import Option

from tlk.cfgfile import backup_path, cfg_from_device, read_cfg, write_cfg
from tlk.diagnosis import VODAFONE_2G_APN, VODAFONE_OPERATOR, Finding
from tlk.errors import ConnectionLost, InvalidValue, ReadbackMismatch, TlkError
from tlk.guided import (
    DiagnosisOutcome,
    RestorePlan,
    finish_diagnosis,
    model_check,
    plan_restore,
    protected,
    restore_pending,
    specs_for,
)
from tlk.metadata.params import ParamSpec, same_value, validate
from tlk.metadata.store import data_dir
from tlk.profiles import Profile, diff, italian_names, load_profile
from tlk.session import DeviceSession, WriteReport
from tlk.tui.bars import (
    ACCENT,
    CHIP_TEXT,
    DIM,
    ERR,
    GAP_X,
    GAP_Y,
    LOG_KEY,
    OK,
    QUIT_KEY,
    WARN,
    BaseScreen,
    Key,
)
from tlk.tui.jobs import (
    BACKUP_NOTES,
    BUSY_MESSAGE,
    NO_DEVICE,
    DeviceJobs,
    busy_text,
    call,
    plural,
    write_label,
)
from tlk.tui.writeflow import (
    ConfirmScreen,
    DiffTable,
    FilePickerScreen,
    Row,
    outcome_text,
)

TASKS: list[tuple[str, str, str]] = [
    ("1", "Collega a un server", "APN, server, porta"),
    ("2", "Applica un profilo", ""),
    ("3", "Confronta con un profilo", ""),
    ("4", "Backup e ripristino", ""),
    ("5", "Perché non si collega?", "diagnosi"),
    ("6", "Log in diretta", ""),
    ("9", "Modalità esperto", "tutti gli ID"),
]

DIAGNOSIS_SECONDS = 60  # how long the diagnosis listens to the log
DIAGNOSIS_TICK = 0.2
SERVER_FILE = "server.yaml"
PROFILES_FOLDER = "profili"
BACKUP_FOLDER = "backup"
# Tasks 1 and 2 without the model's metadata: they read and show, they do not write.
NO_METADATA_WRITE = (
    "Metadati del modello mancanti: posso leggere e mostrarti le differenze, ma da qui non "
    "scrivo. Importa il Configurator con «tlk importa-configurator <zip>»; backup e "
    "ripristino restano disponibili, e la modalità esperto scrive controllando solo i caratteri."
)
NO_METADATA = "senza-metadati"  # class of a write button disabled for missing metadata
SIM_IDS_SKIPPED = (
    "I parametri della SIM e del singolo dispositivo (APN, Bluetooth, numeri di telefono) "
    "non verranno scritti."
)


def _label(pid: int, names: dict[int, str]) -> str:
    return names.get(pid) or f"Parametro {pid}"


def _start_folder(name: str) -> Path:
    folder = data_dir() / name
    return folder if folder.is_dir() else Path.home()


# --- server presets and APN hints ---------------------------------------------------------


@dataclass(frozen=True)
class Preset:
    nome: str
    server: str
    porta: int
    protocollo: int
    nota: str = ""


def load_presets() -> tuple[list[Preset], str | None]:
    """The presets of ``server.yaml`` and, if the file is unusable, why (Italian)."""
    path = data_dir() / SERVER_FILE
    if not path.is_file():
        return [], None
    fix = "correggilo per avere i pulsanti dei server."
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return [], f"Il file {path} non si legge come YAML: {fix}"
    if data is None or data == []:
        return [], f"Il file {path} è vuoto: aggiungi i tuoi server (nome, server, porta, protocollo)."
    if not isinstance(data, list):
        return [], f"Il file {path} deve essere un elenco di server: {fix}"
    presets = []
    for n, item in enumerate(data, 1):
        reason = _preset_problem(item)
        if reason:
            return [], f"Nel file {path} il server n. {n} non è valido ({reason}): {fix}"
        nota = item.get("nota")
        presets.append(
            Preset(
                nome=item["nome"].strip(),
                server=item["server"].strip(),
                porta=item["porta"],
                protocollo=item.get("protocollo", 0),
                nota=nota.strip() if isinstance(nota, str) else "",
            )
        )
    return presets, None


def _preset_problem(item: object) -> str | None:
    if not isinstance(item, dict):
        return "serve nome, server, porta e protocollo"
    for key in ("nome", "server"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            return f"manca «{key}»"
    porta = item.get("porta")
    if isinstance(porta, str):
        return "la porta va scritta come numero, senza virgolette"
    if type(porta) is not int or not 0 <= porta <= 65535:
        return "la porta deve essere un numero da 0 a 65535"
    protocollo = item.get("protocollo", 0)
    if type(protocollo) is not int or protocollo not in (0, 1):
        return "il protocollo è 0 (TCP) o 1 (UDP)"
    try:
        validate(None, item["server"])
    except InvalidValue:
        return "il server contiene caratteri che il dispositivo non gestisce"
    return None


@dataclass(frozen=True)
class ApnHint:
    operator: str
    apn: str
    note: str


# Known APN pitfalls by operator code (from the status): text of our own.
APN_HINTS: dict[int, ApnHint] = {
    VODAFONE_OPERATOR: ApnHint(
        "Vodafone IT",
        VODAFONE_2G_APN,
        f"in 2G vuole «{VODAFONE_2G_APN}»: «mobile.vodafone.it» viene rifiutato (causa 3105).",
    ),
}
GENERIC_APN_NOTE = (
    "L'APN dipende dalla SIM: chiedilo all'operatore (utente e password spesso restano vuoti)."
)


# --- panels ------------------------------------------------------------------------------------


class TaskPanel(VerticalScroll):
    """A task in the detail area: title, notice line, its own widgets."""

    DEFAULT_CSS = f"""
    TaskPanel {{ height: 1fr; padding: 0 1 1 1; }}
    TaskPanel .titolo {{ text-style: bold; color: {ACCENT}; }}
    TaskPanel .spiega {{ color: {DIM}; margin-bottom: {GAP_Y}; }}
    TaskPanel #avviso-compito {{ height: auto; margin-top: {GAP_Y}; }}
    TaskPanel .pulsanti {{ height: auto; margin-top: {GAP_Y}; }}
    TaskPanel .pulsanti Button {{ margin-right: {GAP_X}; }}
    TaskPanel DiffTable {{ height: auto; max-height: 24; margin-top: {GAP_Y}; }}
    """

    @property
    def tasks(self) -> TasksScreen:
        screen = self.screen
        assert isinstance(screen, TasksScreen)
        return screen

    def header(self, title: str, explanation: str) -> ComposeResult:
        yield Static(Text(title), classes="titolo")
        yield Static(Text(explanation), classes="spiega")

    def notice(self) -> Static:
        return Static("", id="avviso-compito")

    def say(self, text: str, style: str = ERR) -> None:
        found = self.query("#avviso-compito")
        if found:
            found.first(Static).update(Text(text, style=style))
        elif text:
            self.notify(text, severity="error" if style == ERR else "information")

    def has_changes(self) -> bool:
        """Edits not written yet (leaving asks first)."""
        return False

    @property
    def task_number(self) -> str | None:
        """The menu item of this task (highlighted while it is open); None: keep the current one."""
        return None

    def set_busy(self, busy: bool) -> None:
        for button in self.query(Button):
            if not button.has_class("sempre"):
                # A write button without metadata stays disabled after a job.
                button.disabled = busy or button.has_class(NO_METADATA)


# --- 1: collega a un server -------------------------------------------------------------------


class SpacedCheckbox(Checkbox):
    """A checkbox whose box never touches its label: two blanks between them."""

    def render(self) -> Content:
        label = self._label.stylize_before(self.get_visual_style("toggle--label"))
        return Content.assemble(self._button, Content("  "), label, Content(" "))

    def get_content_width(self, container: Size, viewport: Size) -> int:
        return super().get_content_width(container, viewport) + 1


@dataclass(frozen=True)
class _Field:
    name: str
    pid: int
    label: str
    strip: bool  # surrounding spaces are a mistake (not for user and password)


SERVER_FIELDS = (
    _Field("apn", 2001, "APN", True),
    _Field("utente", 2002, "Utente APN", False),
    _Field("password", 2003, "Password APN", False),
    _Field("server", 2004, "Server", True),
    _Field("porta", 2005, "Porta", True),
)
PROTOCOL_ID = 2006
PROTOCOLS = [("TCP", "0"), ("UDP", "1")]
_FIELDS_BY_NAME = {f.name: f for f in SERVER_FIELDS}


class ServerPanel(TaskPanel):
    BINDINGS = [Binding("w", "write", "scrivi", show=False)]

    DEFAULT_CSS = f"""
    ServerPanel .campo {{ height: 3; margin-top: {GAP_Y}; }}
    ServerPanel .campo-nome {{ width: 14; padding-top: 1; }}
    ServerPanel .campo Input, ServerPanel .campo Select {{ width: 1fr; max-width: 48; }}
    ServerPanel .campo-errore {{ height: auto; padding-left: 14; color: {ERR}; display: none; }}
    ServerPanel #preset-pulsanti {{ height: auto; }}
    ServerPanel #preset-pulsanti Button {{ margin-right: {GAP_X}; }}
    ServerPanel #preset-suggerimento {{ color: {DIM}; }}
    ServerPanel #preset-avviso {{ color: {WARN}; }}
    ServerPanel #nota-apn {{ color: {WARN}; margin-top: {GAP_Y}; height: auto; }}
    ServerPanel #nota-apn.-ok {{ color: {DIM}; }}
    ServerPanel #mostra-credenziali {{ margin-top: {GAP_Y}; }}
    """

    @property
    def task_number(self) -> str | None:
        return "1"

    def __init__(self) -> None:
        super().__init__(id="compito-server")
        self.presets, self.presets_error = load_presets()
        self.original: dict[int, str] = {}
        self.loaded = False
        self.specs: dict[int, ParamSpec] | None = None

    def compose(self) -> ComposeResult:
        yield from self.header(
            "Collega a un server",
            "APN della SIM, server e porta del tuo server. Scrivo solo i campi che cambi.",
        )
        if self.presets:
            with Horizontal(id="preset-pulsanti"):
                for n, preset in enumerate(self.presets, 1):
                    button = Button(
                        Text(f"{preset.nome} ({preset.porta})"), id=f"preset-{n}", compact=True
                    )
                    button.tooltip = Text(preset.nota or f"{preset.server}:{preset.porta}")
                    yield button
        elif self.presets_error:
            yield Static(Text(self.presets_error), id="preset-avviso")
        else:
            yield Static(
                Text(
                    f"Per avere i pulsanti dei tuoi server metti un file {SERVER_FILE} in "
                    f"{data_dir()} (elenco di nome, server, porta, protocollo)."
                ),
                id="preset-suggerimento",
            )
        yield Static("", id="nota-apn")
        with Horizontal(classes="pulsanti", id="apn-suggerimenti"):
            yield Button("Usa l'APN suggerito", id="apn-suggerito", compact=True)
        for field in SERVER_FIELDS:
            with Horizontal(classes="campo"):
                yield Static(field.label, classes="campo-nome")
                yield Input(
                    id=f"campo-{field.name}",
                    password=field.name in ("utente", "password"),
                    disabled=True,
                )
            # Right under its field: it fits whatever the terminal width.
            yield Static("", id=f"errore-{field.name}", classes="campo-errore")
        with Horizontal(classes="campo"):
            yield Static("Protocollo", classes="campo-nome")
            yield Select(PROTOCOLS, id="campo-protocollo", disabled=True)
        yield SpacedCheckbox("Mostra utente e password", id="mostra-credenziali")
        yield self.notice()
        with Horizontal(classes="pulsanti"):
            yield Button("Scrivi le modifiche", id="scrivi", variant="primary")
            yield Button("Rileggi dal dispositivo", id="rileggi")

    def on_mount(self) -> None:
        info = self.tasks.device_info
        self.specs = specs_for(info) if info is not None else None
        if self.specs is None:
            write = self.query_one("#scrivi", Button)
            write.add_class(NO_METADATA)
            write.disabled = True
            write.tooltip = NO_METADATA_WRITE
            self.say(NO_METADATA_WRITE, style=WARN)
        self._show_apn_hint()
        self.read()

    def read(self) -> None:
        self.tasks.run_job("Leggo la configurazione…", lambda s: s.read_config(), self.fill)

    def fill(self, config: dict[int, str]) -> None:
        self.loaded = False  # no validation while the values are put in
        self.original = {}
        for field in SERVER_FIELDS:
            box = self.query_one(f"#campo-{field.name}", Input)
            value = config.get(field.pid)
            if value is None:
                box.disabled = True
                self._error(field.name, "Il dispositivo non ha questo parametro.")
                continue
            self.original[field.pid] = value
            box.value = value
            box.disabled = False
            self._error(field.name, "")
        select = self.query_one("#campo-protocollo", Select)
        current = config.get(PROTOCOL_ID)
        if current is not None:
            self.original[PROTOCOL_ID] = current
            options = list(PROTOCOLS)
            if current not in {value for _, value in PROTOCOLS}:
                options.append((f"Altro ({current})", current))
            select.set_options(options)
            select.value = current
            select.disabled = False
        self.loaded = True
        self._show_apn_hint()

    def _show_apn_hint(self) -> None:
        operator = self.tasks.device_status_operator()
        hint = APN_HINTS.get(operator) if operator is not None else None
        note = self.query_one("#nota-apn", Static)
        suggestions = self.query_one("#apn-suggerimenti")
        if hint is None:
            note.remove_class("-ok")
            note.update(Text(GENERIC_APN_NOTE))
            suggestions.display = False
            return
        apn = self.query_one("#campo-apn", Input).value.strip() if self.loaded else ""
        if apn.lower() == hint.apn.lower():
            note.update(Text(f"APN già corretto per {hint.operator} in 2G."))
            note.add_class("-ok")
            suggestions.display = False
            return
        note.remove_class("-ok")
        note.update(Text(f"Operatore {hint.operator}: {hint.note}"))
        suggestions.display = True
        self.query_one("#apn-suggerito", Button).label = Text(f"Usa {hint.apn}")

    # --- values and validation ---

    def _value(self, field: _Field) -> str:
        value = self.query_one(f"#campo-{field.name}", Input).value
        return value.strip() if field.strip else value

    def _problem(self, field: _Field) -> str | None:
        value = self._value(field)
        if field.name == "porta" and not (value.isascii() and value.isdigit() and int(value) <= 65535):
            return "La porta è un numero da 0 a 65535."
        spec = self.specs.get(field.pid) if self.specs else None
        try:
            validate(spec, value)
        except InvalidValue as exc:
            return exc.message
        return None

    def _error(self, name: str, text: str) -> None:
        line = self.query_one(f"#errore-{name}", Static)
        line.update(Text(text))
        line.display = bool(text)

    def on_input_changed(self, event: Input.Changed) -> None:
        name = (event.input.id or "").removeprefix("campo-")
        field = _FIELDS_BY_NAME.get(name)
        if field is not None and self.loaded and not event.input.disabled:
            self._error(name, self._problem(field) or "")
            if name == "apn":
                self._show_apn_hint()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        for name in ("utente", "password"):
            self.query_one(f"#campo-{name}", Input).password = not event.value

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id or ""
        if button.startswith("preset-"):
            event.stop()
            self._apply_preset(self.presets[int(button.removeprefix("preset-")) - 1])
        elif button == "apn-suggerito":
            event.stop()
            operator = self.tasks.device_status_operator()
            hint = APN_HINTS.get(operator) if operator is not None else None
            if hint is not None and self.loaded:
                self.query_one("#campo-apn", Input).value = hint.apn
        elif button == "scrivi":
            event.stop()
            self.action_write()
        elif button == "rileggi":
            event.stop()
            self.read()

    def _apply_preset(self, preset: Preset) -> None:
        if not self.loaded:
            self.say("Aspetta che la configurazione sia letta.")
            return
        self.query_one("#campo-server", Input).value = preset.server
        self.query_one("#campo-porta", Input).value = str(preset.porta)
        select = self.query_one("#campo-protocollo", Select)
        if not select.disabled:
            select.value = str(preset.protocollo)
        self.say(f"Valori di «{preset.nome}» inseriti: controlla e premi Scrivi.", style=ACCENT)

    def _changes(self) -> dict[int, str]:
        """The fields that differ from the device (as typed, not yet validated)."""
        if not self.loaded:
            return {}
        changes = {
            field.pid: self._value(field)
            for field in SERVER_FIELDS
            if field.pid in self.original and self._value(field) != self.original[field.pid]
        }
        select = self.query_one("#campo-protocollo", Select)
        if PROTOCOL_ID in self.original and isinstance(select.value, str):
            if select.value != self.original[PROTOCOL_ID]:
                changes[PROTOCOL_ID] = select.value
        return changes

    def has_changes(self) -> bool:
        """A field differs from the device once validated (``05070`` is still ``5070``)."""
        for pid, value in self._changes().items():
            spec = self.specs.get(pid) if self.specs else None
            try:
                if not same_value(spec, self.original.get(pid), validate(spec, value)):
                    return True
            except InvalidValue:
                return True  # something the user typed, not yet valid
        return False

    def action_write(self) -> None:
        if not self.loaded or self.tasks.busy:
            return
        if self.specs is None:
            self.say(NO_METADATA_WRITE, style=WARN)
            return
        problems = []
        for field in SERVER_FIELDS:
            if field.pid in self.original:
                problem = self._problem(field)
                self._error(field.name, problem or "")
                if problem:
                    problems.append(field.name)
        if problems:
            self.say("Correggi i campi segnati in rosso: non ho scritto niente.")
            self.query_one(f"#campo-{problems[0]}", Input).focus()
            return
        changes = self._changes()
        if not changes:
            self.say("Nessuna modifica: i campi hanno già i valori del dispositivo.", style=ACCENT)
            return
        typed = set(changes)  # what the user typed may be shown back (never the password)
        names = italian_names()
        rows = [
            Row.make(pid, _label(pid, names), self.original.get(pid), value, typed)
            for pid, value in changes.items()
        ]
        self.say("")
        self.tasks.confirm_write(rows, title="Scrivo queste modifiche?", typed=typed)


# --- 2 and 3: profili ---------------------------------------------------------------------------


class ProfilePanel(TaskPanel):
    """Apply (``write=True``) or only compare a profile: the same differences table."""

    BINDINGS = [Binding("w", "write", "scrivi", show=False)]

    DEFAULT_CSS = """
    ProfilePanel #profilo-riepilogo { height: auto; margin-top: 1; }
    ProfilePanel #profilo-tabella { height: auto; }
    """

    @property
    def task_number(self) -> str | None:
        return "2" if self.write else "3"

    def __init__(self, write: bool) -> None:
        super().__init__(id="compito-profilo")
        self.write = write

    def compose(self) -> ComposeResult:
        if self.write:
            yield from self.header(
                "Applica un profilo",
                "Scegli un file profilo: ti mostro i parametri diversi da quelli sul dispositivo, "
                "togli la spunta a quelli da non scrivere, poi scrivi.",
            )
        else:
            yield from self.header(
                "Confronta con un profilo",
                "Scegli un file profilo: ti mostro i parametri diversi da quelli sul dispositivo. "
                "Non scrivo niente.",
            )
        with Horizontal(classes="pulsanti"):
            yield Button("Scegli un profilo…", id="scegli-profilo", variant="primary")
        yield self.notice()
        yield Static("", id="profilo-riepilogo")
        yield Vertical(id="profilo-tabella")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "scegli-profilo":
            event.stop()
            self.app.push_screen(
                FilePickerScreen(
                    "Scegli un profilo", _start_folder(PROFILES_FOLDER), (".yaml", ".yml")
                ),
                self.load,
            )
        elif event.button.id == "scrivi":
            event.stop()
            self.action_write()

    async def load(self, path: Path | None) -> None:
        if path is None:
            return
        await self._clear()
        info = self.tasks.device_info
        if info is None:
            self.say(NO_DEVICE)
            return
        try:
            profile = load_profile(path)
            warnings = model_check(profile.modello, info)
        except TlkError as exc:
            self.say(exc.message)
            return
        self.say("\n".join(warnings), style=WARN)
        self.tasks.run_job(
            "Leggo la configurazione…",
            lambda s: s.read_config(),
            lambda config: self.fill(profile, path, config),
        )

    async def _clear(self) -> None:
        self.say("")
        self.query_one("#profilo-riepilogo", Static).update("")
        await self.query_one("#profilo-tabella").remove_children()

    async def fill(self, profile: Profile, path: Path, config: dict[int, str]) -> None:
        info = self.tasks.device_info
        specs = specs_for(info) if info is not None else None
        changes = diff(config, profile.parametri, italian_names(), specs)
        rows = [
            Row.make(
                c.id,
                c.label,
                c.current,
                c.target,
                include=c.current is not None,
                writable=c.current is not None,
                note="" if c.current is not None else "non c'è sul dispositivo",
            )
            for c in changes
        ]
        same = len(profile.parametri) - len(changes)
        summary = Text()
        summary.append(f"Profilo: {path.name}", style="bold")
        if profile.nome:
            summary.append(f" ({profile.nome})")
        summary.append(
            f"\n{plural(len(changes))} divers{'o' if len(changes) == 1 else 'i'}, "
            f"{same} ugual{'e' if same == 1 else 'i'} a quelli sul dispositivo."
        )
        writable = specs is not None
        if not writable:
            summary.append(
                f"\n{NO_METADATA_WRITE}"
                if self.write
                else "\nMetadati del modello mancanti: confronto i valori come testo.",
                style=WARN,
            )
        self.query_one("#profilo-riepilogo", Static).update(summary)
        box = self.query_one("#profilo-tabella")
        await box.remove_children()
        if not rows:
            return
        widgets: list[Widget] = [DiffTable(rows)]
        if self.write:
            widgets.append(Static(Text("\n".join(BACKUP_NOTES)), classes="spiega"))
            button = Button(
                write_label(len([r for r in rows if r.include])),
                id="scrivi",
                variant="primary",
                disabled=not writable,
                classes="" if writable else NO_METADATA,
            )
            if not writable:
                button.tooltip = NO_METADATA_WRITE
            widgets.append(Horizontal(button, classes="pulsanti"))
        await box.mount_all(widgets)

    def on_diff_table_toggled(self, event: DiffTable.Toggled) -> None:
        for button in self.query("#scrivi").results(Button):
            button.label = write_label(len(event.table.selected()))

    def action_write(self) -> None:
        tables = self.query(DiffTable)
        if not self.write or not tables or self.tasks.busy:
            return
        if not self.tasks.has_specs():
            self.say(NO_METADATA_WRITE, style=WARN)
            return
        rows = tables.first(DiffTable).selected()
        if not rows:
            self.say("Nessun parametro selezionato: non c'è niente da scrivere.", style=ACCENT)
            return
        self.say("")
        self.tasks.confirm_write(rows, title="Applico il profilo: scrivo queste modifiche?", typed=set())


# --- 4: backup e ripristino ---------------------------------------------------------------------


class BackupPanel(TaskPanel):
    DEFAULT_CSS = """
    BackupPanel #backup-esito { height: auto; margin-top: 1; }
    """

    @property
    def task_number(self) -> str | None:
        return "4"

    def __init__(self) -> None:
        super().__init__(id="compito-backup")

    def compose(self) -> ComposeResult:
        yield from self.header(
            "Backup e ripristino",
            "Il backup è tutta la configurazione in un file .cfg, che si apre anche con il "
            "Configurator. Il ripristino ti mostra le differenze prima di scrivere.",
        )
        with Horizontal(classes="pulsanti"):
            yield Button("Salva un backup", id="salva-backup", variant="primary")
            yield Button("Ripristina un backup…", id="ripristina-da-file")
        yield self.notice()
        yield Static("", id="backup-esito")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "salva-backup":
            event.stop()
            self.query_one("#backup-esito", Static).update("")
            self.tasks.run_job("Leggo la configurazione per il backup…", _save_backup, self._saved)
        elif event.button.id == "ripristina-da-file":
            event.stop()
            self.app.push_screen(
                FilePickerScreen(
                    "Scegli il backup da ripristinare", _start_folder(BACKUP_FOLDER), (".cfg",)
                ),
                self._chosen,
            )

    def _saved(self, result: tuple[Path, int]) -> None:
        path, count = result
        text = Text()
        text.append("Backup salvato", style=f"bold {OK}")
        text.append(f" ({count} parametri) in:\n{path}")
        self.query_one("#backup-esito", Static).update(text)

    async def _chosen(self, path: Path | None) -> None:
        if path is not None:
            await self.tasks.start_restore(path)


def _save_backup(session: DeviceSession) -> tuple[Path, int]:
    info = session.info()
    config = session.read_config()
    path = backup_path(info, datetime.now())
    write_cfg(path, cfg_from_device(info, config))
    return path, len(config)


class RestorePanel(TaskPanel):
    BINDINGS = [Binding("w", "write", "scrivi", show=False)]

    DEFAULT_CSS = """
    RestorePanel #ripristino-riepilogo { height: auto; }
    RestorePanel #ripristino-tabella { height: auto; }
    """

    @property
    def task_number(self) -> str | None:
        return "4"

    def __init__(self, path: Path, plan: RestorePlan) -> None:
        super().__init__(id="compito-ripristino")
        self.path = path
        self.plan = plan

    def compose(self) -> ComposeResult:
        yield from self.header(
            "Ripristina un backup",
            "Ti mostro i parametri del file diversi da quelli sul dispositivo: togli la spunta a "
            "quelli da non scrivere, poi scrivi.",
        )
        yield Static(Text(f"File: {self.path}"), id="ripristino-riepilogo")
        yield self.notice()
        yield Vertical(id="ripristino-tabella")

    def on_mount(self) -> None:
        self.tasks.run_job("Leggo la configurazione…", lambda s: s.read_config(), self.fill)

    async def fill(self, config: dict[int, str]) -> None:
        plan = self.plan
        info = self.tasks.device_info
        pending, ignored = restore_pending(plan, config, specs_for(info) if info is not None else None)
        names = italian_names()
        rows = [
            Row.make(pid, _label(pid, names), config.get(pid), value)
            for pid, value in sorted(pending.items())
        ]
        summary = Text()
        summary.append(f"File: {self.path}\n", style="bold")
        if plan.same_device:
            summary.append(
                f"Il file è di questo dispositivo (IMEI che finisce per {plan.file_imei}).\n", style=OK
            )
        else:
            summary.append(
                f"{plan.imei_reason} Prima di scrivere ti chiedo una seconda conferma.\n", style=WARN
            )
        if plan.excluded:
            summary.append(
                "Non scritti perché della SIM o del singolo dispositivo: "
                + ", ".join(str(pid) for pid in plan.excluded)
                + "\n",
                style=WARN,
            )
        if ignored:
            summary.append(
                "Nel file ma non nel dispositivo, ignorati: " + ", ".join(map(str, ignored)) + "\n",
                style=DIM,
            )
        if rows:
            summary.append(f"{plural(len(rows))} divers{'o' if len(rows) == 1 else 'i'} dal file.")
        else:
            summary.append("Nessuna differenza: il dispositivo ha già i valori del file.", style=OK)
        self.query_one("#ripristino-riepilogo", Static).update(summary)
        box = self.query_one("#ripristino-tabella")
        await box.remove_children()
        if rows:
            await box.mount_all(
                [
                    DiffTable(rows),
                    Static(Text("\n".join(BACKUP_NOTES)), classes="spiega"),
                    Horizontal(
                        Button(write_label(len(rows)), id="scrivi", variant="primary"),
                        classes="pulsanti",
                    ),
                ]
            )

    def on_diff_table_toggled(self, event: DiffTable.Toggled) -> None:
        for button in self.query("#scrivi").results(Button):
            button.label = write_label(len(event.table.selected()))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "scrivi":
            event.stop()
            self.action_write()

    def action_write(self) -> None:
        tables = self.query(DiffTable)
        if not tables or self.tasks.busy:
            return
        rows = tables.first(DiffTable).selected()
        if not rows:
            self.say("Nessun parametro selezionato: non c'è niente da scrivere.", style=ACCENT)
            return
        self.say("")
        warning = None
        if not self.plan.same_device:
            warning = f"{self.plan.imei_reason} {SIM_IDS_SKIPPED} Vuoi ripristinarlo lo stesso?"
        self.tasks.confirm_write(
            rows,
            title="Ripristino il backup: scrivo queste modifiche?",
            typed=set(),
            imei_warning=warning,
        )


# --- outcome of a write -------------------------------------------------------------------------


class OutcomePanel(TaskPanel):
    """The outcome of a write; its buttons ask the screen that shows it (tasks or expert)."""

    class RestoreRequested(Message):
        """«Ripristina il backup appena fatto»."""

        def __init__(self, path: Path) -> None:
            super().__init__()
            self.path = path

    class CloseRequested(Message):
        """«Chiudi»."""

    DEFAULT_CSS = """
    OutcomePanel #esito-testo { height: auto; }
    """

    def __init__(
        self,
        report: WriteReport | None,
        error: TlkError | None,
        labels: dict[int, str],
        typed: set[int],
    ) -> None:
        super().__init__(id="compito-esito")
        self.report = report
        self.error = error
        self._text = outcome_text(report, error, labels, typed)

    def compose(self) -> ComposeResult:
        yield Static(Text("Esito della scrittura"), classes="titolo")
        yield Static(self._text, id="esito-testo")
        yield self.notice()
        with Horizontal(classes="pulsanti"):
            if isinstance(self.error, ReadbackMismatch) and self.report and self.report.backup:
                yield Button(
                    "Ripristina il backup appena fatto", id="ripristina-backup", variant="warning"
                )
            yield Button("Chiudi", id="esito-chiudi")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ripristina-backup" and self.report and self.report.backup:
            event.stop()
            self.post_message(self.RestoreRequested(self.report.backup))
        elif event.button.id == "esito-chiudi":
            event.stop()
            self.post_message(self.CloseRequested())


# --- 5: perché non si collega? ------------------------------------------------------------------

_MARKS = {"problema": ("PROBLEMA", ERR), "attenzione": ("ATTENZIONE", WARN), "ok": ("OK", OK)}


def findings_text(findings: list[Finding], warnings: list[str]) -> Text:
    """Findings with a coloured label (also in words: colour is never the only sign)."""
    text = Text()
    for finding in findings:
        label, colour = _MARKS[finding.severity]
        # Blanks in runs of their own (see bars.runs): the box never touches the title.
        text.append(" ", style=f"not bold {CHIP_TEXT} on {colour}")
        text.append(label, style=f"bold {CHIP_TEXT} on {colour}")
        text.append(" ", style=f"not bold {CHIP_TEXT} on {colour}")
        text.append(" ", style="not bold")
        text.append(f"{finding.title}\n", style=f"bold {colour}")
        text.append(f"{finding.detail}\n\n")
    for warning in warnings:
        text.append(f"Attenzione: {warning}\n", style=WARN)
    return text


class DiagnosisPanel(TaskPanel):
    DEFAULT_CSS = """
    DiagnosisPanel #diagnosi-avanzamento { height: auto; }
    DiagnosisPanel #diagnosi-tempo { height: auto; }
    DiagnosisPanel #diagnosi-risultati { height: auto; margin-top: 1; }
    """

    @property
    def task_number(self) -> str | None:
        return "5"

    def __init__(self) -> None:
        super().__init__(id="compito-diagnosi")
        self.seconds = float(DIAGNOSIS_SECONDS)
        self._cancel = threading.Event()
        self._started = 0.0
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield from self.header(
            "Perché non si collega?",
            f"Ascolto il log del dispositivo per {self.seconds:g} secondi, poi leggo stato e "
            "configurazione e ti dico cosa non va.",
        )
        yield ProgressBar(total=self.seconds, show_eta=False, id="diagnosi-avanzamento")
        yield Static("", id="diagnosi-tempo")
        with Horizontal(classes="pulsanti"):
            yield Button(
                "Interrompi", id="interrompi-diagnosi", classes="sempre", variant="warning",
                disabled=True,
            )
            yield Button("Ripeti", id="ripeti-diagnosi")
        yield self.notice()
        yield Static("", id="diagnosi-risultati")

    def on_mount(self) -> None:
        self.start()

    def start(self) -> None:
        self.say("")
        self.query_one("#diagnosi-risultati", Static).update("")
        self._cancel = threading.Event()
        cancel, seconds = self._cancel, self.seconds
        hold = self.tasks.hold_log_events

        def work(session: DeviceSession) -> DiagnosisOutcome | None:
            return _diagnose(session, hold, seconds, cancel)

        if self.tasks.run_job("Diagnosi in corso…", work, self._done, failed=self._failed):
            self._started = time.monotonic()
            self.query_one("#interrompi-diagnosi", Button).disabled = False
            self._timer = self.set_interval(DIAGNOSIS_TICK, self._tick)
            self._tick()

    def _tick(self) -> None:
        elapsed = time.monotonic() - self._started
        self.query_one(ProgressBar).update(progress=min(elapsed, self.seconds))
        tempo = self.query_one("#diagnosi-tempo", Static)
        if self._cancel.is_set():
            tempo.update(Text("Interrompo…"))
        elif elapsed < self.seconds:
            tempo.update(Text(f"Ascolto il log: {int(elapsed)} s su {self.seconds:g}"))
        else:
            # The listening is over: what follows (status, configuration) is not interruptible.
            tempo.update(Text("Leggo stato e configurazione…"))
            self.query_one("#interrompi-diagnosi", Button).disabled = True

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self.query_one("#interrompi-diagnosi", Button).disabled = True

    def _done(self, outcome: DiagnosisOutcome | None) -> None:
        self._stop_timer()
        results = self.query_one("#diagnosi-risultati", Static)
        tempo = self.query_one("#diagnosi-tempo", Static)
        if outcome is None:
            tempo.update("")
            results.update(Text("Diagnosi interrotta: nessun risultato.", style=DIM))
            return
        self.query_one(ProgressBar).update(progress=self.seconds)
        tempo.update(Text(f"Fatto: {len(outcome.events)} eventi del log letti.", style=DIM))
        results.update(findings_text(outcome.findings, outcome.warnings))

    def _failed(self, exc: BaseException, session: DeviceSession) -> bool:
        self._stop_timer()
        self.query_one("#diagnosi-tempo", Static).update("")
        return False  # the screen explains the error

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "interrompi-diagnosi":
            event.stop()
            self._cancel.set()
            self._tick()
        elif event.button.id == "ripeti-diagnosi":
            event.stop()
            if not self.tasks.busy:
                self.start()

    def on_unmount(self) -> None:
        self._cancel.set()  # never left listening (the app is closing, or the panel went)


def _diagnose(
    session: DeviceSession,
    hold: Callable[[DeviceSession], Callable[[], None]],
    seconds: float,
    cancel: threading.Event,
) -> DiagnosisOutcome | None:
    """Listen to the log for ``seconds`` (or until ``cancel``), then the findings. Worker thread."""
    info = session.info()
    is_protected = protected(session)
    release = hold(session)  # the device log is on while held
    try:
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0 and session.alive:
            if cancel.wait(min(DIAGNOSIS_TICK, remaining)):
                break
    finally:
        release()
    if not session.alive:
        raise ConnectionLost()  # the cable went: no point waiting for the deadline
    if cancel.is_set():
        session.log_off()
        return None
    outcome = finish_diagnosis(session, info, is_protected, read_config=True)
    session.log_off()  # without FMBX and on a protected device no request was made
    return outcome


# --- the screen ---------------------------------------------------------------------------------


class TasksScreen(DeviceJobs, BaseScreen):
    """«Cosa vuoi fare?»: the guided tasks, chosen with 1–9 or with a click."""

    KEYS = [
        Key("1–9", "scegli", "screen.choose_highlighted", "scegli"),
        Key("esc", "indietro", "screen.close_task", "indietro"),
        LOG_KEY,
        Key("9", "esperto", "app.expert", "esperto"),
        QUIT_KEY,
    ]
    BINDINGS = [
        *(Binding(number, f"choose('{number}')", show=False) for number, _, _ in TASKS),
        Binding("escape", "close_task", "indietro", show=False),
        Binding("left", "to_menu", "menu", show=False),  # from a button or a list; fields keep their own
    ]

    DEFAULT_CSS = f"""
    TasksScreen #compiti-corpo {{ height: 1fr; }}
    TasksScreen #compiti-menu {{ width: 52; border-right: solid #263140; padding: 1 0; }}
    TasksScreen #compiti-titolo {{ color: {DIM}; padding: 0 2 1 2; }}
    TasksScreen #compiti-elenco {{ border: none; background: #0b0f14; height: auto; }}
    TasksScreen #compiti-elenco > .option-list--option-highlighted {{
        background: #1b2a3d; color: #ffffff; text-style: bold;
    }}
    TasksScreen #compiti-destra {{ width: 1fr; padding: 1 2; }}
    TasksScreen #compiti-dettaglio {{ height: 1fr; }}
    TasksScreen #compiti-attesa {{ height: auto; color: {WARN}; }}
    """

    AUTO_FOCUS = "#compiti-elenco"

    def __init__(self) -> None:
        super().__init__(id="compiti")
        self.init_jobs()
        self.panel: TaskPanel | None = None
        self._panel_session: DeviceSession | None = None

    def compose_body(self) -> ComposeResult:
        options = []
        for number, title, note in TASKS:
            label = Text(f" {number}  {title}")
            if note:
                label.append(f" ({note})", style=DIM)
            options.append(Option(label, id=f"compito-{number}"))
        with Horizontal(id="compiti-corpo"):
            with Vertical(id="compiti-menu"):
                yield Static("COSA VUOI FARE?", id="compiti-titolo")
                yield OptionList(*options, id="compiti-elenco")
            with Vertical(id="compiti-destra"):
                with Vertical(id="compiti-dettaglio"):
                    yield _welcome()
                yield Static("", id="compiti-attesa")

    # --- device facts ---

    def device_status_operator(self) -> int | None:
        state = getattr(self.app, "bar_state", None)
        status = state.status if state is not None else None
        operator = status.operator if status is not None else None
        return operator if isinstance(operator, int) else None

    def has_specs(self) -> bool:
        info = self.device_info
        return info is not None and specs_for(info) is not None

    def hold_log_events(self, session: DeviceSession) -> Callable[[], None]:
        return self.app.hold_log_events(session)  # type: ignore[attr-defined]

    # --- choosing a task ---

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option.id:
            await self.action_choose(event.option.id.removeprefix("compito-"))

    async def action_choose_highlighted(self) -> None:
        elenco = self.query_one("#compiti-elenco", OptionList)
        if elenco.highlighted is not None:
            option = elenco.get_option_at_index(elenco.highlighted)
            if option.id:
                await self.action_choose(option.id.removeprefix("compito-"))

    async def action_choose(self, number: str) -> None:
        if self.device_held:
            self.notify(BUSY_MESSAGE, title="Compiti")
            return
        if number == "6":
            self.app.action_log()  # type: ignore[attr-defined]
            return
        if number == "9":
            self.app.action_expert()  # type: ignore[attr-defined]
            return
        if self.app.session is None:  # type: ignore[attr-defined]
            self.notify(NO_DEVICE, title="Compiti")
            return
        panels: dict[str, Callable[[], TaskPanel]] = {
            "1": ServerPanel,
            "2": lambda: ProfilePanel(write=True),
            "3": lambda: ProfilePanel(write=False),
            "4": BackupPanel,
            "5": DiagnosisPanel,
        }
        if number in panels:
            make = panels[number]
            await self.leave_then(lambda: self.show_panel(make()))

    async def show_panel(self, panel: TaskPanel | None) -> None:
        detail = self.query_one("#compiti-dettaglio")
        await detail.remove_children()
        self.panel = panel
        self._panel_session = self.app.session  # type: ignore[attr-defined]
        await detail.mount(panel if panel is not None else _welcome())
        menu = self.query_one("#compiti-elenco", OptionList)
        number = panel.task_number if panel is not None else None
        if number is not None:
            # The menu shows which task is open (not the first item, or the last one hovered).
            menu.highlighted = menu.get_option_index(f"compito-{number}")
        if panel is None:
            menu.focus()

    def action_to_menu(self) -> None:
        """← from a panel's widget: the focus goes back to the menu, the task stays open."""
        menu = self.query_one("#compiti-elenco", OptionList)
        if not menu.disabled:
            menu.focus()

    async def action_close_task(self) -> None:
        if self.busy:
            self.notify(BUSY_MESSAGE, title="Compiti")
            return
        if self.panel is None:
            return
        focused = self.focused
        if isinstance(focused, (Input, Select)) and self.panel in focused.ancestors:
            # First Esc from a field: back to the menu, the task stays open.
            self.query_one("#compiti-elenco", OptionList).focus()
            return
        await self.leave_then(lambda: self.show_panel(None))

    async def leave_then(self, then: Callable[[], Any]) -> None:
        """Run ``then`` (leaving the task); with edits not written, ask first."""
        if self.panel is None or not self.panel.has_changes():
            await call(then)
            return
        if self._confirming:
            return
        self._confirming = True

        async def answered(ok: bool | None) -> None:
            self._confirming = False
            if ok:
                await call(then)

        self.app.push_screen(
            ConfirmScreen(
                "Chiudo il compito senza scrivere?",
                [],
                "Chiudi senza scrivere",
                warning="Hai modificato dei campi che non sono ancora stati scritti sul dispositivo.",
                kind="abbandona",
            ),
            answered,
        )

    async def on_screen_resume(self) -> None:
        super().on_screen_resume()
        if not any(isinstance(screen, ConfirmScreen) for screen in self.app.screen_stack):
            # A dialog popped without an answer (the cable went) must not block the next one.
            self._confirming = False
        # After a reconnect a form filled from another session is stale; an
        # outcome stays (it may tell what was written before the cable went).
        session = self.app.session  # type: ignore[attr-defined]
        if (
            self.panel is not None
            and not self.busy
            and session is not self._panel_session
            and not isinstance(self.panel, OutcomePanel)
        ):
            await self.show_panel(None)

    # --- device jobs (DeviceJobs) ---

    def show_busy(self, label: str | None) -> None:
        # query(), not query_one(): the screen may be going away (the app is closing).
        for menu in self.query("#compiti-elenco").results(OptionList):
            menu.disabled = label is not None
        for line in self.query("#compiti-attesa").results(Static):
            line.update(busy_text(label))
        if self.panel is not None:
            # Also while the panel runs its own on_mount (its children exist already).
            self.panel.set_busy(label is not None)

    async def drop_stale(self) -> None:
        # What the panel shows is about the old device; a write's outcome stays.
        if self.panel is not None and not isinstance(self.panel, OutcomePanel):
            await self.show_panel(None)

    async def show_outcome(
        self, report: WriteReport | None, error: TlkError | None, labels: dict[int, str], typed: set[int]
    ) -> None:
        await self.show_panel(OutcomePanel(report, error, labels, typed))

    async def on_outcome_panel_restore_requested(self, event: OutcomePanel.RestoreRequested) -> None:
        event.stop()
        await self.start_restore(event.path)

    async def on_outcome_panel_close_requested(self, event: OutcomePanel.CloseRequested) -> None:
        event.stop()
        await self.action_close_task()

    def say(self, text: str, style: str = ERR) -> None:
        if self.panel is not None and self.panel.is_mounted:
            self.panel.say(text, style)
        elif text:
            self.notify(text, severity="error" if style == ERR else "information")

    async def start_restore(self, path: Path) -> None:
        """Restore a ``.cfg``: the differences first (task 4, or after a readback mismatch)."""
        info = self.device_info
        if info is None:
            self.say(NO_DEVICE)
            return
        try:
            plan = plan_restore(path, read_cfg(path), info)
        except TlkError as exc:
            self.say(exc.message)
            return
        await self.show_panel(RestorePanel(path, plan))


def _welcome() -> Static:
    return Static(
        Text.assemble(
            ("Scegli un compito", f"bold {ACCENT}"),
            "\ncon il numero, con le frecce e Invio, oppure con un clic.",
        ),
        id="compiti-benvenuto",
    )
