"""TlkApp: the interactive interface.

Serial I/O never runs on the UI thread: connecting, the status refresh (every
5 s), subscribing to the log and turning it off run in Textual thread
workers, which report back with ``post_message`` (thread safe, never
blocking: the port reader may be the caller).

The session is always closed when the app ends (``q``, Ctrl+C, Ctrl+Q, a
crash): first the log subscribers go, then one request turns the device log
off, then the port owner stops.

``q`` or Ctrl+C while a screen's job holds the device ask first: a write is
never interrupted half way («Esci comunque» waits for its end), a read is
(stopping the port owner closes config mode). The outcome of a write that
failed, or that ended while the app was waiting to quit, is printed on the
terminal after the interface closes.
"""

import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App
from textual.binding import Binding
from textual.message import Message
from textual.notifications import SeverityLevel
from textual.timer import Timer

from tlk.connection import MultipleDevices, fake_device, open_session, single_device
from tlk.errors import (
    ConnectionLost,
    MetadataMissing,
    NoDevice,
    PortBusy,
    ProtocolError,
    ReadbackMismatch,
    TlkError,
    WriteFailed,
)
from tlk.metadata.store import PRIVATE_FILE_MODE, data_dir, fm_type_for, load_table, private_dir
from tlk.session import DeviceInfo, DeviceSession, WriteReport
from tlk.status import DeviceStatus
from tlk.transport import DeviceCandidate, SerialTransport, find_devices
from tlk.tui.bars import ACCENT, BarState, KeyBar, StatusBar
from tlk.tui.connect import ConnectScreen
from tlk.tui.expert import ExpertScreen
from tlk.tui.logview import LogPanel, LogScreen
from tlk.tui.splash import SplashScreen, link_line, model_line, parameters_line, port_line
from tlk.tui.tasks import TasksScreen
from tlk.tui.writeflow import ConfirmScreen

__all__ = ["KeyBar", "StatusBar", "TlkApp", "run"]

STATUS_INTERVAL = 5.0  # seconds between two status refreshes
# A device that ignored FMBX is asked again at most this often, and only while
# no log panel is open (each attempt holds the port and the log for the timeout).
FMBX_RETRY = 60.0
ERROR_LOG = "tlk-errori.log"
APP_LOG = "tlk.log"
LOG_MAX_BYTES = 1 << 20
LOG_BACKUPS = 3
# The splash waits this long for the first status; then it says it is not read yet.
SPLASH_STATUS_WAIT = 2.0
# After the interface closed during a write, run() waits this long for its outcome.
WRITE_END_WAIT = 15.0

QUIT_WRITING = "Sto scrivendo sul dispositivo: aspetta la fine"
QUIT_TALKING = "Sto parlando con il dispositivo: aspetta la fine"
QUIT_WRITING_NOTE = (
    "Se esci adesso aspetto che la scrittura finisca (salvataggio, rilettura e uscita dalla "
    "modalità configurazione), poi chiudo: non la interrompo a metà."
)
QUIT_TALKING_NOTE = "Se esci adesso interrompo la lettura: sul dispositivo non cambia niente."
QUIT_WAITING = "Esco appena la scrittura è finita."

_error_log_lock = threading.Lock()

_logger = logging.getLogger(__name__)

SessionFactory = Callable[[], DeviceSession]


# --- messages from the workers ---------------------------------------------------------


class PortOpened(Message):
    """The port is open (first check of the splash)."""

    def __init__(self, session: DeviceSession, port: str) -> None:
        super().__init__()
        self.session = session
        self.port = port


class Connected(Message):
    def __init__(
        self, session: DeviceSession, info: DeviceInfo, model: str, described: bool = False
    ) -> None:
        super().__init__()
        self.session = session
        self.info = info
        self.model = model
        self.described = described  # a metadata table exists for this model and cfg version


class ConnectFailed(Message):
    def __init__(self, state: str, text: str, devices: list[DeviceCandidate] | None = None) -> None:
        super().__init__()
        self.state = state
        self.text = text
        self.devices = devices or []


