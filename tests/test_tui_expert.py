"""Expert screen: sections and parameters by ID, pending edits, write.

Same rules as test_tui_shell: no test opens a real serial port, the app gets a
session factory over a ``FakeDevice`` (whose configuration has the 6173 ids of
a real GH5200). Metadata tables are written by hand in the test data folder:
synthetic labels and descriptions, no Teltonika text.
"""

import json
import threading
import time

import pytest
from textual.widgets import Button, DataTable, Input, OptionList, Select, SelectionList

from tlk.metadata.params import ParamSpec
from tlk.metadata.store import ModelKey, _save, data_dir
from tlk.session import DeviceSession
from tlk.transport import SerialTransport
from tlk.tui import app as tui_app
from tlk.tui.app import TlkApp
from tlk.tui.bars import ACCENT
from tlk.tui.expert import (
    ALL,
    ExpertScreen,
    limits_text,
    listed_ids,
    param_name,
    search,
    section_label,
    value_text,
)
from tlk.tui.tasks import TasksScreen
from tlk.tui.writeflow import ConfirmScreen

from test_tui_shell import BUTTON_REST, QUIET, SIZE, Devices, assert_spaced, at_home, wait_for

SMALL = (120, 36)
SECRET = "segreto123"


@pytest.fixture(autouse=True)
def safe_environment(tmp_path, monkeypatch):
    """Data in tmp, no real device."""
    monkeypatch.setenv("TLK_DATA_DIR", str(tmp_path / "dati"))
    monkeypatch.setattr(tui_app, "find_devices", lambda: [])

    def no_real_port(self):
        raise AssertionError("a test tried to open a real serial port")

    monkeypatch.setattr(SerialTransport, "open", no_real_port)


def seed_expert_model() -> None:
    """A table of the current format: two pages, one description, every kind of value."""
    specs = {
        102: ParamSpec(102, "Sleep", "enum", choices={"0": "Off", "1": "Light", "2": "Deep"}, section="Sistema"),
        103: ParamSpec(103, "Sleep wait", "int", min=1, max=3000, units="min", section="Sistema"),
        109: ParamSpec(
            109, "Sources", "bitmask", choices={"0": "Uno", "1": "Due", "2": "Tre", "3": "Quattro"},
            mask=0xF, section="Sistema",
        ),
        2001: ParamSpec(2001, "Access point", "string", max_len=32, section="Rete"),
        2002: ParamSpec(2002, "Access user", "string", max_len=30, section="Rete"),
        2003: ParamSpec(2003, "Access password", "string", max_len=30, section="Rete"),
        2004: ParamSpec(2004, "Host", "string", max_len=55, section="Rete"),
        2005: ParamSpec(
            2005, "Door", "int", min=0, max=65535, section="Rete",
            description="Synthetic door of the host. Minimum = 0, maximum = 65535",
        ),
        2006: ParamSpec(2006, "Way", "enum", choices={"0": "TCP", "1": "UDP"}, section="Rete"),
        99999: ParamSpec(99999, "Not on the device", "int", min=0, max=1, section="Fantasma"),
    }
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), specs, ["Sistema", "Rete", "Fantasma"])


def seed_empty_model() -> None:
    """A table with no parameter: every id is undescribed."""
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), {})


def seed_old_model() -> None:
    """A table of the first format: no schema, no sections, no descriptions."""
    folder = data_dir() / "modelli"
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "modello": "GH52:1",
        "versione_cfg": "7.0.47",
        "fm_type": "GH5200",
        "parametri": {"2005": {"id": 2005, "label_en": "Door", "ptype": "int", "min": 0, "max": 65535}},
    }
    (folder / "GH52_1_7.0.47.json").write_text(json.dumps(data), encoding="utf-8")


def text_of(widget) -> str:
    content = widget.content
    return content.plain if hasattr(content, "plain") else str(content)


def setparams(fake) -> list[bytes]:
    return [data for data in fake.received if data.startswith(b":cfg_setparam")]


async def open_expert(pilot, app: TlkApp) -> ExpertScreen:
    await at_home(pilot, app)
    await pilot.press("9")
    await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
    screen = app.screen
    await wait_for(pilot, lambda: screen.loaded, timeout=10, what="configuration read")
    await pilot.pause(0.05)
    return screen


def table(screen: ExpertScreen) -> DataTable:
    return screen.query_one("#esperto-tabella", DataTable)


def cell(screen: ExpertScreen, pid: int) -> str:
    return table(screen).get_cell(str(pid), "valore").plain


def cursor_id(screen: ExpertScreen) -> int:
    t = table(screen)
    return int(t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value)


async def go_to(pilot, screen: ExpertScreen, pid: int) -> None:
    """Search the id and land on its row, then close the search."""
    await pilot.press("slash")
    box = screen.query_one("#esperto-cerca", Input)
    box.value = ""
    await pilot.press(*str(pid), "enter")
    await wait_for(pilot, lambda: cursor_id(screen) == pid, what=f"row {pid}")
    await pilot.press("escape")
    await pilot.pause()


async def edit(pilot, screen: ExpertScreen, pid: int, value: str) -> None:
    await go_to(pilot, screen, pid)
    await pilot.press("enter")
    await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
    editor = screen.query_one("#esperto-valore", Input)
    await wait_for(pilot, lambda: editor.has_focus, what="editor focused")
    editor.value = ""
    await pilot.press(*value, "enter")
    await pilot.pause()


async def leave(pilot, app: TlkApp, screen: ExpertScreen) -> None:
    """Esc from the table: the sections first, then the tasks."""
    await pilot.press("escape")
    await wait_for(pilot, lambda: screen.query_one("#esperto-sezioni").has_focus, what="sections")
    await pilot.press("escape")
    await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks")


