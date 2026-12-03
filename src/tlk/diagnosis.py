"""Findings: what is wrong (or fine) on a device, in plain Italian.

``diagnose`` is pure. It reads the device info, the status (see
``tlk.status`` for the contract: ``None`` means unknown), the log events and
the configuration, and never claims a problem from an unknown value. Findings
use ``LogEvent.message`` only, never ``raw`` (it can hold credentials).
"""

import re
from dataclasses import dataclass
from typing import Literal

from tlk.logparse import LogEvent, epoch_seconds
from tlk.session import DeviceInfo
from tlk.status import DeviceStatus

# A server answer older than this, compared with the newest thing we know
# (event or status time), counts as "no answer" while GPRS is active.
STALE_RESPONSE_MINUTES = 10

VODAFONE_OPERATOR = 22210
VODAFONE_2G_APN = "web.omnitel.it"

# Parameters read from the configuration.
_SLEEP, _TIME_SYNC, _APN, _SERVER, _PORT = 102, 107, 2001, 2004, 2005
# Values of 107 (when records are generated): 0 After Position Fix, 1 Always, 2 After Time Sync.
_AFTER_POSITION_FIX = "0"
_AFTER_TIME_SYNC = "2"
_SLEEP_OFF = "0"

Severity = Literal["ok", "attenzione", "problema"]
_ORDER = {"problema": 0, "attenzione": 1, "ok": 2}

_PDP_REJECTED = re.compile(r"rifiutato la connessione dati.*causa (\d+)")
_HOME_MODE = re.compile(r"Home on (Stop|Moving)")


@dataclass(frozen=True)
class Finding:
    severity: Severity
    title: str
    detail: str


def _sim_finding(info: DeviceInfo) -> Finding | None:
    state = info.sim1.strip()
    if not state or state.upper() == "WORKING":
        return None
    if state.upper() == "ABSENT":
        return Finding(
            "problema",
            "SIM assente",
            "Il dispositivo non vede la SIM: spegnilo, controlla che la SIM sia inserita bene e riaccendilo.",
        )
    # A state we do not know is not proof of a fault.
    return Finding(
        "attenzione",
        "SIM in uno stato insolito",
        f"La SIM è nello stato «{state}», non «WORKING». Controlla che non chieda il PIN e che sia attiva.",
    )


def _registration_finding(status: DeviceStatus) -> Finding | None:
    if status.operator == 0 and status.modem == 1:
        return Finding(
            "problema",
            "Non registrato in rete",
            "Il dispositivo non è agganciato a nessun operatore: controlla la copertura (porta il dispositivo "
            "vicino a una finestra o all'aperto) e che la SIM sia attiva.",
        )
    return None


def _pdp_finding(status: DeviceStatus, events: list[LogEvent], config: dict[int, str]) -> Finding | None:
    """A rejected data context.

    A current problem only when ``gprs`` is known to be 0. With ``gprs`` unknown
    the rejection in the log may be history: at most an "attenzione". With
    ``gprs`` 1 data works now and an old rejection is ignored.
    """
    if status.gprs == 1:
        return None
    cause = None
    for event in events:
        if event.category == "errore":
            found = _PDP_REJECTED.search(event.message)
            if found:
                cause = found.group(1)  # the most recent one wins
    if cause is None:
        return None
    apn = config.get(_APN)  # None: configuration not read or key missing, unknown
    if apn is None:
        detail = (
            f"La rete ha rifiutato la connessione dati (causa {cause}). Non conosco l'APN impostato: "
            "leggi la configurazione e controlla che sia quello giusto per la SIM."
        )
    elif not apn.strip():
        detail = (
            f"La rete ha rifiutato la connessione dati (causa {cause}) e l'APN nella configurazione è vuoto: "
            "scrivi l'APN del tuo operatore."
        )
    else:
        apn = apn.strip()
        detail = f"La rete ha rifiutato la connessione dati (causa {cause}) con l'APN «{apn}»."
        vodafone = status.operator == VODAFONE_OPERATOR or "vodafone" in apn.lower()
        if vodafone and apn.lower() != VODAFONE_2G_APN:
            detail += (
                f" Per la rete 2G Vodafone prova «{VODAFONE_2G_APN}»: «mobile.vodafone.it» viene rifiutato."
            )
        elif vodafone:
            detail += " È già l'APN indicato per la rete 2G Vodafone: controlla che la SIM abbia i dati attivi."
        else:
            detail += " Chiedi all'operatore l'APN giusto per questa SIM e controlla che i dati siano attivi."
    if status.gprs == 0:
        return Finding("problema", "Connessione dati rifiutata dalla rete", detail)
    return Finding(
        "attenzione",
        "Il log mostra un rifiuto della connessione dati",
        detail + " Non so se la connessione dati funzioni adesso: potrebbe essere un rifiuto passato.",
    )