class StatusUpdate(Message):
    def __init__(self, session: DeviceSession, status: DeviceStatus) -> None:
        super().__init__()
        self.session = session
        self.status = status


class Lost(Message):
    def __init__(self, session: DeviceSession, text: str) -> None:
        super().__init__()
        self.session = session
        self.text = text


class WriteEnded(Message):
    """A write ended (its thread noted the outcome): a quit waiting for it goes on."""


class Unexpected(Message):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text


def _rotate(path: Path) -> None:
    """``x.log`` → ``x.log.1`` … ``x.log.<LOG_BACKUPS>`` once it reaches ``LOG_MAX_BYTES``."""
    try:
        if path.stat().st_size < LOG_MAX_BYTES:
            return
    except FileNotFoundError:
        return
    for i in range(LOG_BACKUPS - 1, 0, -1):
        older = path.with_name(f"{path.name}.{i}")
        if older.exists():
            older.replace(path.with_name(f"{path.name}.{i + 1}"))
    path.replace(path.with_name(f"{path.name}.1"))


def record_error(exc: BaseException) -> Path | None:
    """Append the traceback to the error log in the data folder (never on the terminal).

    Without local variables: they could hold raw log lines with passwords.
    """
    try:
        folder = private_dir(data_dir() / "log")
        path = folder / ERROR_LOG
        with _error_log_lock:
            _rotate(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, PRIVATE_FILE_MODE)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(f"--- {datetime.now().isoformat(timespec='seconds')}\n")
                stream.write("".join(traceback.format_exception(exc)))
        return path
    except OSError:
        return None


@dataclass
class WriteOutcome:
    """How the last write of the interface ended, for the terminal after it closes."""

    text: str  # Italian, ids only (never values): what was written, the backup
    failed: bool
    exit_code: int


def write_outcome(report: WriteReport | None, error: BaseException | None) -> WriteOutcome:
    """The outcome of ``write_config`` (its report, or the error it raised)."""
    if error is None:
        assert report is not None
        if report.error:  # written and verified, leaving config mode not confirmed
            return WriteOutcome(report.error, failed=True, exit_code=0)
        if not report.written:
            return WriteOutcome("Nessuna modifica: i valori erano già quelli del dispositivo.", False, 0)
        text = f"Scrittura completata: parametri scritti, salvati e riletti uguali: {_ids(report.written)}."
        if report.backup is not None:
            text += f" Backup della configurazione precedente: {report.backup}"
        return WriteOutcome(text, failed=False, exit_code=0)
    if isinstance(error, (WriteFailed, ReadbackMismatch)):
        return WriteOutcome(error.message, failed=True, exit_code=error.exit_code)
    if isinstance(error, TlkError):
        return WriteOutcome(f"Scrittura non eseguita: {error.message}", failed=True, exit_code=error.exit_code)
    if isinstance(error, OSError):
        reason = error.strerror or str(error)
        return WriteOutcome(f"Scrittura non eseguita: errore del sistema ({reason}).", True, 30)
    return WriteOutcome("Scrittura non riuscita: errore interno di tlk.", failed=True, exit_code=1)


def _ids(params: dict[int, str]) -> str:
    return ", ".join(str(pid) for pid in params)