async def click_bar(pilot, screen, name: str) -> None:
    """Click a key-bar button once it is at rest: a Button ignores a click while its
    «active» effect of a previous press (0.2 s) still shows."""
    button = screen.query_one(f"#tasto-{name}", Button)
    await wait_for(
        pilot, lambda: button.display and button.region.area and not button.has_class("-active"),
        what=f"key {name} at rest",
    )
    await pilot.click(f"#tasto-{name}")


async def confirm(pilot, app: TlkApp) -> ConfirmScreen:
    await wait_for(
        pilot, lambda: isinstance(app.screen, ConfirmScreen) and app.screen.armed, what="confirmation"
    )
    screen = app.screen
    await pilot.pause(BUTTON_REST)
    return screen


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


def everything_shown(screen: ExpertScreen) -> str:
    """Every text of the screen: table cells, detail box, notices."""
    t = table(screen)
    rows = [" | ".join(c.plain for c in t.get_row_at(i)) for i in range(t.row_count)]
    statics = [text_of(w) for w in screen.query("Static")]
    return "\n".join(rows + statics)


# --- helpers without Textual -------------------------------------------------------------


def test_names_prefer_italian_then_the_configurator_label_then_the_id():
    spec = ParamSpec(2005, "Door", "int")
    assert param_name(2005, spec, {2005: "Porta"}) == "Porta"
    assert param_name(2005, spec, {}) == "Door"
    assert param_name(2005, ParamSpec(2005, "", "int"), {}) == "Parametro 2005"
    assert param_name(7, None, {}) == "Parametro 7"


def test_the_keyword_is_never_listed():
    assert listed_ids({10: "chiave", 2005: "5070", 101: "4"}) == [101, 2005]


def test_values_and_limits_are_spelled_out():
    way = ParamSpec(2006, "Way", "enum", choices={"0": "TCP", "1": "UDP"})
    assert value_text(way, "1") == "UDP (1)"
    assert value_text(way, "7") == "7"
    bits = ParamSpec(109, "Sources", "bitmask", choices={"0": "Uno", "1": "Due", "2": "Tre"})
    assert value_text(bits, "6") == "6 (Due, Tre)"
    assert value_text(None, "") == "(vuoto)"
    assert limits_text(ParamSpec(103, "x", "int", min=1, max=3000, units="min")) == "1–3000 min"
    assert limits_text(way) == "TCP · UDP"
    assert limits_text(ParamSpec(2001, "x", "string", max_len=32)) == "testo, 32 car."
    assert limits_text(None) == "non descritto"


def test_search_finds_the_id_first_then_names_in_both_languages():
    specs = {2005: ParamSpec(2005, "Door", "int"), 2004: ParamSpec(2004, "Host", "string")}
    ids = [2004, 2005, 20050, 1000]
    assert search("2005", ids, specs, {}) == [2005, 20050]
    assert search("porta", ids, specs, {2005: "Porta"}) == [2005]
    assert search("HOST", ids, specs, {}) == [2004]
    assert search("  ", ids, specs, {}) == []


# --- the screen -------------------------------------------------------------------------


async def test_sections_come_from_the_metadata_with_the_whole_id_view_last():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        menu = screen.query_one("#esperto-sezioni", OptionList)
        labels = [menu.get_option_at_index(i).prompt.plain for i in range(menu.option_count)]
        # The page with no id on the device is not listed.
        assert [label.rsplit(" (", 1)[0].strip() for label in labels] == [
            "Sistema",
            "Rete",
            "Tutti i parametri (ID)",
        ]
        assert screen.section == "Sistema"
        assert [int(k.value) for k in table(screen).rows] == [102, 103, 109]
        assert not text_of(screen.query_one("#esperto-suggerimento"))


async def test_searching_2005_goes_to_its_row_in_the_whole_id_view():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await pilot.press("slash")
        await pilot.press(*"2005", "enter")
        await wait_for(pilot, lambda: screen.section == ALL, what="whole id view")
        assert table(screen).row_count == 6173
        assert cursor_id(screen) == 2005
        assert "Porta (2005)" in text_of(screen.query_one("#esperto-nome"))
        description = text_of(screen.query_one("#esperto-descrizione-testo"))
        assert "Descrizione originale (in inglese)" in description
        assert "Synthetic door" in description


async def test_searching_a_name_finds_it_in_italian_and_in_english():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await pilot.press("slash", *"Porta", "enter")
        await wait_for(pilot, lambda: cursor_id(screen) == 2005, what="row 2005 by Italian name")
        box = screen.query_one("#esperto-cerca", Input)
        box.value = ""
        await pilot.press(*"Sleep wait", "enter")
        await wait_for(pilot, lambda: cursor_id(screen) == 103, what="row 103 by English label")


async def test_an_edit_is_pending_with_the_old_value_and_undo_removes_it():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        assert "5027" in cell(screen, 2005) and "era 5070" in cell(screen, 2005)
        assert "1 modifica da scrivere" in text_of(screen.query_one("#esperto-in-sospeso"))
        await pilot.press("u")
        await pilot.pause()
        assert cell(screen, 2005) == "5070"
        assert not screen.pending
        assert text_of(screen.query_one("#esperto-in-sospeso")) == ""
    assert not setparams(devices.fake)


async def test_the_undo_button_works_with_the_mouse():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.click("#esperto-annulla")
        await pilot.pause(BUTTON_REST)
        assert not screen.pending and cell(screen, 2005) == "5070"


