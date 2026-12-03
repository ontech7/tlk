"""Expert screen (variant A): the metadata sections and every parameter by ID.

Stable names: ``ExpertScreen`` (screen id ``esperto``), the body
``#esperto-corpo``, the sections ``#esperto-sezioni`` (options
``sezione-<n>`` and ``sezione-tutti``), the table ``#esperto-tabella`` (row
key = parameter id), the detail box ``#esperto-dettaglio`` with the editor
``#esperto-editor``, the search ``#esperto-cerca`` and the buttons
``#esperto-scrivi`` (``w``) and ``#esperto-annulla`` (``u``).

The configuration is read in a device job (``tlk.tui.jobs``), as the tasks
do. Edits stay pending, shown with the value they replace, until «Scrivi sul
dispositivo»: the same confirmation, ``write_config`` (backup, write, readback)
and outcome panel as the tasks. Secrets (APN user and password, Bluetooth
PIN) are masked everywhere but in the editor of their own row; the keyword
(id 10) is never listed. The table is one ``DataTable`` (its rows are not
widgets): the 6173 ids of a GH5200 stay responsive.

Names, labels, descriptions, choices and section names come from the
imported metadata or from the device: always ``rich.text.Text``, never markup.
The menu shows our own Italian name of the pages we know (``SECTION_NAMES``,
keyed by the page's short name); a page we don't know keeps its English name.
"""

from __future__ import annotations

import re

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, OptionList, Select, SelectionList, Static
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from tlk.errors import DeviceProtected, InvalidValue, MetadataMissing, TlkError
from tlk.guided import MASK, SECRET_IDS, specs_for
from tlk.metadata.params import ParamSpec, same_value, validate
from tlk.metadata.store import SCHEMA, table_info
from tlk.profiles import KEYWORD_ID, italian_names
from tlk.session import DeviceSession, WriteReport
from tlk.tui.bars import (
    ACCENT,
    DIM,
    ERR,
    GAP_X,
    GAP_Y,
    LOG_KEY,
    QUIT_KEY,
    WARN,
    BaseScreen,
    Key,
    KeyBar,
    runs,
)
from tlk.tui.jobs import BUSY_MESSAGE, WRITE_LABEL, DeviceJobs, busy_text
from tlk.tui.tasks import OutcomePanel, TasksScreen
from tlk.tui.writeflow import APN_PASSWORD, ConfirmScreen, Row, display_pair, shown

ALL = "tutti"
ALL_LABEL = "Tutti i parametri (ID)"
DESCRIPTION_LABEL = "Descrizione originale (in inglese)"
UNCHECKED = "Parametro senza metadati: il tool non può controllare questo valore (lo scrive come testo)."
NO_METADATA = (
    "Metadati del modello mancanti: vedi solo gli ID con il valore grezzo. Per sezioni, tipi e "
    "limiti importa il Configurator con «tlk importa-configurator <zip>»."
)
OLD_METADATA = (
    "Metadati importati da una versione precedente di tlk: niente sezioni né descrizioni. "
    "Esegui di nuovo «tlk importa-configurator <zip>» per averle."
)
EDIT_HINT = "Invio, oppure un clic sulla riga evidenziata, per modificare il valore."
SECRET_NOTE = (
    "Valore riservato (credenziali dell'APN o degli SMS, PIN Bluetooth): "
    "non lo mostro, nemmeno tra le modifiche da scrivere."
)
DEVICE_VALUE = "Valore sul dispositivo: "
PENDING_VALUE = "Da scrivere: "
ENUM_INLINE = 20  # an enum whose labels fit in this many characters lists them in the limits
# Column widths of the table at 120 columns; a wider terminal widens name and limits a
# little and gives the value column the rest.
WIDTHS = {"id": 6, "nome": 22, "valore": 24, "limiti": ENUM_INLINE}
MENU_WIDTH = 34
# Around the table: the right pane's padding (2 + 2), the scrollbar (2), the padding of
# the four cells (1 + 1 each).
TABLE_FRAME = 4 + 2 + 8
TITLE = "Modalità esperto"
ESCAPE_KEY = Key("esc", "indietro", "screen.escape", "indietro")  # the same steps as the key
# The two chips that move between the panes: only the one that applies is shown.
TO_SECTIONS_KEY = Key("←", "sezioni", "screen.to_sections", "sezioni")
TO_TABLE_KEY = Key("→", "tabella", "screen.to_table", "tabella")
FOCUS_ACCENT = "#2b5a94"  # the highlighted section while the sections have the focus
CROPPED_OLD = "  (era …)"  # the value it replaces does not fit: the detail box has it

# Our own Italian names of the metadata pages (GH5200), keyed by the page's
# short name folded to lowercase letters and digits. Only short identifiers: a page
# not listed keeps its English name.
SECTION_NAMES = {
    "system": "Sistema",
    "gprs": "Rete dati (GPRS)",
    "dataacquisition": "Acquisizione dati",
    "smscallsettings": "SMS e chiamate",
    "gsmoperators": "Operatori di rete",
    "features": "Funzioni e scenari",
    "accelerometerfeatures": "Accelerometro",
    "autogeofence": "Recinto automatico",
    "tripodometer": "Viaggi e contachilometri",
    "bluetooth": "Bluetooth classico",
    "candata": "Dati CAN",
    "rs232rs485": "Seriale RS232/RS485",
    "bluetooth40": "Bluetooth 4.0 (sensori)",
    "keyboard": "Pulsanti",
    "userinterface": "LED e segnalazioni",
    "beaconlist": "Elenco dei beacon",
    "smseventslist": "Eventi via SMS",
}
EDITORS = "#esperto-valore, #esperto-scelta, #esperto-bit"