class TlkApp(App):
    """``session_factory`` opens the device (it may raise ``NoDevice``,
    ``MultipleDevices``, ``PortBusy``); ``session_for_port`` opens the one the
    user picks among several."""

    TITLE = "tlk"
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    Screen {{ background: #0b0f14; color: #d5dde6; }}
    Button.-primary, Button:focus {{ text-style: bold; }}
    /* With Button's own line-pad: two blanks each side of every label. */
    Button {{ padding: 0 1; }}
    Button.-textual-compact {{ padding: 0; }}
    Toast {{ background: #121821; }}
    Toast .toast--title {{ color: {ACCENT}; }}
    """
    BINDINGS = [
        Binding("l", "log", "log", show=False),
        Binding("q", "quit", "esci", show=False),
        Binding("ctrl+c", "quit", "esci", show=False),
        Binding("escape", "back", "indietro", show=False),
    ]

    def __init__(
        self,
        session_factory: SessionFactory,
        start_expert: bool = False,
        *,
        session_for_port: Callable[[str], DeviceSession] | None = None,
        status_interval: float = STATUS_INTERVAL,
        animazione: bool = False,  # run() turns it on; tests and embedders opt in
    ) -> None:
        super().__init__()
        self._factory = session_factory
        self._session_for_port = session_for_port or _serial_session
        self._start_expert = start_expert
        self._status_interval = status_interval
        self.session: DeviceSession | None = None
        self.bar_state = BarState()
        self._timer: Timer | None = None
        self._ending = False
        self._session_lock = threading.Lock()
        self._log_panels: list[LogPanel] = []
        self._log_watch: Callable[[], None] | None = None  # session.watch_log() stop
        self._log_holders = 0  # hold_log_events() not yet released (the diagnosis)
        self._status_running = False
        self._device_jobs = 0  # task jobs running (begin_device_job): no status request meanwhile
        self._own_requests = 0  # requests of the app itself (log off) holding the device
        # Job threads still running: on exit Textual cancels the workers (the
        # jobs end for the screens) while their threads still use the device.
        self._job_threads = 0
        self._jobs_lock = threading.Lock()  # _device_jobs and _own_requests change together
        self._fmbx_asked_at = 0.0  # monotonic time of the last FMBX status request
        self.config_writes = 0  # writes attempted so far: a screen showing the configuration reads it again
        self._connect_screen = ConnectScreen()
        self._animation = animazione
        self._splash: SplashScreen | None = None
        # Writes (begin_write / end_write, any thread) and the quit that waits for them.
        self._writes_running = 0
        self._writes_idle = threading.Event()
        self._writes_idle.set()
        self._last_write: WriteOutcome | None = None
        self._quit_asking = False  # the «aspetta la fine» dialog is open
        self._quit_pending = False  # «Esci comunque» during a write: exit at its end
        self._quit_during_write = False  # the outcome is printed even if it went well

    # --- lifecycle ------------------------------------------------------------------------

    def get_default_screen(self) -> ConnectScreen:
        # The bottom of the stack, never removed: the other screens are
        # installed once and only pushed and popped (they keep their state).
        return self._connect_screen

    def on_mount(self) -> None:
        self.install_screen(TasksScreen(), "compiti")
        self.install_screen(ExpertScreen(), "esperto")
        self.install_screen(LogScreen(), "log")
        if self._animation:
            # On top of the connect screen: a failure pops back to it (never removed).
            self._splash = SplashScreen()
            self.push_screen(self._splash)
        self.connect()

    async def action_quit(self) -> None:
        if self.device_busy:
            # Never between a job's commands: ask (a write is never cut short).
            self._ask_quit()
            return
        self._exit_now()

    def _exit_now(self) -> None:
        self._ending = True  # results arriving from now on are dropped
        self.exit(return_code=self.write_exit_code())

    def _ask_quit(self) -> None:
        if self._quit_pending:
            self.notify(QUIT_WAITING, title="Esci")
            return
        if self._quit_asking and any(
            isinstance(screen, ConfirmScreen) and screen.kind == "esci" for screen in self.screen_stack
        ):
            return  # already asked (a dialog popped without an answer asks again)
        self._quit_asking = True
        writing = self.writing
        self.push_screen(
            ConfirmScreen(
                QUIT_WRITING if writing else QUIT_TALKING,
                [],
                "Esci comunque",
                warning=QUIT_WRITING_NOTE if writing else QUIT_TALKING_NOTE,
                kind="esci",
                cancel_label="Resta",
            ),
            self._quit_answered,
        )

    def _quit_answered(self, leave: bool | None) -> None:
        self._quit_asking = False
        if not leave:
            return
        if self.writing:
            # The write goes on to its end (save, readback, disconnect): end_write exits.
            self._quit_pending = True
            self._quit_during_write = True
            self.notify(QUIT_WAITING, title="Esci", timeout=30)
            return
        self._exit_now()  # a read is stopped by closing the session: nothing changes

    # --- writes ---------------------------------------------------------------------------

    @property
    def writing(self) -> bool:
        return self._writes_running > 0

    def begin_write(self) -> None:
        """On the UI thread, right before the write job starts (``q`` asks from now on)."""
        with self._jobs_lock:
            self._writes_running += 1
            self._writes_idle.clear()

    def abandon_write(self) -> None:
        """The write job did not start after ``begin_write``: nothing to tell."""
        with self._jobs_lock:
            self._writes_running -= 1
            if self._writes_running == 0:
                self._writes_idle.set()

    def end_write(self, report: WriteReport | None, error: BaseException | None) -> None:
        """From the write's own thread, whatever happened (also while the app closes)."""
        outcome = write_outcome(report, error)
        with self._jobs_lock:
            self._last_write = outcome
            self._writes_running -= 1
            idle = self._writes_running == 0
            if idle:
                self._writes_idle.set()
        if idle:
            self._post(WriteEnded())

    def on_write_ended(self, message: WriteEnded) -> None:
        if self._quit_pending and not self.writing:
            self._exit_now()

    def wait_writes(self, timeout: float) -> bool:
        """Wait for a write still running (the interface closed meanwhile); True when none is."""
        return self._writes_idle.wait(timeout)

    def write_exit_code(self) -> int:
        """The exit code of the last write: 0 unless it failed."""
        last = self._last_write
        return last.exit_code if last is not None and last.failed else 0

    def exit_notice(self) -> str | None:
        """What to print on the terminal after the interface closed.

        The outcome of a write still running (it is said so), of the last write
        if it failed, or of a write the app waited for before quitting.
        """
        with self._jobs_lock:
            running, last = self._writes_running, self._last_write
        if running:
            return (
                "Uscita durante una scrittura: non so come è finita. Controlla la configurazione "
                f"con «tlk leggi»; il backup della configurazione precedente è in {data_dir() / 'backup'}"
            )
        if last is None or not (last.failed or self._quit_during_write):
            return None
        return last.text

    async def on_unmount(self) -> None:
        # Every way out passes here (q, Ctrl+C, Ctrl+Q, a crash): the session is
        # closed while the event loop still runs, off the UI thread.
        await self._end_session()

    async def _end_session(self) -> None:
        self._ending = True
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        await asyncio.to_thread(self.close_session)

    def close_session(self) -> None:
        """Log subscribers off, device log off, port closed. Idempotent, any thread."""
        self._ending = True
        with self._session_lock:
            session, self.session = self.session, None
        for panel in list(self._log_panels):
            panel.detach()
        self._unwatch()
        if session is not None:
            # No log-off request while a job holds the device (maybe in config
            # mode between two of its commands): stopping the port owner
            # interrupts the job and leaves config mode.
            _close(session, log_off=not (self.device_busy or self._job_threads))

    # --- connection -----------------------------------------------------------------------

    def connect(self, factory: SessionFactory | None = None) -> None:
        """Open the device with ``factory`` (default: the app's), in a worker."""
        if self._ending:
            return
        if factory is not None:
            self._factory = factory
        if self._connect_screen.state != "cerco":
            self._connect_screen.show("cerco")
        self._connect_worker(self._factory)

    def connect_port(self, port: str) -> None:
        """The device the user picked among several."""
        self.connect(lambda: self._session_for_port(port))

    @work(thread=True, exclusive=True, group="collegamento")
    def _connect_worker(self, factory: SessionFactory) -> None:
        try:
            session = factory()
        except MultipleDevices as exc:
            self._post(ConnectFailed("piu", "Scegli il dispositivo da usare.", exc.devices))
            return
        except NoDevice:
            self._post(ConnectFailed("nessuno", "Non trovo nessun dispositivo Teltonika collegato via USB."))
            return
        except PortBusy as exc:
            self._post(ConnectFailed("occupata", exc.message))
            return
        except TlkError as exc:
            self._post(ConnectFailed("errore", exc.message))
            return
        except OSError as exc:
            self._post(ConnectFailed("errore", f"Errore del sistema: {exc.strerror or exc}"))
            return
        except Exception as exc:  # a bug: Italian message, details in the error log
            self._unexpected(exc)
            self._post(ConnectFailed("errore", "Errore interno di tlk durante il collegamento."))
            return
        self._post(PortOpened(session, session.port))
        try:
            info = session.info()
            model = fm_type_for(info.hardware) or info.hardware
            described = _has_table(info)
        except Exception as exc:
            _close(session, log_off=False)
            if not isinstance(exc, TlkError):
                self._unexpected(exc)
            text = exc.message if isinstance(exc, TlkError) else "Errore interno di tlk."
            self._post(ConnectFailed("errore", f"Il dispositivo non risponde: {text}"))
            return
        if self._ending or not self._post(Connected(session, info, model, described)):
            _close(session, log_off=False)

    async def on_connected(self, message: Connected) -> None:
        if self._ending:
            await asyncio.to_thread(_close, message.session, log_off=False)
            return
        with self._session_lock:
            old, self.session = self.session, message.session
        if old is not None and old is not message.session:
            self.run_worker(lambda: _close(old, log_off=False), thread=True, group="chiusura")
        self.bar_state = BarState(model=message.model, info=message.info)
        self._show_bar()
        splash = self._active_splash()
        if splash is not None:
            splash.post_line("modello", model_line(message.model, message.info.firmware))
            splash.post_line("parametri", parameters_line(message.described, message.info.cfg_version))
            self.set_timer(SPLASH_STATUS_WAIT, self._splash_status_late)
        elif isinstance(self.screen, ConnectScreen):
            self._go_home()
        if self._log_panels:
            self._listen(message.session)
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_interval(self._status_interval, self.refresh_status)
        self.refresh_status()

    def on_port_opened(self, message: PortOpened) -> None:
        splash = self._active_splash()
        if splash is not None and not self._ending:
            splash.post_line("porta", port_line(message.port))

    def _go_home(self) -> None:
        self.push_screen("compiti")
        if self._start_expert:
            self._start_expert = False
            self.push_screen("esperto")

    # --- splash ---------------------------------------------------------------------------

    def _active_splash(self) -> SplashScreen | None:
        splash = self._splash
        return splash if splash is not None and splash in self.screen_stack else None

    def leave_splash(self, splash: SplashScreen) -> None:
        """The splash is over (done or skipped): the connection, if finished, goes on to the tasks."""
        if splash is not self._splash:
            return
        self._splash = None
        if splash not in self.screen_stack:
            return
        if self.screen is splash:
            self.pop_screen()
        if self.session is not None and isinstance(self.screen, ConnectScreen):
            self._go_home()

    def _splash_status_late(self) -> None:
        splash = self._active_splash()
        if splash is not None and not splash.has_line("collegamento"):
            splash.post_line("collegamento", link_line(None))

    def on_connect_failed(self, message: ConnectFailed) -> None:
        if not self._ending:
            self._back_to_connect()
            self._connect_screen.show(message.state, message.text, message.devices)

    # --- status ---------------------------------------------------------------------------

    def refresh_status(self) -> None:
        session = self.session
        # One status request at a time: a device without FMBX takes the whole
        # timeout, and requests must not pile up behind the port lock.
        if session is None or self._ending or self._status_running:
            return
        if not session.alive:
            # The cable was pulled while no request was going on.
            self._post(Lost(session, ConnectionLost().message))
            return
        if session.fmbx_missing and (
            self._log_wanted() or time.monotonic() - self._fmbx_asked_at < FMBX_RETRY
        ):
            # The device ignores FMBX: the status comes from the log, with no
            # request (a request would turn the device log off for its timeout).
            self._set_status(session, session.status_from_log())
            return
        if self._device_jobs:
            # A task holds the device (maybe in config mode, between setparam
            # and save): no request of ours in between.
            return
        self._status_running = True
        self._fmbx_asked_at = time.monotonic()
        self._status_worker(session)

    @work(thread=True, exclusive=True, group="stato")
    def _status_worker(self, session: DeviceSession) -> None:
        try:
            status = session.status()
        except ProtocolError as exc:
            self._post(Lost(session, exc.message))
            return
        except Exception as exc:
            self._unexpected(exc)
            return
        finally:
            self._status_running = False
        self._post(StatusUpdate(session, status))

    def on_status_update(self, message: StatusUpdate) -> None:
        self._set_status(message.session, message.status)

    def _set_status(self, session: DeviceSession, status: DeviceStatus) -> None:
        if session is self.session:
            self.bar_state.status = status
            self.bar_state.lost = False
            self._show_bar()
            splash = self._active_splash()
            if splash is not None and not splash.has_line("collegamento"):
                splash.post_line("collegamento", link_line(status))

    def on_lost(self, message: Lost) -> None:
        if self._ending or message.session is not self.session:
            return  # we closed it ourselves, or an old session
        with self._session_lock:
            self.session = None
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        for panel in self._log_panels:
            panel.detach()
        self._unwatch()
        self.run_worker(lambda: _close(message.session, log_off=False), thread=True, group="chiusura")
        self.bar_state.lost = True
        self._back_to_connect()
        self._connect_screen.show("perso", message.text)
        self._show_bar()

    def _back_to_connect(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()

    def _show_bar(self) -> None:
        for screen in self.screen_stack:
            for bar in screen.query(StatusBar):
                bar.show(self.bar_state)

    # --- log panels -----------------------------------------------------------------------

    def register_log_panel(self, panel: LogPanel) -> None:
        """A visible log panel: it listens to the device log (on now, and after a reconnect)."""
        if panel not in self._log_panels:
            self._log_panels.append(panel)
        if self.session is not None and not self._ending:
            self._listen(self.session, [panel])

    def _listen(self, session: DeviceSession, panels: list[LogPanel] | None = None) -> None:
        for panel in self._log_panels if panels is None else panels:
            panel.attach(session)
        # The session keeps the events too: without FMBX the status comes from them.
        self.run_worker(lambda: self._watch(session), thread=True, group="log-eventi")

    def _log_wanted(self) -> bool:
        return bool(self._log_panels) or self._log_holders > 0

    def hold_log_events(self, session: DeviceSession) -> Callable[[], None]:
        """Keep the session's log events (the device log on) until the returned release.

        For the diagnosis: it shares the session's one ``watch_log`` with the
        log panels, so neither stops the other. Any thread; the release is
        idempotent.
        """
        with self._session_lock:
            self._log_holders += 1
        stop = session.watch_log()
        with self._session_lock:
            if self.session is session:
                if self._log_watch is None:  # watch_log is idempotent: one stop is enough
                    self._log_watch = stop
                stop = None  # the app owns it from here
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            with self._session_lock:
                self._log_holders -= 1
                last = not self._log_wanted()
            if stop is not None:
                stop()  # not the app's session any more
            elif last:
                self._unwatch()

        return release

    def _watch(self, session: DeviceSession) -> None:
        stop = session.watch_log()
        with self._session_lock:
            if self._log_wanted() and self.session is session:
                if self._log_watch is None:  # watch_log is idempotent: one stop is enough
                    self._log_watch = stop
                return
        stop()  # nobody listens any more

    def _unwatch(self) -> None:
        with self._session_lock:
            stop, self._log_watch = self._log_watch, None
        if stop is not None:
            stop()

    def _log_off(self, session: DeviceSession) -> None:
        def log_off() -> None:
            self._unwatch()
            session.log_off()

        self._own_request(session, log_off)

    def unregister_log_panel(self, panel: LogPanel) -> None:
        """The panel is hidden or gone: it stops listening and the device log goes off."""
        panel.detach()
        if panel not in self._log_panels:
            return
        self._log_panels.remove(panel)
        session = self.session
        if session is not None and not self._ending and not self._log_wanted():
            # Nobody listens any more: one request and the router turns the log off.
            self.run_worker(lambda: self._log_off(session), thread=True, group="log-spento")

    # --- device jobs of the screens ---------------------------------------------------------

    BUSY_MESSAGE = "Attendi: sto parlando con il dispositivo."

    @property
    def device_busy(self) -> bool:
        """A screen's job holds the device: no status request, no log or expert screen."""
        return self._device_jobs > 0

    def begin_device_job(self) -> Callable[[], None]:
        """Called on the UI thread when a screen starts a device job; returns the end (idempotent)."""
        with self._jobs_lock:
            self._device_jobs += 1
        ended = False

        def end() -> None:
            nonlocal ended
            if not ended:
                ended = True
                with self._jobs_lock:
                    self._device_jobs -= 1

        return end

    def job_thread(self, delta: int) -> None:
        """A job's thread starts (+1) or ends (-1) using the device. Any thread."""
        with self._jobs_lock:
            self._job_threads += delta

    def wait_status_idle(self, timeout: float = 10.0) -> None:
        """From a job's thread: let a request of the app already on its way finish first."""
        deadline = time.monotonic() + timeout
        while (self._status_running or self._own_requests) and time.monotonic() < deadline:
            time.sleep(0.02)

    def _own_request(self, session: DeviceSession, request: Callable[[], None]) -> None:
        """From a worker thread: ``request`` never between a task's commands.

        It waits for the running task jobs to end; a job that starts meanwhile
        waits for it (``wait_status_idle``).
        """
        while True:
            with self._jobs_lock:
                if self._device_jobs == 0:
                    self._own_requests += 1
                    break
            if self._ending or self.session is not session:
                return  # the session is closing or gone: nothing to turn off
            time.sleep(0.05)
        try:
            request()
        finally:
            with self._jobs_lock:
                self._own_requests -= 1

    # --- actions --------------------------------------------------------------------------

    def action_log(self) -> None:
        if self._active_splash() is not None:
            return
        if self.device_busy:
            # Turning the log on is a request: never between a task's commands.
            self.notify(self.BUSY_MESSAGE, title="Log")
            return
        if self.session is None:
            self.notify("Nessun dispositivo collegato: il log si apre dopo il collegamento.", title="Log")
            return
        self._open("log")

    def action_expert(self) -> None:
        if self.device_busy:
            self.notify(self.BUSY_MESSAGE, title="Modalità esperto")
            return
        if self.session is not None and self._active_splash() is None:
            self._open("esperto")

    def _open(self, name: str) -> None:
        screen = self.get_screen(name)
        if screen in self.screen_stack:
            while self.screen is not screen:
                self.pop_screen()
            return
        self.push_screen(name)

    def action_back(self) -> None:
        if not isinstance(self.screen, (TasksScreen, ConnectScreen)):
            self.pop_screen()

    # --- errors ---------------------------------------------------------------------------

    def _post(self, message: Message) -> bool:
        try:
            return self.post_message(message)
        except RuntimeError:  # the event loop is already closed
            return False

    def _unexpected(self, exc: BaseException) -> None:
        path = record_error(exc)
        where = f" Dettagli in {path}." if path else ""
        self._post(Unexpected(f"Errore interno di tlk ({type(exc).__name__}).{where}"))

    def report_unexpected(self, exc: BaseException) -> None:
        """A bug in a screen's worker: an Italian notice, the details in the error log."""
        self._unexpected(exc)

    def report_lost(self, session: DeviceSession, text: str) -> None:
        """A screen's worker found the cable pulled: back to the connect screen."""
        self._post(Lost(session, text))

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """Every notice of the app and its widgets, never as markup.

        They echo error messages, paths and device text, where a ``[`` (a
        folder "[x]", a log line) would be taken for markup and break or hide
        the text.
        """
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=False)

    def on_unexpected(self, message: Unexpected) -> None:
        self.notify(message.text, title="Errore", severity="error", timeout=10)

    def _handle_exception(self, error: Exception) -> None:
        """A bug in a handler: one Italian line on the terminal, the details in the error log.

        Replaces Textual's own handling (private API, textual pinned to 8.2.x),
        which prints a Rich traceback *with local variables* after the
        terminal is restored: they can hold raw log lines with APN passwords.
        """
        self._return_code = 1
        if self._exception is None:
            # run_test() re-raises it, so a test still fails on a bug.
            self._exception = error
            self._exception_event.set()
        self._ending = True
        path = record_error(error)
        where = f"dettagli in {path}" if path else "non sono riuscito a salvare i dettagli"
        self._exit_renderables.append(Text(f"Errore interno di tlk: {where}", style="bold red"))
        self._close_messages_no_wait()


def _close(session: DeviceSession, *, log_off: bool) -> None:
    """Close a session from a worker or at exit; never raises."""
    try:
        if log_off and session.alive:
            session.log_off()
    except Exception as exc:  # pragma: no cover - log_off already swallows TlkError
        record_error(exc)
    try:
        session.close()
    except Exception as exc:  # pragma: no cover - stop() swallows port errors
        record_error(exc)


def _has_table(info: DeviceInfo) -> bool:
    """Is there a metadata table (parameter descriptions) for this model and cfg version?"""
    try:
        load_table(info.hardware, info.cfg_version)
    except MetadataMissing:
        return False
    return True


def _serial_session(port: str) -> DeviceSession:
    return open_session(SerialTransport(port))


def session_factory(porta: str | None = None, finto: str | None = None) -> SessionFactory:
    """How ``tlk`` opens the device: ``--finto``, ``--porta`` or the only one found."""

    def factory() -> DeviceSession:
        if finto:
            return open_session(fake_device(Path(finto)))
        if porta:
            return _serial_session(porta)
        return _serial_session(single_device(find_devices()).port)

    return factory


def _log_to_file() -> logging.Handler | None:
    """While Textual owns the terminal, tlk's own log goes to a file in the data folder."""
    try:
        folder = private_dir(data_dir() / "log")
        handler = logging.handlers.RotatingFileHandler(
            folder / APP_LOG, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
        )
    except OSError:
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    return handler


def print_exit_notice(app: TlkApp, stream=None) -> None:
    """After the interface closed: the outcome of a write that needs telling, on the terminal."""
    if app.writing:
        # Closed during a write (a crash): the session is closed, so it ends soon.
        app.wait_writes(WRITE_END_WAIT)
    notice = app.exit_notice()
    if notice:
        print(notice, file=stream or sys.stderr, flush=True)


def run(
    porta: str | None = None, finto: str | None = None, esperto: bool = False, animazione: bool = True
) -> int:
    """Start the TUI (``tlk`` without a subcommand). Returns the exit code.

    ``animazione=False`` (``--senza-animazione``), or ``TLK_SENZA_ANIMAZIONE=1``
    in the environment, skips the start-up splash.
    """
    animazione = animazione and os.environ.get("TLK_SENZA_ANIMAZIONE") != "1"
    tlk_logger = logging.getLogger("tlk")
    # Never on stderr while the TUI runs: a file, or nowhere (a NullHandler
    # also keeps logging's last-resort handler from printing).
    handler = _log_to_file() or logging.NullHandler()
    previous = tlk_logger.propagate
    tlk_logger.addHandler(handler)
    tlk_logger.propagate = False
    app = TlkApp(session_factory(porta, finto), start_expert=esperto, animazione=animazione)
    try:
        app.run()
    finally:
        app.close_session()  # backstop: on_unmount has normally done it already
        print_exit_notice(app)
        tlk_logger.propagate = previous
        tlk_logger.removeHandler(handler)
        handler.close()
    return app.return_code or app.write_exit_code()