async def test_write_shows_the_confirmation_then_the_outcome():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        dialog = await confirm(pilot, app)
        assert "5027" in dialog.plain and "5070" in dialog.plain
        await pilot.click("#conferma-si")
        text = await outcome(pilot, app)
        assert "Scrittura riuscita" in text and "2005" in text and "riletto uguale" in text
        assert "backup" in text.lower()
        assert not screen.pending
        await pilot.click("#esito-chiudi")
        await wait_for(pilot, lambda: screen.query_one("#esperto-lavoro").display, what="table back")
        await wait_for(pilot, lambda: screen.loaded, what="table ready")
        assert cell(screen, 2005) == "5027"
    assert setparams(devices.fake) == [b":cfg_setparam:2005:5027\r"]


async def test_the_write_button_works_with_the_mouse_and_cancel_writes_nothing():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.click("#esperto-scrivi")
        await confirm(pilot, app)
        await pilot.click("#conferma-no")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="back to the table")
        assert screen.pending == {2005: "5027"}
    assert not setparams(devices.fake)


async def test_sections_and_rows_are_reachable_with_the_mouse():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        menu = screen.query_one("#esperto-sezioni", OptionList)
        await pilot.click(menu, offset=(3, 1))  # «Rete», the second page
        await wait_for(pilot, lambda: screen.section == "Rete", what="section clicked")
        index = [int(k.value) for k in table(screen).rows].index(2005)
        await pilot.pause()
        await pilot.click(table(screen), offset=(2, 1 + index))  # the header is the first line
        await wait_for(pilot, lambda: cursor_id(screen) == 2005, what="row clicked")
        assert not screen.query("#esperto-valore")
        await pilot.click(table(screen), offset=(2, 1 + index))  # again: edit it
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor by click")
        editor = screen.query_one("#esperto-valore", Input)
        editor.value = "5027"
        await pilot.click("#esperto-applica")
        await wait_for(pilot, lambda: screen.pending == {2005: "5027"}, what="applied by click")


async def test_a_value_typed_without_invio_is_written_too():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        screen.query_one("#esperto-valore", Input).value = "5027"
        await pilot.click("#esperto-scrivi")
        dialog = await confirm(pilot, app)
        assert "5027" in dialog.plain


async def test_an_invalid_value_is_explained_next_to_the_field_and_stays_out():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "70000")
        assert "65535" in text_of(screen.query_one("#esperto-errore"))
        assert not screen.pending
        assert screen.query_one("#esperto-valore", Input).has_focus  # still editing


async def test_an_undescribed_id_takes_text_and_warns_that_it_cannot_be_checked():
    seed_empty_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        assert screen.section == ALL
        await go_to(pilot, screen, 2004)
        assert "il tool non può controllare questo valore" in text_of(screen.query_one("#esperto-nota"))
        await edit(pilot, screen, 2004, "altro.example.org")
        assert screen.pending == {2004: "altro.example.org"}
        assert "era server.example.com" in cell(screen, 2004)


async def test_without_metadata_only_the_whole_id_view_and_the_import_hint():
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        menu = screen.query_one("#esperto-sezioni", OptionList)
        assert menu.option_count == 1
        assert menu.get_option_at_index(0).prompt.plain.strip().startswith("Tutti i parametri (ID)")
        assert table(screen).row_count == 6173
        assert "tlk importa-configurator" in text_of(screen.query_one("#esperto-suggerimento"))


async def test_a_table_of_the_old_format_asks_to_import_again():
    seed_old_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        hint = text_of(screen.query_one("#esperto-suggerimento"))
        assert "tlk importa-configurator" in hint and "versione precedente" in hint
        assert screen.section == ALL
        assert limits_text(screen.specs[2005]) == "0–65535"


async def test_an_enum_is_edited_with_a_select():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2006)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-scelta"), what="select")
        select = screen.query_one("#esperto-scelta", Select)
        assert select.value == "0"
        select.value = "1"
        await wait_for(pilot, lambda: screen.pending == {2006: "1"}, what="pending enum")
        assert "UDP" in cell(screen, 2006) and "era TCP" in cell(screen, 2006)


async def test_a_bitmask_shows_its_bits():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)  # Sistema: 102, 103, 109
        assert "14 (Due, Tre, Quattro)" in cell(screen, 109)
        table(screen).move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-bit"), what="bit list")
        bits = screen.query_one("#esperto-bit", SelectionList)
        assert sorted(bits.selected) == [1, 2, 3]
        bits.select(0)
        await wait_for(pilot, lambda: screen.pending == {109: "15"}, what="pending bitmask")


async def test_secrets_stay_masked_in_the_table_the_confirmation_and_the_outcome():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2003)
        assert cell(screen, 2003) == "(riservato)"
        await edit(pilot, screen, 2003, SECRET)
        assert screen.pending == {2003: SECRET}
        assert SECRET not in everything_shown(screen)
        assert "(riservato" in cell(screen, 2003)
        await edit(pilot, screen, 2002, "utente-nuovo")
        assert "utente-nuovo" not in everything_shown(screen)
        await pilot.press("w")
        dialog = await confirm(pilot, app)
        assert SECRET not in dialog.plain and "utente-nuovo" not in dialog.plain
        await pilot.click("#conferma-si")
        text = await outcome(pilot, app)
        assert SECRET not in text and "utente-nuovo" not in text
    assert devices.fake.params[2003] == SECRET


