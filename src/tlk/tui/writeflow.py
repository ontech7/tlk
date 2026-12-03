"""Pieces of every guided write: differences table, confirmation, file picker, outcome.

Values shown here may be secrets: the callers pass them already masked
(``tlk.guided.masked``). Every text that comes from the device or from a file
is a ``rich.text.Text``, never markup.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Click
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, DirectoryTree, Input, Static

from tlk.errors import ReadbackMismatch, TlkError, WriteFailed
from tlk.guided import MASK, SECRET_IDS
from tlk.session import WriteReport
from tlk.tui.bars import ACCENT, DIM, ERR, GAP_X, GAP_Y, OK, WARN

MISSING = "(assente)"
EMPTY = "(vuoto)"
APN_PASSWORD = 2003  # never echoed, even when typed
SECRET_DIFFERENT = "(riservato, diverso)"
# A confirmation ignores clicks and keys this long after it opens: the second
# click of a double click on «Scrivi» must never confirm (it lands where the
# dialog's button may be).
ARM_SECONDS = 0.5
INCLUDED = "[x]"
EXCLUDED = "[ ]"


def secret_shown(pid: int, value: str | None, typed: set[int]) -> str | None:
    """``MASK`` for a secret, unless the user typed it in this task (never the APN password)."""
    if value is not None and pid in SECRET_IDS and (pid == APN_PASSWORD or pid not in typed):
        return MASK
    return value


def display_pair(pid: int, device: str | None, value: str, typed: set[int]) -> tuple[str | None, str]:
    """``(current, target)`` as shown: secrets masked, and a masked change says so."""
    current = secret_shown(pid, device, set())
    target = secret_shown(pid, value, typed) or ""
    if target == MASK and device != value:
        target = SECRET_DIFFERENT
    return current, target


@dataclass
class Row:
    """One parameter in a differences table.

    ``current`` and ``target`` are what is shown (secrets already masked);
    ``value`` is what would be written.
    """

    id: int
    label: str
    current: str | None
    target: str
    value: str
    include: bool = True
    writable: bool = True  # False: the device does not have this id
    note: str = ""
    device: str | None = None  # the value on the device (never shown as is)

    @classmethod
    def make(
        cls, pid: int, label: str, device: str | None, value: str, typed: set[int] = frozenset(), **kwargs
    ) -> "Row":
        current, target = display_pair(pid, device, value, set(typed))
        return cls(pid, label, current, target, value, device=device, **kwargs)


def shown(value: str | None) -> str:
    """A value as displayed: absent and empty are spelled out."""
    if value is None:
        return MISSING
    return value if value != "" else EMPTY


def change_line(row: Row) -> Text:
    """``2005  Porta: 5070 → 5027`` (values already masked)."""
    text = Text()
    text.append(f"{row.id:>6}  ", style=DIM)
    text.append(f"{row.label}: ")
    text.append(shown(row.current), style=DIM)
    text.append(" → ")
    text.append(shown(row.target), style=f"bold {ACCENT}")
    return text


class DiffTable(DataTable):
    """Differences with a box per row: a click (or space) includes or excludes it."""

    BINDINGS = [Binding("space", "toggle", "includi/escludi", show=False)]

    class Toggled(Message):
        def __init__(self, table: "DiffTable") -> None:
            super().__init__()
            self.table = table

    def __init__(self, rows: list[Row], *, id: str = "differenze") -> None:
        super().__init__(id=id, cursor_type="row", zebra_stripes=True)
        self.diff_rows = rows

    def on_mount(self) -> None:
        self.add_column("", key="incl", width=3)
        self.add_column("ID", key="id")
        self.add_column("Parametro", key="nome")
        self.add_column("Sul dispositivo", key="attuale")
        self.add_column("Nuovo valore", key="nuovo")
        for row in self.diff_rows:
            self.add_row(
                self._box(row),
                Text(str(row.id), style=DIM),
                Text(row.label + (f" ({row.note})" if row.note else "")),
                Text(shown(row.current), style=DIM),
                Text(shown(row.target), style=ACCENT if row.writable else DIM),
                key=str(row.id),
            )

    @staticmethod
    def _box(row: Row) -> Text:
        if not row.writable:
            return Text(" – ", style=DIM)
        return Text(INCLUDED if row.include else EXCLUDED, style=OK if row.include else DIM)

    def on_click(self, event: Click) -> None:
        # Runs before DataTable's own handler (which only moves the cursor on
        # a first click): one click on a row toggles it.
        index = event.style.meta.get("row")
        if isinstance(index, int) and 0 <= index < len(self.diff_rows):
            self.toggle(index)

    def action_toggle(self) -> None:
        if 0 <= self.cursor_row < len(self.diff_rows):
            self.toggle(self.cursor_row)

    def toggle(self, index: int) -> None:
        row = self.diff_rows[index]
        if not row.writable:
            self.notify(
                f"Il dispositivo non ha il parametro {row.id}: non si può scrivere.", title="Differenze"
            )
            return
        row.include = not row.include
        self.update_cell(str(row.id), "incl", self._box(row))
        self.post_message(self.Toggled(self))

    def selected(self) -> list[Row]:
        return [row for row in self.diff_rows if row.include and row.writable]


class _GuardedButton(Button):
    """A button that ignores the later clicks of a double (or triple) click."""

    def _on_click(self, event: Click) -> None:
        if event.chain > 1:
            event.prevent_default()  # Button's own handler would press it
            event.stop()


class ConfirmScreen(ModalScreen[bool]):
    """«Scrivo queste modifiche?»: the list of changes and two buttons.

    «Annulla» comes first and has the focus; the confirm button is disabled
    for ``ARM_SECONDS`` after the dialog opens and ignores double clicks, so
    the click that opened the dialog (or the next one) never confirms it.
    The confirm button sits at the far right of the window, never over the
    panel's «Scrivi». ``kind="imei"`` (the second confirmation of a restore)
    has another frame, a narrower window and the buttons swapped: «Annulla»
    covers the spot of the first confirm button, its own is at the left.
    """

    BINDINGS = [Binding("escape", "dismiss(False)", "annulla", show=False)]

    DEFAULT_CSS = f"""
    ConfirmScreen {{ align: center middle; background: #0b0f14 70%; }}
    ConfirmScreen #conferma-finestra {{
        width: 96; max-width: 95%; height: auto; max-height: 90%;
        background: #121821; border: round {ACCENT}; padding: 1 2;
    }}
    ConfirmScreen.-imei #conferma-finestra {{ border: heavy {WARN}; width: 80; }}
    ConfirmScreen #conferma-titolo {{ text-style: bold; color: {ACCENT}; margin-bottom: {GAP_Y}; }}
    ConfirmScreen.-imei #conferma-titolo {{ color: {WARN}; }}
    ConfirmScreen #conferma-elenco {{ height: auto; max-height: 20; }}
    ConfirmScreen #conferma-avviso {{ color: {WARN}; margin-top: {GAP_Y}; }}
    ConfirmScreen #conferma-note {{ color: {DIM}; margin-top: {GAP_Y}; }}
    ConfirmScreen #conferma-pulsanti {{ height: auto; margin-top: {GAP_Y}; }}
    ConfirmScreen #conferma-pulsanti Button {{ margin-right: {GAP_X}; }}
    ConfirmScreen #conferma-pulsanti Button:last-child {{ margin-right: 0; }}
    ConfirmScreen #conferma-spazio {{ width: 1fr; }}
    """

    def __init__(
        self,
        title: str,
        lines: Iterable[Text],
        confirm_label: str,
        *,
        warning: str = "",
        notes: Iterable[str] = (),
        kind: str = "scrittura",
        cancel_label: str = "Annulla",
    ) -> None:
        super().__init__(classes="-imei" if kind == "imei" else "")
        self.kind = kind
        self._cancel_label = cancel_label
        self.armed = False
        self._title = title
        self._lines = list(lines)
        self._confirm_label = confirm_label
        self._warning = warning
        self._notes = list(notes)

    def compose(self) -> ComposeResult:
        with Vertical(id="conferma-finestra"):
            yield Static(Text(self._title), id="conferma-titolo")
            if self._lines:
                with VerticalScroll(id="conferma-elenco"):
                    yield Static(Text("\n").join(self._lines))
            if self._warning:
                yield Static(Text(self._warning), id="conferma-avviso")
            if self._notes:
                yield Static(Text("\n".join(self._notes)), id="conferma-note")
            with Horizontal(id="conferma-pulsanti"):
                cancel = _GuardedButton(self._cancel_label, id="conferma-no")
                confirm = _GuardedButton(
                    self._confirm_label,
                    id="conferma-si",
                    variant="warning" if self.kind == "imei" else "primary",
                    disabled=True,
                )
                spacer = Static("", id="conferma-spazio")
                if self.kind == "imei":
                    # After the first confirmation: «Annulla» lands where its
                    # confirm button was (far right), the risky one at the left.
                    yield from (confirm, spacer, cancel)
                else:
                    # The confirm button at the far right, never over the
                    # panel's «Scrivi»: a late second click never confirms.
                    yield from (cancel, spacer, confirm)

    def on_mount(self) -> None:
        self.query_one("#conferma-no", Button).focus()  # Enter by mistake writes nothing
        self.set_timer(ARM_SECONDS, self._arm)

    def _arm(self) -> None:
        self.armed = True
        self.query_one("#conferma-si", Button).disabled = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "conferma-si":
            if self.armed:
                self.dismiss(True)
        else:
            self.dismiss(False)

    @property
    def plain(self) -> str:
        return "\n".join(
            [self._title, *(line.plain for line in self._lines), self._warning, *self._notes]
        )


class _FileTree(DirectoryTree):
    def __init__(self, path: Path, suffixes: tuple[str, ...], **kwargs) -> None:
        self._suffixes = suffixes
        super().__init__(path, **kwargs)

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        return [
            p
            for p in paths
            if not p.name.startswith(".")
            and (p.is_dir() or p.suffix.lower() in self._suffixes)
        ]


class FilePickerScreen(ModalScreen[Path | None]):
    """Pick a file: click it in the tree, or type its path and press Invio."""

    BINDINGS = [Binding("escape", "dismiss(None)", "annulla", show=False)]

    DEFAULT_CSS = f"""
    FilePickerScreen {{ align: center middle; background: #0b0f14 70%; }}
    FilePickerScreen #file-finestra {{
        width: 100; max-width: 95%; height: 80%;
        background: #121821; border: round {ACCENT}; padding: 1 2;
    }}
    FilePickerScreen #file-titolo {{ text-style: bold; color: {ACCENT}; }}
    FilePickerScreen #file-aiuto {{ margin-bottom: {GAP_Y}; }}
    FilePickerScreen #file-percorso {{ margin-bottom: {GAP_Y}; }}
    FilePickerScreen #file-albero {{ height: 1fr; background: #0b0f14; }}
    FilePickerScreen #file-errore {{ color: {ERR}; height: auto; }}
    FilePickerScreen #file-pulsanti {{ height: auto; margin-top: {GAP_Y}; }}
    FilePickerScreen #file-pulsanti Button {{ margin-right: {GAP_X}; }}
    """

    def __init__(self, title: str, start: Path, suffixes: tuple[str, ...]) -> None:
        super().__init__()
        self._title = title
        self._start = start
        self._suffixes = tuple(s.lower() for s in suffixes)

    def compose(self) -> ComposeResult:
        with Vertical(id="file-finestra"):
            yield Static(Text(self._title), id="file-titolo")
            yield Static(
                Text(
                    f"Clic su un file ({', '.join(self._suffixes)}) oppure scrivi il percorso e premi Invio.",
                    style=DIM,
                ),
                id="file-aiuto",
            )
            yield Input(str(self._start), id="file-percorso")
            yield _FileTree(self._start, self._suffixes, id="file-albero")
            yield Static("", id="file-errore")
            with Horizontal(id="file-pulsanti"):
                yield Button("Annulla", id="file-annulla")
                yield Button("Apri", id="file-apri", variant="primary")

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        event.stop()
        self._choose(Path(event.path))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._choose(Path(event.value.strip()).expanduser())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "file-annulla":
            self.dismiss(None)
        else:
            value = self.query_one("#file-percorso", Input).value.strip()
            self._choose(Path(value).expanduser())

    def _choose(self, path: Path) -> None:
        error = self.query_one("#file-errore", Static)
        if path.is_dir():
            self.query_one(_FileTree).path = path
            error.update("")
            return
        if not path.is_file():
            error.update(Text(f"Il file {path} non esiste."))
            return
        if path.suffix.lower() not in self._suffixes:
            error.update(Text(f"Serve un file {' o '.join(self._suffixes)}."))
            return
        self.dismiss(path)


# --- outcome ------------------------------------------------------------------------


def outcome_text(
    report: WriteReport | None,
    error: TlkError | None,
    labels: dict[int, str],
    typed: set[int],
) -> Text:
    """The ``WriteReport`` in plain Italian: what was written and verified, the backup."""
    text = Text()
    if isinstance(error, ReadbackMismatch):
        text.append("La rilettura non coincide con quanto scritto\n\n", style=f"bold {ERR}")
    elif isinstance(error, WriteFailed):
        text.append("Scrittura interrotta\n\n", style=f"bold {ERR}")
    elif report is not None and not report.written:
        text.append("Nessuna modifica\n\n", style=f"bold {ACCENT}")
        text.append("I valori sul dispositivo erano già quelli richiesti: non ho scritto niente.\n")
        return text
    else:
        text.append("Scrittura riuscita\n\n", style=f"bold {OK}")
    if error is not None:
        text.append(error.message + "\n\n")
    if report is None:
        return text
    if report.written:
        text.append("Parametri scritti:\n", style="bold")
        for pid, value in report.written.items():
            verified = report.verified.get(pid)
            if verified is True:
                mark, style = "✓ riletto uguale", OK
            elif verified is False:
                mark, style = "✗ riletto diverso", ERR
            else:
                mark, style = "? non riletto", WARN
            text.append(f"  {pid:>6}  {labels.get(pid) or f'Parametro {pid}'}: ")
            text.append(shown(secret_shown(pid, value, typed)), style=ACCENT)
            text.append(f"   {mark}\n", style=style)
    if report.uncertain:
        text.append("\nInviati senza conferma, potrebbero essere stati applicati: ", style=WARN)
        text.append(", ".join(str(pid) for pid in report.uncertain) + "\n", style=WARN)
    if report.error and error is None:
        # Written and verified, but leaving config mode was not confirmed.
        text.append(f"\nAttenzione: {report.error}\n", style=WARN)
    if report.backup is not None:
        text.append("\nBackup della configurazione precedente:\n", style="bold")
        text.append(f"  {report.backup}\n")
    return text