# --- pure helpers (no Textual) ---------------------------------------------------------


def param_name(pid: int, spec: ParamSpec | None, names: dict[int, str]) -> str:
    """Italian name, else the English label of the metadata, else ``Parametro <id>``."""
    return names.get(pid) or (spec.label_en if spec else "") or f"Parametro {pid}"


def listed_ids(config: dict[int, str]) -> list[int]:
    """The ids the screen lists: every id read, never the keyword."""
    return sorted(pid for pid in config if pid != KEYWORD_ID)


def section_key(name: str) -> str:
    """``SMS \\ Call Settings`` → ``smscallsettings``."""
    return re.sub(r"[^0-9a-z]+", "", name.casefold())


def section_label(name: str) -> str:
    """The Italian name of a page, or its English name when we have none."""
    if name == ALL:
        return ALL_LABEL
    return SECTION_NAMES.get(section_key(name), name)


def column_widths(screen_width: int) -> dict[str, int]:
    """The table's column widths for a terminal ``screen_width`` columns wide."""
    content = max(screen_width - MENU_WIDTH - TABLE_FRAME, sum(WIDTHS.values()) - 12)
    extra = max(0, content - sum(WIDTHS.values()))
    widths = dict(WIDTHS)
    widths["nome"] += extra // 6
    widths["limiti"] += extra // 6
    widths["valore"] = content - widths["id"] - widths["nome"] - widths["limiti"]
    return widths


def fit(text: Text, width: int) -> Text:
    """``text`` on one line of ``width`` cells; an ellipsis says it was cut."""
    text.no_wrap = True
    text.overflow = "ellipsis"
    if text.cell_len > width:
        text.truncate(width, overflow="ellipsis")
    return text


def section_ids(config: dict[int, str], specs: dict[int, ParamSpec] | None, section: str) -> list[int]:
    if section == ALL:
        return listed_ids(config)
    if not specs:
        return []
    return [pid for pid in listed_ids(config) if (spec := specs.get(pid)) and spec.section == section]


def _bits(value: str) -> int | None:
    return int(value) if value.isascii() and value.isdigit() else None


def value_text(spec: ParamSpec | None, value: str) -> str:
    """A raw value as shown: the label of an enum, the bits of a bitmask."""
    if value == "":
        return shown(value)
    if spec is not None and spec.choices:
        if spec.ptype == "enum" and value in spec.choices:
            return f"{spec.choices[value]} ({value})"
        number = _bits(value)
        if spec.ptype == "bitmask" and number is not None:
            on = [label for bit, label in spec.choices.items() if bit.isdigit() and number >> int(bit) & 1]
            return f"{value} ({', '.join(on) or 'nessuno'})"
    return value


def limits_text(spec: ParamSpec | None) -> str:
    if spec is None:
        return "non descritto"
    units = f" {spec.units}" if spec.units else ""
    if spec.ptype in ("int", "float"):
        if spec.min is not None and spec.max is not None:
            return f"{spec.min}–{spec.max}{units}"
        if spec.min is not None:
            return f"da {spec.min}{units}"
        if spec.max is not None:
            return f"fino a {spec.max}{units}"
        return f"numero{units}"
    if spec.ptype == "enum":
        labels = list((spec.choices or {}).values())
        inline = " · ".join(labels)
        return inline if labels and len(inline) <= ENUM_INLINE else f"elenco, {len(labels)} valori"
    if spec.ptype == "bitmask":
        return f"bit, {len(spec.choices or {})} opzioni"
    return f"testo, {spec.max_len} car." if spec.max_len is not None else "testo"


def search(query: str, ids: list[int], specs: dict[int, ParamSpec] | None, names: dict[int, str]) -> list[int]:
    """Ids matching ``query``: the exact id first, then ids starting with it, then names
    (Italian or English) containing it."""
    query = query.strip()
    if not query:
        return []
    exact: list[int] = []
    prefix: list[int] = []
    named: list[int] = []
    folded = query.casefold()
    for pid in ids:
        text = str(pid)
        if text == query:
            exact.append(pid)
        elif query.isdigit() and text.startswith(query):
            prefix.append(pid)
        else:
            spec = specs.get(pid) if specs else None
            for name in (names.get(pid), spec.label_en if spec else None):
                if name and folded in name.casefold():
                    named.append(pid)
                    break
    return exact + prefix + named


def _changes_text(n: int) -> str:
    return "1 modifica da scrivere" if n == 1 else f"{n} modifiche da scrivere"


# --- editors ----------------------------------------------------------------------------


class ValueInput(Input):
    """The editor of a text or number value; knows its parameter."""

    def __init__(self, pid: int, value: str) -> None:
        super().__init__(value, id="esperto-valore", password=pid == APN_PASSWORD)
        self.pid = pid


class ValueSelect(Select[str]):
    """The editor of an enum; knows its parameter."""

    def __init__(self, pid: int, options: list[tuple[Text, str]], value: str) -> None:
        super().__init__(options, id="esperto-scelta", allow_blank=False, value=value)
        self.pid = pid


class BitList(SelectionList[int]):
    """The editor of a bitmask: one line per known bit; knows its parameter."""

    def __init__(self, pid: int, selections: list[Selection[int]], others: int) -> None:
        super().__init__(*selections, id="esperto-bit")
        self.pid = pid
        self.others = others  # bits set on the device that have no label: kept as they are

    def number(self) -> str:
        return str(self.others | sum(1 << bit for bit in self.selected))