async def test_keys_typed_in_the_editor_and_the_search_stay_there():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2004)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        editor = screen.query_one("#esperto-valore", Input)
        await wait_for(pilot, lambda: editor.has_focus, what="editor focused")
        editor.value = ""
        await pilot.press(*"wu/lqr9")
        await pilot.pause()
        assert isinstance(app.screen, ExpertScreen) and editor.value == "wu/lqr9"
        # The first Esc closes the editor, the second goes back to the tasks.
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ExpertScreen) and not screen.query("#esperto-valore")
        assert not screen.pending
        await pilot.press("slash", *"wuql")
        await pilot.pause()
        assert screen.query_one("#esperto-cerca", Input).value == "wuql"
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ExpertScreen)
        await pilot.press("escape")  # the table: the sections, then the tasks
        await wait_for(pilot, lambda: screen.query_one("#esperto-sezioni").has_focus, what="sections")
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="back to the tasks")


async def test_a_readback_mismatch_offers_the_restore_of_the_backup_on_the_tasks_screen():
    seed_expert_model()
    devices = Devices(ignore_writes=True)
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        text = await outcome(pilot, app)
        assert "rilettura non coincide" in text
        await pilot.click("#ripristina-backup")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks screen")
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")


async def test_the_whole_id_view_of_6173_ids_stays_responsive():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        started = time.monotonic()
        screen.show_section(ALL)
        await pilot.pause()
        assert time.monotonic() - started < 2.0
        assert table(screen).row_count == 6173
        assert not screen.query("DataTable Static")  # rows are not widgets
        assert table(screen).has_focus
        started = time.monotonic()
        await pilot.press("ctrl+end")
        await pilot.pause()
        assert cursor_id(screen) == 70085 and time.monotonic() - started < 1.0


async def test_a_task_waits_while_the_expert_reads(monkeypatch):
    seed_expert_model()
    release = threading.Event()
    read = DeviceSession.read_config

    def slow_read(self):
        release.wait(10)
        return read(self)

    monkeypatch.setattr(DeviceSession, "read_config", slow_read)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("9")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
        screen = app.screen
        await wait_for(pilot, lambda: screen.busy is not None, what="reading")
        await pilot.press("escape")  # leaving during the read is allowed
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks")
        await pilot.press("1")
        await pilot.pause(0.2)
        assert not app.screen.query("#compito-server")  # the device is held
        release.set()
        await wait_for(pilot, lambda: screen.loaded, what="late result kept")
        await pilot.press("1")
        await wait_for(pilot, lambda: app.screen.query("#compito-server"), what="task opens now")


async def test_a_new_device_drops_the_pending_edits():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        assert screen.pending
        await leave(pilot, app, screen)
        old = app.session
        app.connect(devices)  # another session (the same factory: a fresh device)
        await wait_for(pilot, lambda: app.session is not None and app.session is not old, what="reconnect")
        await at_home(pilot, app)
        await pilot.press("9")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
        await wait_for(pilot, lambda: screen.loaded and screen._session is app.session, what="read again")
        assert not screen.pending


async def reconnect_to_expert(pilot, app: TlkApp, devices: Devices) -> ExpertScreen:
    """After a lost device: connect again (a fresh fake) and open the expert screen."""
    old = app.session
    app.connect(devices)
    await wait_for(pilot, lambda: app.session is not None and app.session is not old, what="reconnect")
    await at_home(pilot, app)
    await pilot.press("9")
    await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
    return app.screen


async def test_a_confirmation_lost_with_the_device_does_not_block_the_next_write():
    seed_expert_model()
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        app.report_lost(app.session, "Cavo staccato.")  # the stack goes back to the connect screen
        await wait_for(pilot, lambda: len(app.screen_stack) == 1, what="connect screen")
        assert await reconnect_to_expert(pilot, app, devices) is screen
        await wait_for(pilot, lambda: screen.loaded and screen._session is app.session, what="read again")
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        dialog = await confirm(pilot, app)
        assert "5027" in dialog.plain


async def test_a_pulled_cable_during_the_write_keeps_the_outcome_after_the_reconnect():
    seed_expert_model()
    devices = Devices(disconnect_after=":cfg_setparam")
    app = TlkApp(devices, status_interval=0.3)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        await wait_for(pilot, lambda: screen.query("#esito-testo"), timeout=20, what="outcome")
        await wait_for(pilot, lambda: app.session is None, timeout=10, what="device lost")
        text = text_of(screen.query_one("#esito-testo"))
        assert "Scrittura interrotta" in text and "backup" in text.lower()
        assert await reconnect_to_expert(pilot, app, Devices()) is screen
        await pilot.pause(0.3)
        assert screen.query("#esito-testo")  # still there after the reconnect
        assert text_of(screen.query_one("#esito-testo")) == text
        assert not screen.pending
        await wait_for(pilot, lambda: outcome_ready(app), what="outcome ready for a click")
        await pilot.click("#esito-chiudi")
        await wait_for(pilot, lambda: screen.loaded and screen._session is app.session, what="read again")


async def test_escape_waits_for_the_outcome_of_a_write(monkeypatch):
    seed_expert_model()
    release = threading.Event()
    write = DeviceSession.write_config

    def slow_write(self, changes, specs):
        release.wait(10)
        return write(self, changes, specs)

    monkeypatch.setattr(DeviceSession, "write_config", slow_write)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        await wait_for(pilot, lambda: screen.busy is not None, what="writing")
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert app.screen is screen
        release.set()
        await outcome(pilot, app)
        assert_spaced(screen)  # the outcome panel at 120x36