def _server_finding(config: dict[int, str]) -> Finding | None:
    # A key that is absent is unknown; only a value that is there and empty/0 is a claim.
    server = config.get(_SERVER)
    port = config.get(_PORT)
    if (server is not None and not server.strip()) or (port is not None and port.strip() == "0"):
        return Finding(
            "problema",
            "Nessun server configurato",
            "Il server è vuoto o la porta è 0: il dispositivo non sa dove mandare i dati. "
            "Usa «Collega a un server» per impostarli.",
        )
    return None


def _newest_time(status: DeviceStatus, events: list[LogEvent]) -> int | None:
    times = [t for t in (epoch_seconds(e.time) for e in events if e.time) if t is not None]
    times += [t for t in (status.last_record, status.last_server_response) if isinstance(t, int)]
    return max(times) if times else None


def _silent_server_finding(status: DeviceStatus, events: list[LogEvent]) -> Finding | None:
    if status.gprs != 1:
        return None
    response = status.last_server_response
    if not isinstance(response, int):
        return None  # unknown response time: no claim
    newest = _newest_time(status, events)
    if newest is None or newest - response <= STALE_RESPONSE_MINUTES * 60:
        return None
    return Finding(
        "attenzione",
        "Il server non risponde",
        f"La connessione dati è attiva ma l'ultima risposta del server è di più di {STALE_RESPONSE_MINUTES} minuti fa. "
        "Controlla server e porta e che il server sia raggiungibile.",
    )


def _still(events: list[LogEvent]) -> bool:
    mode = None
    for event in events:
        found = _HOME_MODE.search(event.message)
        if found:
            mode = found.group(1)
    return mode == "Stop"


def _sleep_finding(events: list[LogEvent], config: dict[int, str]) -> Finding | None:
    value = config.get(_SLEEP)
    if value is None or value.strip() == _SLEEP_OFF or not _still(events):
        return None
    return Finding(
        "attenzione",
        "Da fermo con il sonno attivo: pochi record",
        "Con la modalità sonno attiva e il dispositivo fermo i record arrivano al massimo una volta "
        "all'ora, quindi può sembrare che non funzioni. Per provarlo muovi il dispositivo o spegni il sonno.",
    )


def _record_start_finding(status: DeviceStatus, events: list[LogEvent], config: dict[int, str]) -> Finding | None:
    """Records held back by parameter 107 (0 After Position Fix, 1 Always, 2 After Time Sync)."""
    mode = config.get(_TIME_SYNC)
    if mode is None:
        return None
    mode = mode.strip()
    if mode == _AFTER_TIME_SYNC and status.gprs != 1 and any("NTP" in event.message for event in events):
        return Finding(
            "attenzione",
            "Record fermi in attesa dell'orario",
            "I record partono solo dopo la sincronizzazione dell'orario e la sincronizzazione non riesce: "
            "finché non c'è una connessione dati il dispositivo non genera record. "
            "Sistema prima la connessione dati.",
        )
    if mode == _AFTER_POSITION_FIX and status.gnss_fix == 0:
        return Finding(
            "attenzione",
            "Record fermi in attesa della posizione GPS",
            "I record partono solo quando il GPS ha trovato la posizione e adesso non l'ha trovata: "
            "al chiuso il dispositivo non genera record. Portalo all'aperto o cambia quando generare i record.",
        )
    return None


def _unchecked(info: DeviceInfo, status: DeviceStatus, config: dict[int, str]) -> list[str]:
    """What diagnose could not look at, for the neutral wording of the ok finding."""
    missing = []
    if not info.sim1.strip():
        missing.append("lo stato della SIM")
    if status.operator is None and status.modem is None:
        missing.append("la registrazione in rete")
    if status.gprs is None:
        missing.append("la connessione dati")
    if not config:
        missing.append("la configurazione (server, sonno, orario)")
    return missing


def diagnose(
    info: DeviceInfo,
    status: DeviceStatus,
    events: list[LogEvent],
    config: dict[int, str],
) -> list[Finding]:
    """What is wrong with the device, worst first; one ``ok`` when nothing is."""
    checks = (
        _sim_finding(info),
        _registration_finding(status),
        _pdp_finding(status, events, config),
        _server_finding(config),
        _silent_server_finding(status, events),
        _sleep_finding(events, config),
        _record_start_finding(status, events, config),
    )
    findings = [f for f in checks if f is not None]
    findings.sort(key=lambda f: _ORDER[f.severity])  # stable: rule order kept inside a level
    if not findings:
        missing = _unchecked(info, status, config)
        if missing:
            return [
                Finding(
                    "ok",
                    "Nessun problema trovato, ma il controllo è parziale",
                    "Non ho potuto controllare: " + ", ".join(missing) + ".",
                )
            ]
        return [
            Finding(
                "ok",
                "Tutto a posto",
                "Non ho trovato problemi: SIM, rete, server e configurazione sembrano a posto.",
            )
        ]
    return findings
