"""Demo for the README recordings: a fake device, sample metadata, a live log.

    uv run python docs/demo/demo.py prepara DIR   # data folder: sample metadata, server.yaml
    TLK_DATA_DIR=DIR uv run python docs/demo/demo.py tui [--senza-animazione]

Everything is synthetic: the device answers from ``tests/fixtures`` and the
metadata table is written here (types, limits and sections chosen by us, no
Teltonika text). The log of ``tests/fixtures`` is replayed with the current
time, and the diagnosis listens for a few seconds instead of 60, so the
recording stays short. The tapes in this folder use it (README: «Registrazioni del README»).
"""

import itertools
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from tlk.connection import fake_device, open_session
from tlk.metadata.params import ParamSpec
from tlk.metadata.store import ModelKey, _save, data_dir

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"

DIAGNOSIS_SECONDS = 8
LOG_LINE_SECONDS = 0.35
LOG_TIME = re.compile(r"^\[\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}\]")

SERVERS = [
    {"nome": "Server di prova", "server": "test.example.com", "porta": 5027},
    {"nome": "Server di produzione", "server": "gps.example.org", "porta": 5027, "nota": "solo dopo il collaudo"},
]

# Sample sections by id range: the page names the importer would find, in menu order.
SECTIONS = [
    ("System", range(100, 1000)),
    ("GPRS", range(2000, 2100)),
    ("SMS \\ Call Settings", range(3000, 4000)),
    ("Data Acquisition", range(10000, 11000)),
    ("Features", range(11000, 13000)),
    ("User Interface", range(13000, 15000)),
]

CHOICES = {
    102: {"0": "Spento", "1": "Sonno leggero", "2": "Sonno profondo"},
    2000: {"0": "Spenta", "1": "Accesa"},
    2006: {"0": "TCP", "1": "UDP"},
}
STRING_LENGTH = {2001: 32, 2002: 30, 2003: 30, 2004: 55, 2007: 55}
PORTS = {2005, 2008}


def _spec(pid: int, value: str, section: str) -> ParamSpec:
    if pid in CHOICES:
        return ParamSpec(pid, "", "enum", choices=CHOICES[pid], section=section)
    if pid in PORTS:
        return ParamSpec(pid, "", "int", min=0, max=65535, section=section)
    if pid in STRING_LENGTH or not value.lstrip("-").replace(".", "", 1).isdigit():
        return ParamSpec(pid, "", "string", max_len=STRING_LENGTH.get(pid, 64), section=section)
    if "." in value:
        return ParamSpec(pid, "", "float", min=0, max=1000, section=section)
    return ParamSpec(pid, "", "int", min=0, max=max(65535, int(value)), section=section)


def prepara(folder: Path) -> None:
    os.environ["TLK_DATA_DIR"] = str(folder)
    session = open_session(fake_device(FIXTURES))
    try:
        info, config = session.info(), session.read_config()
    finally:
        session.close()
    table = {}
    for name, ids in SECTIONS:
        for pid in ids:
            if pid in config:
                table[pid] = _spec(pid, config[pid], name)
    _save(ModelKey(hw=info.hardware, cfg_version=info.cfg_version, fm_type="GH5200"), table)
    (data_dir() / "server.yaml").write_text(yaml.safe_dump(SERVERS, allow_unicode=True, sort_keys=False), "utf-8")
    print(f"Dati della demo in {data_dir()}: {len(table)} parametri descritti.")


def tui(animazione: bool) -> int:
    from tlk.tui import app as tui_app
    from tlk.tui import tasks as tui_tasks

    tui_tasks.DIAGNOSIS_SECONDS = DIAGNOSIS_SECONDS
    lines = [
        line
        for line in (FIXTURES / "log_esempio.txt").read_text("utf-8").splitlines()
        if line.startswith("[")
    ]
    current = {}

    def factory():
        fake = fake_device(FIXTURES)
        current["fake"] = fake
        return open_session(fake)

    def replay() -> None:
        for line in itertools.cycle(lines):
            time.sleep(LOG_LINE_SECONDS)
            if fake := current.get("fake"):
                # Live times: the log looks current and the server's last answer (in the
                # fixture status) is old, so the diagnosis has something to say.
                now = datetime.now(timezone.utc).strftime("[%Y.%m.%d %H:%M:%S]")
                fake.emit_log([LOG_TIME.sub(now, line)])

    threading.Thread(target=replay, daemon=True).start()
    original = tui_app.session_factory
    tui_app.session_factory = lambda *_: factory
    try:
        return tui_app.run(animazione=animazione)
    finally:
        tui_app.session_factory = original


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["prepara", folder]:
            prepara(Path(folder))
        case ["tui"]:
            sys.exit(tui(animazione=True))
        case ["tui", "--senza-animazione"]:
            sys.exit(tui(animazione=False))
        case _:
            sys.exit(__doc__)