@pytest.mark.parametrize("size", [SMALL, SIZE])
async def test_nothing_is_glued_in_any_state(size):
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        screen = await open_expert(pilot, app)
        assert_spaced(screen)
        for key in screen.query("#barra-tasti Button"):  # every key fits, none cut
            assert key.region.right <= size[0], key.id
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="input editor")
        await pilot.press("7", "0", "0", "0", "0", "enter")  # with its error next to it
        await pilot.pause()
        assert_spaced(screen)
        await pilot.press("escape")
        await go_to(pilot, screen, 2006)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-scelta"), what="select editor")
        await pilot.pause()
        assert_spaced(screen)
        await pilot.press("escape", "slash", *"porta")
        await pilot.pause()
        assert_spaced(screen)
        await pilot.press("escape")
        screen.show_section("Sistema")
        table(screen).move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-bit"), what="bit editor")
        await pilot.pause()
        assert_spaced(screen)


@pytest.mark.parametrize("size", [SMALL, SIZE])
@pytest.mark.parametrize("seed", [None, seed_old_model])
async def test_nothing_is_glued_with_the_hints(size, seed):
    if seed:
        seed()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        screen = await open_expert(pilot, app)
        assert text_of(screen.query_one("#esperto-suggerimento"))
        assert_spaced(screen)


# --- fix round 1: readable values, Italian sections, Esc, buttons, search, minors ---------


def rendered(widget) -> str:
    """What the widget draws on screen, line by line (cut cells included)."""
    return "\n".join(widget.render_line(y).text for y in range(widget.size.height))


def rendered_row(screen: ExpertScreen, pid: int) -> tuple[int, str] | None:
    """The screen line of the table (0 = header) that shows ``pid``, and its text."""
    t = table(screen)
    for y in range(t.size.height):
        line = t.render_line(y).text
        if line.split()[:1] == [str(pid)]:
            return y, line
    return None


# The pages of the GH5200 in the metadata of configuration 7.0.47, and the name shown.
GH5200_SECTIONS = {
    "System": "Sistema",
    "GPRS": "Rete dati (GPRS)",
    "dataacquisition": "Acquisizione dati",
    "SMS \\ Call Settings": "SMS e chiamate",
    "GSM Operators": "Operatori di rete",
    "Features": "Funzioni e scenari",
    "Accelerometer Features": "Accelerometro",
    "Auto Geofence": "Recinto automatico",
    "Trip \\ Odometer": "Viaggi e contachilometri",
    "Bluetooth": "Bluetooth classico",
    "CAN Data": "Dati CAN",
    "RS232 \\ RS485": "Seriale RS232/RS485",
    "Bluetooth 40": "Bluetooth 4.0 (sensori)",
    "Keyboard": "Pulsanti",
    "User Interface": "LED e segnalazioni",
    "Beacon List": "Elenco dei beacon",
    "SMS Events List": "Eventi via SMS",
}
# Ids of the fake device's configuration, one per page.
SECTION_IDS = [102, 103, 104, 105, 106, 107, 108, 109, 112, 113, 114, 132, 133, 141, 142, 169, 170]


def test_every_gh5200_page_has_an_italian_name_and_unknown_pages_keep_theirs():
    assert len(GH5200_SECTIONS) == 17
    for name, italian in GH5200_SECTIONS.items():
        assert section_label(name) == italian
    assert section_label("  sms \\ CALL settings ") == "SMS e chiamate"  # the key is folded
    assert section_label("Pagina nuova") == "Pagina nuova"
    assert section_label(ALL) == "Tutti i parametri (ID)"


def test_a_bound_on_one_side_is_said_in_words():
    assert limits_text(ParamSpec(1, "x", "int", max=255, units="bpm")) == "fino a 255 bpm"
    assert limits_text(ParamSpec(1, "x", "float", min=0.5)) == "da 0.5"
    assert limits_text(ParamSpec(1, "x", "int")) == "numero"


def seed_gh5200_pages() -> None:
    specs = {
        pid: ParamSpec(pid, f"Synthetic {pid}", "int", min=0, max=99999, section=name)
        for pid, name in zip(SECTION_IDS, GH5200_SECTIONS)
    }
    _save(ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"), specs, list(GH5200_SECTIONS))


@pytest.mark.parametrize("size", [SMALL, SIZE])
async def test_the_sections_have_italian_names_that_fit_the_menu(size):
    seed_gh5200_pages()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        screen = await open_expert(pilot, app)
        assert text_of(screen.query_one("#esperto-titolo-sezioni")) == "SEZIONI"
        assert text_of(screen.query_one("#esperto-sezione")) == "Sistema"
        assert screen.section == "System"  # the page keeps its English key
        menu = screen.query_one("#esperto-sezioni", OptionList)
        shown_lines = [line.strip() for line in rendered(menu).splitlines() if line.strip()]
        assert shown_lines == [f"{name} (1)" for name in GH5200_SECTIONS.values()] + [
            "Tutti i parametri (ID) (6173)"
        ]
        # Room for the largest count of the real import too (410 ids in «Bluetooth 40»).
        room = menu.scrollable_content_region.width
        for name in GH5200_SECTIONS.values():
            assert len(f" {name} (410)") <= room, name
        assert_spaced(screen)


async def test_a_pending_value_cut_in_the_table_is_whole_in_the_detail_box():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SMALL) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2004, "altro.example.org")
        await pilot.pause()
        _, line = rendered_row(screen, 2004)
        assert "altro.example" in line and line.count("(era …)") == 1  # the old value does not fit
        assert "server.example" not in line
        detail = rendered(screen.query_one("#esperto-valori"))
        assert "Valore sul dispositivo: server.example.com" in detail
        assert "Da scrivere: altro.example.org" in detail
        await pilot.resize_terminal(*SIZE)  # a wider terminal: the value column grows
        await wait_for(
            pilot,
            lambda: "(era server.example.com)" in (rendered_row(screen, 2004) or (0, ""))[1],
            what="the whole old value in a wide table",
        )
        assert cursor_id(screen) == 2004 and screen.pending == {2004: "altro.example.org"}