class SectionsList(OptionList):
    """The sections: ↑/↓ move, → (like Enter) opens the highlighted one and goes to the table."""

    BINDINGS = [Binding("right", "select", "apri", show=False)]


class ParamTable(DataTable):
    """The table of parameters: ← goes back to the sections (rows have no columns to walk)."""

    BINDINGS = [Binding("left", "screen.to_sections", "sezioni", show=False)]


# --- the screen -------------------------------------------------------------------------


class ExpertScreen(DeviceJobs, BaseScreen):
    JOBS_TITLE = TITLE
    KEYS = [
        TO_SECTIONS_KEY,
        TO_TABLE_KEY,
        Key("⏎", "modifica", "screen.edit", "modifica"),
        Key("/", "cerca", "screen.search", "cerca"),
        Key("w", "scrivi", "screen.write", "scrivi"),
        Key("u", "annulla", "screen.undo", "annulla"),
        ESCAPE_KEY,
        LOG_KEY,
        QUIT_KEY,
    ]
    BINDINGS = [
        Binding("w", "write", "scrivi sul dispositivo", show=False),
        Binding("u", "undo", "annulla", show=False),
        Binding("slash", "search", "cerca", show=False),
        Binding("r", "reload", "rileggi", show=False),
        Binding("escape", "escape", "indietro", show=False),
        Binding("left", "to_sections", "sezioni", show=False),  # from a button; fields keep their own
    ]
    AUTO_FOCUS = "#esperto-tabella"

    DEFAULT_CSS = f"""
    ExpertScreen #esperto-corpo {{ height: 1fr; }}
    ExpertScreen #esperto-menu {{ width: {MENU_WIDTH}; border-right: solid #263140; padding: 1 0; }}
    ExpertScreen.foco-sezioni #esperto-menu {{ border-right: solid {ACCENT}; }}
    ExpertScreen #esperto-titolo-sezioni {{ color: {DIM}; padding: 0 2 1 2; }}
    ExpertScreen.foco-sezioni #esperto-titolo-sezioni {{ color: {ACCENT}; text-style: bold; }}
    ExpertScreen #esperto-sezioni {{ border: none; background: #0b0f14; height: auto; max-height: 1fr; }}
    ExpertScreen #esperto-sezioni > .option-list--option-highlighted {{
        background: #1b2a3d; color: #ffffff; text-style: bold;
    }}
    ExpertScreen #esperto-sezioni:focus > .option-list--option-highlighted {{
        background: {FOCUS_ACCENT}; color: #ffffff; text-style: bold;
    }}
    ExpertScreen #esperto-suggerimento {{ color: {DIM}; padding: 1 2 0 2; height: auto; }}
    ExpertScreen #esperto-destra {{ width: 1fr; padding: 1 2; }}
    ExpertScreen #esperto-lavoro {{ height: 1fr; }}
    ExpertScreen #esperto-esito {{ height: 1fr; display: none; }}
    ExpertScreen #esperto-testa {{ height: 1; }}
    ExpertScreen #esperto-sezione {{ width: 1fr; text-style: bold; }}
    ExpertScreen.foco-tabella #esperto-sezione {{ color: {ACCENT}; }}
    ExpertScreen #esperto-tabella:focus > .datatable--header {{ color: {ACCENT}; }}
    ExpertScreen #esperto-in-sospeso {{ width: auto; color: {WARN}; }}
    ExpertScreen #esperto-ricerca {{ height: auto; margin-top: {GAP_Y}; display: none; }}
    ExpertScreen #esperto-ricerca-nome {{ width: 7; padding-top: 1; }}
    ExpertScreen #esperto-cerca {{ width: 1fr; max-width: 40; }}
    ExpertScreen #esperto-cerca-esito {{ width: 1fr; padding-top: 1; margin-left: {GAP_X}; color: {DIM}; }}
    ExpertScreen #esperto-tabella {{ height: 1fr; margin-top: {GAP_Y}; }}
    ExpertScreen #esperto-dettaglio {{
        height: auto; margin-top: {GAP_Y}; padding: 0 1;
        border: round #263140; background: #0f1620;
    }}
    ExpertScreen #esperto-nome {{ height: auto; }}
    ExpertScreen #esperto-valori {{ height: auto; }}
    ExpertScreen #esperto-descrizione {{ height: auto; max-height: 4; }}
    ExpertScreen #esperto-nota {{ height: auto; }}
    ExpertScreen #esperto-editor {{ height: auto; margin-top: {GAP_Y}; display: none; }}
    ExpertScreen #esperto-valore, ExpertScreen #esperto-scelta {{ width: 1fr; max-width: 48; }}
    ExpertScreen #esperto-bit {{ width: 1fr; max-width: 48; height: auto; max-height: 6; }}
    ExpertScreen #esperto-applica {{ margin-left: {GAP_X}; }}
    ExpertScreen #esperto-errore {{ width: 1fr; padding-top: 1; margin-left: {GAP_X}; color: {ERR}; }}
    ExpertScreen #esperto-avviso {{ height: auto; margin-top: {GAP_Y}; display: none; }}
    ExpertScreen #esperto-attesa {{ height: auto; color: {WARN}; margin-top: {GAP_Y}; display: none; }}
    ExpertScreen #esperto-pulsanti {{ height: auto; margin-top: {GAP_Y}; }}
    ExpertScreen #esperto-pulsanti Button {{ margin-right: {GAP_X}; }}
    """

    def __init__(self) -> None:
        super().__init__(id="esperto")
        self.init_jobs()
        self.config: dict[int, str] | None = None  # as read, without the keyword
        self.specs: dict[int, ParamSpec] | None = None
        self.schema = 0  # of the metadata table, 0 when there is none
        self.sections: list[str] = []
        self.names: dict[int, str] = {}
        self.pending: dict[int, str] = {}  # id -> normalized value to write
        self.section: str | None = None  # None until the first read: the first page then
        self.matches: list[int] = []
        self._match = -1
        self._ids: list[int] = []  # the rows of the table, in order
        self._session: DeviceSession | None = None  # the configuration was read from it
        self._writes_seen = 0  # the app's write count when the configuration was read
        self._outcome_failed: bool | None = None  # None: no outcome shown
        self._editor_pid: int | None = None  # the row the editor is open on
        self._widths = column_widths(0)  # set from the terminal's width on mount and resize
        self._protected: DeviceSession | None = None  # refused the read (keyword): not asked again
        self._in_sections = False  # the sections were the last pane to have the focus

    # --- layout ---

    def compose_body(self) -> ComposeResult:
        with Horizontal(id="esperto-corpo"):
            with Vertical(id="esperto-menu"):
                yield Static("SEZIONI", id="esperto-titolo-sezioni")
                yield SectionsList(id="esperto-sezioni")
                yield Static("", id="esperto-suggerimento")
            with Vertical(id="esperto-destra"):
                with Vertical(id="esperto-lavoro"):
                    with Horizontal(id="esperto-testa"):
                        yield Static(Text(ALL_LABEL), id="esperto-sezione")
                        yield Static("", id="esperto-in-sospeso")
                    with Horizontal(id="esperto-ricerca"):
                        yield Static("Cerca", id="esperto-ricerca-nome")
                        yield Input(placeholder="ID o nome, poi Invio", id="esperto-cerca")
                        yield Static("", id="esperto-cerca-esito")
                    yield ParamTable(id="esperto-tabella", cursor_type="row", zebra_stripes=True)
                    with Vertical(id="esperto-dettaglio"):
                        yield Static("", id="esperto-nome")
                        yield Static("", id="esperto-valori")
                        with VerticalScroll(id="esperto-descrizione"):
                            yield Static("", id="esperto-descrizione-testo")
                        yield Static("", id="esperto-nota")
                        yield Horizontal(id="esperto-editor")
                    yield Static("", id="esperto-avviso")
                    yield Static("", id="esperto-attesa")
                    with Horizontal(id="esperto-pulsanti"):
                        # Enabled (and the primary one) once there is something to write.
                        yield Button("Scrivi sul dispositivo", id="esperto-scrivi", disabled=True)
                        yield Button("Annulla le modifiche", id="esperto-annulla", disabled=True)
                        yield Button("Rileggi", id="esperto-rileggi")
                yield Vertical(id="esperto-esito")

    def on_mount(self) -> None:
        self._fit_columns(self.app.size.width)
        self.query_one("#esperto-dettaglio").display = False
        self._sync_focus()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self._sync_focus()

    def _sync_focus(self) -> None:
        """Mark the pane that has the focus and show the chip that moves to the other one.

        A click on a chip focuses it first: the pane it left stays the current one (and the
        chip stays, or the click would be lost).
        """
        focused = self.focused
        if isinstance(focused, Button) and isinstance(focused.parent, KeyBar):
            return
        sections = self._in_sections = isinstance(focused, SectionsList)
        table = isinstance(focused, DataTable)
        self.set_class(sections, "foco-sezioni")
        self.set_class(table, "foco-tabella")
        for chip_button in self.query("#tasto-sezioni").results(Button):
            chip_button.display = not sections
        for chip_button in self.query("#tasto-tabella").results(Button):
            chip_button.display = sections

    def _add_columns(self) -> None:
        table = self.query_one("#esperto-tabella", DataTable)
        for key, label in (("id", "ID"), ("nome", "Parametro"), ("valore", "Valore"), ("limiti", "Limiti")):
            table.add_column(label, key=key, width=self._widths[key])

    def on_resize(self, event: events.Resize) -> None:
        self._fit_columns(event.size.width)

    def _fit_columns(self, screen_width: int) -> None:
        """Columns as wide as the terminal allows; the cells, cut to them, are rebuilt."""
        widths = column_widths(screen_width)
        table = self.query_one("#esperto-tabella", DataTable)
        if widths == self._widths and table.columns:
            return
        self._widths = widths
        keep = self._cursor_id() if table.columns else None
        table.clear(columns=True)
        self._add_columns()
        self._fill_rows(select=keep)  # the cursor stays on its row; an open editor closes

    @property
    def loaded(self) -> bool:
        """The configuration is read and shown, no job running."""
        return self.config is not None and not self.busy

    # --- reading ---

    async def on_screen_resume(self) -> None:
        super().on_screen_resume()
        if not any(isinstance(screen, ConfirmScreen) for screen in self.app.screen_stack):
            # A confirmation popped without an answer (the cable went) must not block the next one.
            self._confirming = False
        session = getattr(self.app, "session", None)
        if self.busy or session is None:
            return
        if self._session is not None and self._session is not session:
            # Another device (or the same after a reconnect): the edits were not for this one.
            if self.pending:
                self.notify(
                    "Il dispositivo è cambiato: le modifiche non scritte sono state scartate.",
                    title=TITLE,
                )
            self.pending.clear()
            self.config = None
            self._session = None
            # An outcome showing stays (it tells what was written and where the backup is):
            # the table is read again when it is closed.
            if self._outcome_failed is not None:
                self._outcome_failed = True
        if self._outcome_failed is not None:
            return  # an outcome stays until it is closed
        if self.config is None and session is self._protected:
            return  # it refused the read (keyword): its message stays, «Rileggi» asks again
        writes = getattr(self.app, "config_writes", 0)
        if self.config is None or self._session is not session or writes != self._writes_seen:
            self.read()

    def read(self) -> None:
        self.run_job(
            "Leggo la configurazione…", lambda s: (s, s.read_config()), self._loaded, failed=self._read_failed
        )

    def _read_failed(self, error: BaseException, session: DeviceSession) -> bool:
        if not isinstance(error, DeviceProtected):
            return False
        self._protected = session  # not asked again on every visit; «Rileggi» does
        self.say(error.message)
        return True

    def action_reload(self) -> None:
        if self._outcome_failed is None and not self.busy:
            self.read()

    def _loaded(self, result: tuple[DeviceSession, dict[int, str]]) -> None:
        session, config = result
        self._session = session
        self._protected = None
        self.say("")
        self._writes_seen = getattr(self.app, "config_writes", 0)
        self.config = {pid: value for pid, value in config.items() if pid != KEYWORD_ID}
        self.names = italian_names()
        info = self.device_info
        self.specs = specs_for(info) if info is not None else None
        self.schema = 0
        self.sections = []
        if info is not None and self.specs is not None:
            try:
                details = table_info(info.hardware, info.cfg_version)
            except MetadataMissing:
                pass
            else:
                self.schema = details.schema
                self.sections = details.sections
        # Edits of ids the device does not have, or equal to its value now, are gone.
        self.pending = {
            pid: value
            for pid, value in self.pending.items()
            if pid in self.config and not same_value(self._spec(pid), self.config[pid], value)
        }
        self._fill_sections()
        self._hint()
        keep = self._cursor_id()
        section = self.section
        if section is None or not self._has_section(section):
            section = self._first_section()
        self.show_section(section, select=keep)

    def _present_sections(self) -> list[str]:
        """The pages with at least one id on the device, in the metadata's page order."""
        if not self.config or not self.specs:
            return []
        used = {spec.section for pid, spec in self.specs.items() if pid in self.config and spec.section}
        ordered = [name for name in self.sections if name in used]
        return ordered + sorted(name for name in used if name not in ordered)

    def _has_section(self, section: str) -> bool:
        return section == ALL or section in self._present_sections()

    def _first_section(self) -> str:
        present = self._present_sections()
        return present[0] if present else ALL

    def _fill_sections(self) -> None:
        menu = self.query_one("#esperto-sezioni", OptionList)
        menu.clear_options()
        options = []
        for n, name in enumerate(self._present_sections()):
            count = len(section_ids(self.config or {}, self.specs, name))
            label = section_label(name)
            options.append(Option(runs((f" {label}", ""), (f" ({count})", DIM)), id=f"sezione-{n}"))
        count = len(listed_ids(self.config or {}))
        options.append(Option(runs((f" {ALL_LABEL}", ""), (f" ({count})", DIM)), id=f"sezione-{ALL}"))
        menu.add_options(options)

    def _hint(self) -> None:
        if self.specs is None:
            text = NO_METADATA
        elif self.schema < SCHEMA:
            text = OLD_METADATA
        else:
            text = ""
        self.query_one("#esperto-suggerimento", Static).update(Text(text))

    def _section_key(self, section: str) -> str:
        if section == ALL:
            return f"sezione-{ALL}"
        return f"sezione-{self._present_sections().index(section)}"

    # --- the table ---

    def show_section(self, section: str, select: int | None = None) -> None:
        """Fill the table with the rows of ``section``; the cursor on ``select`` if listed."""
        self.close_editor()
        self.section = section
        menu = self.query_one("#esperto-sezioni", OptionList)
        menu.highlighted = menu.get_option_index(self._section_key(section))
        self.query_one("#esperto-sezione", Static).update(Text(section_label(section)))
        self._fill_rows(select)
        self._count()
        self._show_detail(self._cursor_id())

    def _fill_rows(self, select: int | None = None) -> None:
        table = self.query_one("#esperto-tabella", DataTable)
        table.clear()
        self._ids = section_ids(self.config, self.specs, self.section or ALL) if self.config else []
        for pid in self._ids:
            table.add_row(*self._cells(pid), key=str(pid))
        if select is not None and select in self._ids:
            table.move_cursor(row=self._ids.index(select), animate=False)

    def _spec(self, pid: int) -> ParamSpec | None:
        return self.specs.get(pid) if self.specs else None

    def _cells(self, pid: int) -> tuple[Text, Text, Text, Text]:
        spec = self._spec(pid)
        widths = self._widths
        return (
            Text(str(pid), style=DIM),
            fit(Text(param_name(pid, spec, self.names)), widths["nome"]),
            self._value_cell(pid),
            fit(Text(limits_text(spec), style=DIM), widths["limiti"]),
        )

    def _shown(self, pid: int, value: str | None) -> str:
        """A value as the table shows it: secrets masked, enum labels, bits."""
        if value is None:
            return shown(None)
        if pid in SECRET_IDS:
            return MASK
        return value_text(self._spec(pid), value)

    def _pair(self, pid: int) -> tuple[str, str | None]:
        """``(on the device, to write)`` as shown; ``None`` when nothing is pending."""
        device = (self.config or {}).get(pid)
        if pid not in self.pending:
            return self._shown(pid, device), None
        value = self.pending[pid]
        if pid in SECRET_IDS:
            # Never typed back, not even here (typed=set()): «(riservato, diverso)».
            current, new = display_pair(pid, device, value, set())
            return shown(current), new
        return self._shown(pid, device), self._shown(pid, value)

    def _value_cell(self, pid: int) -> Text:
        width = self._widths["valore"]
        old, new = self._pair(pid)
        if new is None:
            return fit(Text(old), width)
        full = f"  (era {old})"
        if cell_len(new) + cell_len(full) <= width:
            return runs((new, f"bold {WARN}"), (full, DIM))
        # The old value does not fit: the new one and a mark; the detail box shows both.
        cut = fit(Text(new), max(1, width - cell_len(CROPPED_OLD))).plain
        return fit(runs((cut, f"bold {WARN}"), (CROPPED_OLD, DIM)), width)

    def _refresh_row(self, pid: int) -> None:
        if pid in self._ids:
            table = self.query_one("#esperto-tabella", DataTable)
            table.update_cell(str(pid), "valore", self._value_cell(pid))
        self._count()

    def _count(self) -> None:
        n = len(self.pending)
        for line in self.query("#esperto-in-sospeso").results(Static):
            line.update(Text(_changes_text(n)) if n else "")
        self._sync_buttons()

    def _editor_changed(self) -> bool:
        """The open text editor holds a value not applied yet («Scrivi» applies it too)."""
        if self.config is None or self._editor_pid is None:
            return False
        for editor in self.query("#esperto-valore").results(ValueInput):
            if editor.value != self.pending.get(editor.pid, self.config.get(editor.pid)):
                return True
        return False

    def _sync_buttons(self) -> None:
        """«Scrivi» and «Annulla» only with something to write; nothing while a job runs."""
        busy = self.busy is not None
        to_write = bool(self.pending) or self._editor_changed()
        for button in self.query("#esperto-scrivi").results(Button):
            button.disabled = busy or not to_write
            button.variant = "primary" if to_write and not busy else "default"
        for button in self.query("#esperto-annulla").results(Button):
            button.disabled = busy or not self.pending
        for button in self.query("#esperto-rileggi").results(Button):
            button.disabled = busy

    def _cursor_id(self) -> int | None:
        table = self.query_one("#esperto-tabella", DataTable)
        if not self._ids or not 0 <= table.cursor_row < len(self._ids):
            return None
        return self._ids[table.cursor_row]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "esperto-sezioni":
            return
        event.stop()
        if self.config is None:
            return
        key = (event.option.id or "").removeprefix("sezione-")
        present = self._present_sections()
        section = ALL if key == ALL else present[int(key)]
        if section != self.section:
            self.show_section(section)
        self.query_one("#esperto-tabella", DataTable).focus()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        event.stop()
        value = event.row_key.value
        pid = int(value) if value else None
        if self._editing() not in (None, pid):
            self.close_editor()
        self._show_detail(pid)

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        await self.action_edit()

    # --- the detail box ---

    def _show_detail(self, pid: int | None) -> None:
        box = self.query_one("#esperto-dettaglio")
        if pid is None or self.config is None:
            box.display = False
            return
        box.display = True
        spec = self._spec(pid)
        name = param_name(pid, spec, self.names)
        parts = [(f"{name} ({pid})", "bold")]
        if spec is not None and spec.label_en and spec.label_en != name:
            parts.append((f"  ·  {spec.label_en}", DIM))
        self.query_one("#esperto-nome", Static).update(runs(*parts))
        # The whole values, the table's cell may be cut; secrets stay masked here too.
        old, new = self._pair(pid)
        values = runs((DEVICE_VALUE, DIM), (old, ""))
        if new is not None:
            values.append("\n")
            values.append_text(runs((PENDING_VALUE, DIM), (new, f"bold {WARN}")))
        self.query_one("#esperto-valori", Static).update(values)
        description = Text()
        if spec is not None and spec.description:
            description = runs((f"{DESCRIPTION_LABEL}: ", DIM), (spec.description, ""))
        self.query_one("#esperto-descrizione-testo", Static).update(description)
        self.query_one("#esperto-descrizione").display = bool(description.plain)
        note = Text()
        if spec is None:
            note.append(UNCHECKED, style=WARN)
        else:
            note.append(f"Limiti: {limits_text(spec)}", style=DIM)
        if pid in SECRET_IDS:
            note.append(f"\n{SECRET_NOTE}", style=DIM)
        if self._editing() is None:
            note.append(f"\n{EDIT_HINT}", style=DIM)
        else:
            note.append("\nInvio per tenere la modifica, Esc per lasciar stare.", style=DIM)
        self.query_one("#esperto-nota", Static).update(note)

    # --- editing ---

    def _editing(self) -> int | None:
        return self._editor_pid

    async def action_edit(self) -> None:
        pid = self._cursor_id()
        if pid is None or self.busy or self.config is None or self._outcome_failed is not None:
            return
        if self._editing() == pid:
            self._focus_editor()
            return
        self.close_editor()
        spec = self._spec(pid)
        value = self.pending.get(pid, self.config.get(pid, ""))
        widgets: list[Widget] = []
        if spec is not None and spec.ptype == "enum" and spec.choices:
            options = [(Text(f"{label} ({key})"), key) for key, label in spec.choices.items()]
            if value not in spec.choices:
                options.append((Text(f"Altro ({value})"), value))
            widgets.append(ValueSelect(pid, options, value))
        elif spec is not None and spec.ptype == "bitmask" and spec.choices and _bits(value) is not None:
            number = _bits(value) or 0
            known = sorted(int(bit) for bit in spec.choices if bit.isdigit())
            selections = [
                Selection(Text(f"bit {bit}  {spec.choices[str(bit)]}"), bit, bool(number >> bit & 1))
                for bit in known
            ]
            widgets.append(BitList(pid, selections, number & ~sum(1 << bit for bit in known)))
        else:
            widgets.append(ValueInput(pid, value))
            widgets.append(Button("Applica", id="esperto-applica"))
        widgets.append(Static("", id="esperto-errore"))
        editor = self.query_one("#esperto-editor", Horizontal)
        await editor.remove_children()  # the editor of another row may still be leaving
        await editor.mount_all(widgets)
        editor.display = True
        self._editor_pid = pid
        self._show_detail(pid)
        self._sync_buttons()
        self.call_after_refresh(self._focus_editor)

    def _focus_editor(self) -> None:
        for editor in self.query(EDITORS):
            editor.focus()

    def close_editor(self, focus_table: bool = False) -> None:
        self._editor_pid = None
        for editor in self.query("#esperto-editor").results(Horizontal):
            if editor.children:
                editor.remove_children()
            editor.display = False
        self._sync_buttons()
        if focus_table:
            self.query_one("#esperto-tabella", DataTable).focus()
            self._show_detail(self._cursor_id())

    def _error(self, text: str) -> None:
        for line in self.query("#esperto-errore").results(Static):
            line.update(Text(text))

    def apply(self, pid: int, raw: str) -> bool:
        """Validate ``raw`` and keep it as the pending value of ``pid``; False when invalid."""
        if self.config is None or pid not in self.config or pid == KEYWORD_ID:
            return False
        try:
            value = validate(self._spec(pid), raw)
        except InvalidValue as exc:
            self._error(exc.message)
            return False
        self._error("")
        if same_value(self._spec(pid), self.config[pid], value):
            self.pending.pop(pid, None)
        else:
            self.pending[pid] = value
        self._refresh_row(pid)
        if self._cursor_id() == pid:
            self._show_detail(pid)
        return True

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if isinstance(event.input, ValueInput):
            event.stop()
            if self.apply(event.input.pid, event.value):
                self.close_editor(focus_table=True)
        elif event.input.id == "esperto-cerca":
            event.stop()
            self._next_match()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "esperto-cerca":
            event.stop()
            self._find(event.value)
        elif isinstance(event.input, ValueInput):
            event.stop()
            self._error("")
            self._sync_buttons()

    def on_select_changed(self, event: Select.Changed) -> None:
        if isinstance(event.select, ValueSelect) and isinstance(event.value, str):
            event.stop()
            self.apply(event.select.pid, event.value)

    def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        if isinstance(event.selection_list, BitList):
            event.stop()
            self.apply(event.selection_list.pid, event.selection_list.number())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        if button == "esperto-applica":
            event.stop()
            for editor in self.query("#esperto-valore").results(ValueInput):
                if self.apply(editor.pid, editor.value):
                    self.close_editor(focus_table=True)
        elif button == "esperto-scrivi":
            event.stop()
            self.action_write()
        elif button == "esperto-annulla":
            event.stop()
            self.action_undo()
        elif button == "esperto-rileggi":
            event.stop()
            self.action_reload()

    # --- search ---

    def action_search(self) -> None:
        if self.config is None or self._outcome_failed is not None:
            return
        self.close_editor()
        self.query_one("#esperto-ricerca").display = True
        box = self.query_one("#esperto-cerca", Input)
        box.focus()
        self._find(box.value)

    def _find(self, query: str) -> None:
        self.matches = search(query, listed_ids(self.config or {}), self.specs, self.names)
        self._match = -1
        if not query.strip():
            text = ""
        elif not self.matches:
            text = "Nessun parametro trovato."
        else:
            n = len(self.matches)
            text = f"{'1 parametro' if n == 1 else f'{n} parametri'}: Invio per andare alla riga."
        self.query_one("#esperto-cerca-esito", Static).update(Text(text))

    def _next_match(self) -> None:
        if not self.matches:
            return
        self._match = (self._match + 1) % len(self.matches)
        pid = self.matches[self._match]
        if self.section != ALL:
            self.show_section(ALL, select=pid)
        else:
            self.close_editor()
            self.query_one("#esperto-tabella", DataTable).move_cursor(row=self._ids.index(pid), animate=False)
        # Queued on the table, after its own scroll to the cursor (which leaves it on the edge).
        self.query_one("#esperto-tabella", DataTable).call_after_refresh(self._center_cursor)
        if len(self.matches) > 1:
            self.query_one("#esperto-cerca-esito", Static).update(
                Text(f"{self._match + 1} di {len(self.matches)}: Invio per il prossimo, Esc per chiudere.")
            )

    def _center_cursor(self, tries: int = 20) -> None:
        """Scroll so that the cursor's row is in the middle, not on the last visible line."""
        table = self.query_one("#esperto-tabella", DataTable)
        header = table.header_height if table.show_header else 0
        if table.virtual_size.height < header + table.row_count:
            # The table lays its new rows out when idle: try again a moment later.
            if tries:
                self.set_timer(0.02, lambda: self._center_cursor(tries - 1))
            return
        visible = table.scrollable_content_region.height - header
        target = table.cursor_row - max(0, visible - 1) // 2
        table.scroll_to(y=max(0, min(target, table.max_scroll_y)), animate=False, force=True)

    def close_search(self) -> None:
        self.query_one("#esperto-ricerca").display = False
        self.query_one("#esperto-tabella", DataTable).focus()

    # --- keys ---

    def action_escape(self) -> None:
        """One level back per Esc: editor, search, table (to the sections), sections (to the tasks)."""
        if self.busy and self._outcome_failed is None and self._writing:
            # Its outcome is about to appear here: the screen stays until then.
            self.notify(BUSY_MESSAGE, title=TITLE)
            return
        if self._editing() is not None:
            self.close_editor(focus_table=True)
        elif self.query_one("#esperto-ricerca").display:
            self.close_search()
        elif self._can_focus_sections() and not self._in_sections:
            self.action_to_sections()
        else:
            self.app.action_back()  # type: ignore[attr-defined]

    def _can_focus_sections(self) -> bool:
        """The sections are listed and can be walked: configuration shown, no job, no outcome."""
        menu = self.query_one("#esperto-sezioni", OptionList)
        return self.loaded and self._outcome_failed is None and not menu.disabled and menu.option_count > 0

    def action_to_sections(self) -> None:
        """← (or the chip): the focus goes to the sections, on the current one."""
        if not self._can_focus_sections():
            return
        self.query_one("#esperto-sezioni", OptionList).focus()

    def action_to_table(self) -> None:
        """→ (or the chip): open the highlighted section and go to the table."""
        if not self._can_focus_sections():
            return
        self.query_one("#esperto-sezioni", OptionList).action_select()

    def action_undo(self) -> None:
        if self.busy or not self.pending:
            return
        self.close_editor()
        undone = list(self.pending)
        self.pending.clear()
        for pid in undone:
            self._refresh_row(pid)
        self._show_detail(self._cursor_id())
        self.say("Modifiche annullate: il dispositivo non è stato toccato.", style=ACCENT)

    def action_write(self) -> None:
        if self.busy or self.config is None or self._outcome_failed is not None:
            return
        for editor in self.query("#esperto-valore").results(ValueInput):
            # A value typed and not yet confirmed with Invio counts as confirmed.
            if editor.value != self.pending.get(editor.pid, self.config.get(editor.pid)):
                if not self.apply(editor.pid, editor.value):
                    return  # its error is next to the field
        if not self.pending:
            self.say("Nessuna modifica da scrivere.", style=ACCENT)
            return
        self.close_editor()
        rows = [
            Row.make(pid, param_name(pid, self._spec(pid), self.names), self.config.get(pid), value)
            for pid, value in sorted(self.pending.items())
        ]
        self.say("")
        # typed=set(): secrets stay masked in the confirmation and the outcome.
        self.confirm_write(rows, title="Scrivo queste modifiche sul dispositivo?", typed=set())

    # --- jobs (DeviceJobs) ---

    @property
    def _writing(self) -> bool:
        return self.busy == WRITE_LABEL

    def show_busy(self, label: str | None) -> None:
        busy = label is not None
        for line in self.query("#esperto-attesa").results(Static):
            line.update(busy_text(label))
            line.display = busy
        self._sync_buttons()
        for menu in self.query("#esperto-sezioni").results(OptionList):
            menu.disabled = busy
        if busy:
            self.close_editor()

    def say(self, text: str, style: str = ERR) -> None:
        for line in self.query("#esperto-avviso").results(Static):
            line.update(Text(text, style=style))
            line.display = bool(text)

    async def drop_stale(self) -> None:
        if self._outcome_failed is not None:
            return  # a write's outcome stays
        self.config = None
        self._session = None
        self.pending.clear()
        self._ids = []
        for table in self.query("#esperto-tabella").results(DataTable):
            table.clear()
        self.close_editor()
        self._count()
        for box in self.query("#esperto-dettaglio"):
            box.display = False

    async def show_outcome(
        self, report: WriteReport | None, error: TlkError | None, labels: dict[int, str], typed: set[int]
    ) -> None:
        if report is not None and self.config is not None:
            for pid, value in report.written.items():
                if report.verified.get(pid) and pid in self.config:
                    self.config[pid] = value
                    if self.pending.get(pid) == value:
                        del self.pending[pid]
        failed = error is not None or bool(report and report.uncertain)
        if not failed:
            self._writes_seen = getattr(self.app, "config_writes", 0)  # the table is up to date
        self._outcome_failed = failed
        self.close_editor()
        self.query_one("#esperto-lavoro").display = False
        box = self.query_one("#esperto-esito")
        await box.remove_children()
        await box.mount(OutcomePanel(report, error, labels, set()))
        box.display = True

    async def _close_outcome(self, read_again: bool) -> None:
        failed, self._outcome_failed = self._outcome_failed, None
        box = self.query_one("#esperto-esito")
        await box.remove_children()
        box.display = False
        self.query_one("#esperto-lavoro").display = True
        if failed is None or not read_again or getattr(self.app, "session", None) is None:
            return
        writes = getattr(self.app, "config_writes", 0)
        if failed or self.config is None or writes != self._writes_seen:
            # The device may hold part of the edits, or something else wrote meanwhile.
            self.read()
        else:
            self.show_section(self.section or ALL, select=self._cursor_id())
            self.query_one("#esperto-tabella", DataTable).focus()

    async def on_outcome_panel_close_requested(self, event: OutcomePanel.CloseRequested) -> None:
        event.stop()
        await self._close_outcome(read_again=True)

    async def on_outcome_panel_restore_requested(self, event: OutcomePanel.RestoreRequested) -> None:
        """The restore runs on the tasks screen: a task open there with edits asks first."""
        event.stop()
        app = self.app
        tasks = app.get_screen("compiti")
        assert isinstance(tasks, TasksScreen)
        path = event.path

        async def restore() -> None:
            await self._close_outcome(read_again=False)
            if self.pending:
                self.notify(
                    "Le modifiche non scritte sono state scartate: ripristino il backup.", title=TITLE
                )
            self.pending.clear()
            self._count()
            self.config = None  # read again when the screen comes back
            while app.screen is not tasks and len(app.screen_stack) > 1:
                app.pop_screen()
            await tasks.start_restore(path)

        # Declined: nothing changes, the outcome stays here.
        await tasks.leave_then(restore)