async def test_the_detail_box_masks_secrets():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2003, SECRET)
        await pilot.pause()
        detail = rendered(screen.query_one("#esperto-valori"))
        assert "Valore sul dispositivo: (riservato)" in detail
        assert "Da scrivere: (riservato, diverso)" in detail and SECRET not in detail


async def test_write_and_undo_wait_for_an_edit():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        write = screen.query_one("#esperto-scrivi", Button)
        undo = screen.query_one("#esperto-annulla", Button)
        assert write.disabled and undo.disabled and write.variant != "primary"
        assert not screen.query_one("#esperto-rileggi", Button).disabled
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        await pilot.press("1")  # typed, not applied yet: «Scrivi» would write it
        await wait_for(pilot, lambda: not write.disabled, what="write enabled by typing")
        assert undo.disabled
        await pilot.press("escape")
        await wait_for(pilot, lambda: write.disabled, what="nothing to write again")
        await edit(pilot, screen, 2005, "5027")
        assert not write.disabled and write.variant == "primary" and not undo.disabled
        await pilot.press("u")
        await wait_for(pilot, lambda: write.disabled and undo.disabled, what="disabled after undo")
        assert write.variant != "primary"


async def test_the_escape_key_in_the_bar_does_what_esc_does(monkeypatch):
    seed_expert_model()
    release = threading.Event()
    write = DeviceSession.write_config

    def slow_write(self, changes, specs):
        release.wait(10)
        return write(self, changes, specs)

    monkeypatch.setattr(DeviceSession, "write_config", slow_write)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        await click_bar(pilot, screen, "indietro")  # first: the editor closes
        await wait_for(pilot, lambda: not screen.query("#esperto-valore"), what="editor closed by click")
        assert app.screen is screen
        await pilot.press("slash")
        await wait_for(pilot, lambda: screen.query_one("#esperto-ricerca").display, what="search open")
        await click_bar(pilot, screen, "indietro")  # then: the search closes
        await wait_for(pilot, lambda: not screen.query_one("#esperto-ricerca").display, what="search closed")
        assert app.screen is screen
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        await wait_for(pilot, lambda: screen.busy is not None, what="writing")
        await click_bar(pilot, screen, "indietro")  # during a write: refused
        await pilot.pause()
        assert app.screen is screen
        release.set()
        await outcome(pilot, app)
        await pilot.click("#esito-chiudi")
        await wait_for(pilot, lambda: screen.loaded, what="table back")
        await click_bar(pilot, screen, "indietro")  # nothing open: the sections
        await wait_for(pilot, lambda: sections(screen).has_focus, what="sections by click")
        await click_bar(pilot, screen, "indietro")  # and then back to the tasks
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks by click")


# --- walking with the arrows between the sections and the table --------------------------


def sections(screen: ExpertScreen) -> OptionList:
    return screen.query_one("#esperto-sezioni", OptionList)


def highlighted_label(screen: ExpertScreen) -> str:
    menu = sections(screen)
    assert menu.highlighted is not None
    return menu.get_option_at_index(menu.highlighted).prompt.plain  # type: ignore[union-attr]


async def focus_cycle(pilot, app: TlkApp, steps: int, key: str = "tab") -> list[str]:
    """The ids of the widgets that get the focus in turn (from the one that has it now)."""
    seen = []
    for _ in range(steps):
        await pilot.press(key)
        await pilot.pause()
        seen.append(app.focused.id or type(app.focused).__name__)
    return seen


async def test_left_goes_to_the_sections_and_right_opens_the_highlighted_one():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        assert table(screen).has_focus and screen.section == "Sistema"
        await pilot.press("left")
        await wait_for(pilot, lambda: sections(screen).has_focus, what="sections focused")
        assert "Sistema" in highlighted_label(screen)  # on the section that is open
        await pilot.press("down")
        await pilot.pause()
        assert screen.section == "Sistema"  # moving does not open
        await pilot.press("right")
        await wait_for(pilot, lambda: table(screen).has_focus, what="table focused")
        assert screen.section == "Rete" and screen._ids == [2001, 2002, 2003, 2004, 2005, 2006]
        assert "Rete" in highlighted_label(screen)
        # Enter does the same from the sections.
        await pilot.press("left", "up", "enter")
        await wait_for(pilot, lambda: table(screen).has_focus and screen.section == "Sistema", what="enter")


async def test_left_in_a_field_moves_its_cursor_and_does_not_leave_it():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        editor = screen.query_one("#esperto-valore", Input)
        await wait_for(pilot, lambda: editor.has_focus, what="editor focused")
        await pilot.press("left")
        await pilot.pause()
        assert editor.has_focus and screen.query("#esperto-valore")
        await pilot.press("escape")
        await wait_for(pilot, lambda: not screen.query("#esperto-valore"), what="editor closed")
        await pilot.press("slash")
        await wait_for(pilot, lambda: screen.query_one("#esperto-cerca", Input).has_focus, what="search")
        await pilot.press("left")
        await pilot.pause()
        assert screen.query_one("#esperto-cerca", Input).has_focus


async def test_esc_goes_back_one_level_at_a_time_down_to_the_tasks():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        await pilot.press("escape")  # the editor first
        await wait_for(pilot, lambda: not screen.query("#esperto-valore"), what="editor closed")
        assert table(screen).has_focus
        await pilot.press("slash")
        await wait_for(pilot, lambda: screen.query_one("#esperto-cerca", Input).has_focus, what="search")
        await pilot.press("escape")  # then the search
        await wait_for(pilot, lambda: not screen.query_one("#esperto-ricerca").display, what="search closed")
        assert table(screen).has_focus
        await pilot.press("escape")  # then the table: the sections
        await wait_for(pilot, lambda: sections(screen).has_focus, what="sections")
        assert app.screen is screen
        await pilot.press("escape")  # then the sections: the tasks
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks")


async def test_the_chips_of_the_key_bar_walk_between_the_panes_like_the_arrows():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        to_sections = screen.query_one("#tasto-sezioni", Button)
        to_table = screen.query_one("#tasto-tabella", Button)
        assert to_sections.display and not to_table.display  # the table has the focus
        await click_bar(pilot, screen, "sezioni")
        await wait_for(pilot, lambda: sections(screen).has_focus, what="sections by click")
        assert to_table.display and not to_sections.display
        await pilot.press("down")
        await click_bar(pilot, screen, "tabella")
        await wait_for(pilot, lambda: table(screen).has_focus, what="table by click")
        assert screen.section == "Rete"  # the highlighted one is open, as with →
        assert to_sections.display and not to_table.display
        await click_bar(pilot, screen, "sezioni")
        await wait_for(pilot, lambda: sections(screen).has_focus, what="sections again")
        await click_bar(pilot, screen, "indietro")  # Esc from the sections: the tasks
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks by click")


async def test_the_pane_with_the_focus_is_marked():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        assert screen.has_class("foco-tabella") and not screen.has_class("foco-sezioni")
        title = screen.query_one("#esperto-titolo-sezioni")
        heading = screen.query_one("#esperto-sezione")
        assert heading.styles.color != title.styles.color  # the heading is in the accent
        await pilot.press("left")
        await wait_for(pilot, lambda: screen.has_class("foco-sezioni"), what="sections marked")
        assert not screen.has_class("foco-tabella")
        await wait_for(pilot, lambda: title.styles.color.hex.lower() == ACCENT.lower(), what="title in accent")
        await pilot.press("right")
        await wait_for(pilot, lambda: screen.has_class("foco-tabella"), what="table marked")
        await wait_for(pilot, lambda: heading.styles.color.hex.lower() == ACCENT.lower(), what="heading")


async def test_tab_follows_the_visual_order():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        sections(screen).focus()
        await pilot.pause()
        order = await focus_cycle(pilot, app, 4)
        assert order == ["esperto-tabella", "esperto-rileggi", "tasto-sezioni", "tasto-modifica"], order
        back = await focus_cycle(pilot, app, 4, key="shift+tab")
        assert back == ["tasto-sezioni", "esperto-rileggi", "esperto-tabella", "esperto-sezioni"], back
        # With the search open it sits between the sections and the table.
        await pilot.press("slash")
        await wait_for(pilot, lambda: screen.query_one("#esperto-cerca", Input).has_focus, what="search")
        sections(screen).focus()
        await pilot.pause()
        assert await focus_cycle(pilot, app, 2) == ["esperto-cerca", "esperto-tabella"]
        # With the editor open it comes after the table, before the buttons.
        await pilot.press("escape")
        await go_to(pilot, screen, 2005)
        await pilot.press("enter")
        await wait_for(pilot, lambda: screen.query("#esperto-valore"), what="editor")
        table(screen).focus()
        await pilot.pause()
        order = await focus_cycle(pilot, app, 3)
        # (the description box between them scrolls, so it takes the focus too)
        assert order == ["esperto-descrizione", "esperto-valore", "esperto-applica"], order


@pytest.mark.parametrize("size", [SMALL, SIZE])
async def test_nothing_is_glued_with_the_chips_of_either_pane(size):
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        screen = await open_expert(pilot, app)
        for state in ("table", "sections"):
            if state == "sections":
                await pilot.press("left")
                await wait_for(pilot, lambda: sections(screen).has_focus, what="sections")
            await pilot.pause()
            assert_spaced(screen)
            for key in screen.query("#barra-tasti Button"):
                if key.display:
                    assert key.region.right <= size[0], key.id
        shown = [key.id for key in screen.query("#barra-tasti Button") if key.display]
        assert "tasto-tabella" in shown and "tasto-sezioni" not in shown


def assert_centered(screen: ExpertScreen, pid: int) -> None:
    """The row is on screen with at least two rows above and below it."""
    t = table(screen)
    found = rendered_row(screen, pid)
    assert found is not None, f"row {pid} not on screen"
    y, _ = found
    last = t.scrollable_content_region.height - 1
    assert 3 <= y <= last - 2, f"row {pid} on line {y} of 1..{last}"


@pytest.mark.parametrize("size", [SMALL, SIZE])
async def test_a_search_jump_puts_the_row_in_the_middle(size):
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=size) as pilot:
        screen = await open_expert(pilot, app)
        await pilot.press("slash", *"2005", "enter")  # from «Sistema»: the whole view is filled
        await wait_for(pilot, lambda: cursor_id(screen) == 2005, what="row 2005")
        await wait_for(pilot, lambda: rendered_row(screen, 2005) is not None, what="row on screen")
        await pilot.pause()
        assert_centered(screen, 2005)
        box = screen.query_one("#esperto-cerca", Input)
        box.value = ""
        await pilot.press(*"103", "enter")  # inside the whole view, upwards
        await wait_for(pilot, lambda: cursor_id(screen) == 103, what="row 103")
        await pilot.pause()
        assert_centered(screen, 103)
        far = screen._ids[-300]  # far down
        box.value = ""
        await pilot.press(*str(far), "enter")
        await wait_for(pilot, lambda: cursor_id(screen) == far, what=f"row {far}")
        await pilot.pause()
        assert_centered(screen, far)


async def test_after_a_write_closing_the_outcome_reads_again_if_something_else_wrote(monkeypatch):
    seed_expert_model()
    reads = []
    read = DeviceSession.read_config

    def counted(self):
        reads.append(1)
        return read(self)

    monkeypatch.setattr(DeviceSession, "read_config", counted)
    devices = Devices()
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        await outcome(pilot, app)
        before = len(reads)
        devices.fake.params[2004] = "altrove.example.org"  # written by another screen meanwhile
        app.config_writes += 1
        await pilot.click("#esito-chiudi")
        await wait_for(pilot, lambda: len(reads) > before and screen.loaded, what="read again")
        assert screen.config[2004] == "altrove.example.org"


async def test_a_successful_write_closes_its_outcome_without_reading_again(monkeypatch):
    seed_expert_model()
    reads = []
    read = DeviceSession.read_config

    def counted(self):
        reads.append(1)
        return read(self)

    monkeypatch.setattr(DeviceSession, "read_config", counted)
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        await edit(pilot, screen, 2005, "5027")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        await outcome(pilot, app)
        before = len(reads)
        await pilot.click("#esito-chiudi")
        await wait_for(pilot, lambda: screen.query_one("#esperto-lavoro").display, what="table back")
        await pilot.pause()
        assert len(reads) == before and cell(screen, 2005) == "5027"


async def test_a_protected_device_is_not_asked_again_on_every_visit(monkeypatch):
    seed_expert_model()
    reads = []
    read = DeviceSession.read_config

    def counted(self):
        reads.append(1)
        return read(self)

    monkeypatch.setattr(DeviceSession, "read_config", counted)
    app = TlkApp(Devices(protected=True), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("9")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
        screen = app.screen
        notice = screen.query_one("#esperto-avviso")
        await wait_for(pilot, lambda: "protetto" in text_of(notice) and not screen.busy, what="refused")
        assert len(reads) == 1 and screen.config is None
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, TasksScreen), what="tasks")
        await pilot.press("9")
        await wait_for(pilot, lambda: app.screen is screen, what="expert again")
        await pilot.pause(0.1)
        assert len(reads) == 1 and not screen.busy  # not asked again
        assert "protetto" in text_of(notice)
        await pilot.click("#esperto-rileggi")  # an explicit retry asks
        await wait_for(pilot, lambda: len(reads) == 2 and not screen.busy, what="asked again")


async def test_a_restore_from_the_outcome_asks_before_closing_an_edited_task_and_drops_the_edits():
    seed_expert_model()
    devices = Devices(ignore_writes=True)
    app = TlkApp(devices, status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        await at_home(pilot, app)
        await pilot.press("1")
        await wait_for(pilot, lambda: app.screen.query("#compito-server"), what="server task")
        tasks = app.screen
        await wait_for(pilot, lambda: not tasks.busy, what="server task filled")
        tasks.query_one("#campo-porta", Input).value = "5099"  # an edit not written
        assert tasks.panel.has_changes()
        tasks.query_one("#compiti-elenco", OptionList).focus()
        await pilot.press("9")
        await wait_for(pilot, lambda: isinstance(app.screen, ExpertScreen), what="expert screen")
        screen = app.screen
        await wait_for(pilot, lambda: screen.loaded, timeout=10, what="configuration read")
        await edit(pilot, screen, 2005, "5027")
        await edit(pilot, screen, 2004, "altro.example.org")
        await pilot.press("w")
        await confirm(pilot, app)
        await pilot.click("#conferma-si")
        assert "rilettura non coincide" in await outcome(pilot, app)
        assert screen.pending  # the edits the device did not take
        await pilot.click("#ripristina-backup")
        await wait_for(
            pilot, lambda: isinstance(app.screen, ConfirmScreen) and app.screen.kind == "abbandona",
            what="asks about the edited task",
        )
        await pilot.pause(BUTTON_REST)
        await pilot.click("#conferma-no")  # declined: nothing changes
        await wait_for(pilot, lambda: app.screen is screen, what="back to the outcome")
        assert screen.query("#esito-testo") and screen.pending
        await wait_for(pilot, lambda: outcome_ready(app), what="outcome ready again")
        await pilot.click("#ripristina-backup")
        await wait_for(
            pilot, lambda: isinstance(app.screen, ConfirmScreen) and app.screen.armed, what="asked again"
        )
        await pilot.pause(BUTTON_REST)
        await pilot.click("#conferma-si")
        await wait_for(pilot, lambda: app.screen.query("#compito-ripristino"), what="restore panel")
        assert isinstance(app.screen, TasksScreen) and not screen.pending


async def test_sms_login_and_password_are_masked_in_the_table():
    seed_expert_model()
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        for pid in (3003, 3004):
            await go_to(pilot, screen, pid)
            assert cell(screen, pid) == "(riservato)"


async def test_a_decimal_equal_to_the_device_value_is_not_a_change():
    _save(
        ModelKey(hw="GH52:1", cfg_version="7.0.47", fm_type="GH5200"),
        {124: ParamSpec(124, "Ratio", "float", min=0, max=10, section="Sistema")},
    )
    app = TlkApp(Devices(), status_interval=QUIET)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_expert(pilot, app)
        assert screen.config[124] == "0.700000"
        assert screen.apply(124, "0.7") and screen.pending == {}
        assert screen.apply(124, "0.75") and screen.pending == {124: "0.75"}
