"""Device jobs and the guided write, shared by the screens that talk to the device.

``DeviceJobs`` is mixed into a ``Screen`` (the tasks and the expert screen).
Serial I/O runs only in thread workers started by ``run_job``: one at a time
in the whole app (a job of another screen holds the device too), with the
app's own status requests paused meanwhile. Every write goes through
``confirm_write``: a confirmation with the list of changes, then
``write_config`` (backup, write, readback), then the screen's outcome.

A screen provides ``show_busy``, ``drop_stale``, ``show_outcome`` and ``say``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.worker import Worker, WorkerState

from tlk.errors import ConnectionLost, ReadbackMismatch, TlkError, WriteFailed
from tlk.guided import specs_for, validated
from tlk.metadata.params import ParamSpec, same_value
from tlk.session import DeviceInfo, DeviceSession, WriteReport
from tlk.tui.bars import ACCENT, ERR
from tlk.tui.writeflow import ConfirmScreen, Row, change_line

BUSY_MESSAGE = "Attendi: sto parlando con il dispositivo."
NO_DEVICE = "Nessun dispositivo collegato."
WRITE_LABEL = "Scrivo: backup, scrittura, rilettura…"
BACKUP_NOTES = (
    "Prima di scrivere salvo un backup completo della configurazione.",
    "Dopo la scrittura rileggo i valori e ti dico se coincidono.",
)


def plural(n: int) -> str:
    return f"{n} parametro" if n == 1 else f"{n} parametri"


def write_label(n: int) -> str:
    return f"Scrivi {plural(n)}"


async def call(function: Callable[..., Any], *args: Any) -> Any:
    """Call a sync or async callback."""
    result = function(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


@dataclass
class _Job:
    session: DeviceSession
    done: Callable[[Any], Any]
    failed: Callable[[BaseException, DeviceSession], Any] | None
    keep: bool  # deliver the result even if the session changed (a write's outcome)
    end: Callable[[], None]  # the app may send its own requests again


class DeviceJobs:
    """Mixin for a ``Screen``: device jobs in thread workers and the guided write."""

    JOBS_TITLE = "Compiti"  # title of the notices about jobs

    busy: str | None
    _jobs: dict[Worker, _Job]
    _confirming: bool

    def init_jobs(self) -> None:
        self.busy = None  # what the running device job is doing
        self._jobs = {}
        self._confirming = False  # a confirmation is open: a second «Scrivi» opens nothing

    # --- what the screen provides ---

    def show_busy(self, label: str | None) -> None:
        """Disable or enable what starts a job; say what is going on."""

    async def drop_stale(self) -> None:
        """The device went (or changed): drop what is shown about it (an outcome stays)."""

    async def show_outcome(
        self, report: WriteReport | None, error: TlkError | None, labels: dict[int, str], typed: set[int]
    ) -> None:
        raise NotImplementedError

    def say(self, text: str, style: str = ERR) -> None:
        if text:
            self.notify(text, severity="error" if style == ERR else "information")  # type: ignore[attr-defined]

    @property
    def device_info(self) -> DeviceInfo | None:
        state = getattr(self.app, "bar_state", None)  # type: ignore[attr-defined]
        return state.info if state is not None else None

    # --- jobs ---

    @property
    def device_held(self) -> bool:
        """A job of this screen or of another one holds the device."""
        return bool(self.busy) or bool(getattr(self.app, "device_busy", False))  # type: ignore[attr-defined]

    def run_job(
        self,
        label: str,
        work: Callable[[DeviceSession], Any],
        done: Callable[[Any], Any],
        *,
        failed: Callable[[BaseException, DeviceSession], Any] | None = None,
        keep: bool = False,
    ) -> bool:
        """Run ``work(session)`` in a thread; ``done(result)`` back on the UI thread.

        One job at a time in the app. ``failed(exc, session)`` may handle an
        error (return True); otherwise it is explained with ``say``. A result
        for a session that is no longer the app's is dropped, unless ``keep``.
        """
        app = self.app  # type: ignore[attr-defined]
        session = app.session
        if session is None:
            self.notify(NO_DEVICE, title=self.JOBS_TITLE)  # type: ignore[attr-defined]
            return False
        if self.device_held:
            self.notify(BUSY_MESSAGE, title=self.JOBS_TITLE)  # type: ignore[attr-defined]
            return False
        self._set_busy(label)
        end = app.begin_device_job()

        def run() -> Any:
            app.job_thread(+1)  # counted until the thread lets go of the device
            try:
                app.wait_status_idle()  # a status request on its way
                return work(session)
            finally:
                app.job_thread(-1)

        worker = self.run_worker(  # type: ignore[attr-defined]
            run, thread=True, exit_on_error=False, group="dispositivo", name=label
        )
        self._jobs[worker] = _Job(session, done, failed, keep, end)
        return True

    def _set_busy(self, label: str | None) -> None:
        self.busy = label
        self.show_busy(label)

    async def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        job = self._jobs.get(event.worker)
        if job is None or event.state not in (
            WorkerState.SUCCESS,
            WorkerState.ERROR,
            WorkerState.CANCELLED,
        ):
            return
        del self._jobs[event.worker]
        job.end()
        try:
            # Still busy while the result is shown: the screen may be mounting widgets.
            await self._deliver(job, event.worker, event.state)
        finally:
            self._set_busy(None)

    async def _deliver(self, job: _Job, worker: Worker, state: WorkerState) -> None:
        if state == WorkerState.CANCELLED:
            return
        app = self.app  # type: ignore[attr-defined]
        if job.session is not app.session and not job.keep:
            await self.drop_stale()
            return
        if state == WorkerState.SUCCESS:
            await call(job.done, worker.result)
            return
        error = worker.error
        assert error is not None
        handled = job.failed is not None and await call(job.failed, error, job.session)
        if not job.session.alive:
            # The cable went: the connect screen explains it.
            await self.drop_stale()
            if job.session is app.session:
                app.report_lost(job.session, ConnectionLost().message)
        elif not handled:
            self._explain(error)

    def _explain(self, error: BaseException) -> None:
        if isinstance(error, TlkError):
            text = error.message
        elif isinstance(error, OSError):
            text = f"Errore del sistema: {error.strerror or error}"
        else:
            self.app.report_unexpected(error)  # type: ignore[attr-defined]
            text = "Errore interno di tlk: i dettagli sono nel file degli errori."
        self.say(text)

    # --- writes ---

    def confirm_write(
        self, rows: list[Row], *, title: str, typed: set[int], imei_warning: str | None = None
    ) -> None:
        """Confirmation with the changes (and the IMEI one), then the write."""
        info = self.device_info
        if info is None or self.device_held or self._confirming:
            return
        specs = specs_for(info)
        try:
            normalized = validated({row.id: row.value for row in rows}, specs)
        except TlkError as exc:
            self.say(exc.message)
            return
        # What is shown is what will be written (e.g. " 5027" → "5027"); a value
        # equal to the device's once normalized is not a change.
        rows = [
            Row.make(row.id, row.label, row.device, normalized[row.id], typed)
            for row in rows
            if not same_value(specs.get(row.id) if specs else None, row.device, normalized[row.id])
        ]
        if not rows:
            self.say("Nessuna modifica: i valori sono già quelli del dispositivo.", style=ACCENT)
            return
        targets = {row.id: row.value for row in rows}
        labels = {row.id: row.label for row in rows}
        self._confirming = True

        def write() -> None:
            self._confirming = False
            self._write(targets, specs, labels, typed)

        def after_imei(ok: bool | None) -> None:
            if ok:
                write()
            else:
                self._confirming = False

        def after_changes(ok: bool | None) -> None:
            if not ok:
                self._confirming = False
                return
            if imei_warning:
                self.app.push_screen(  # type: ignore[attr-defined]
                    ConfirmScreen(
                        "Il file viene da un altro dispositivo?",
                        [],
                        "Sì, ripristina lo stesso",
                        warning=imei_warning,
                        kind="imei",
                    ),
                    after_imei,
                )
            else:
                write()

        self.app.push_screen(  # type: ignore[attr-defined]
            ConfirmScreen(
                title, [change_line(row) for row in rows], write_label(len(rows)), notes=BACKUP_NOTES
            ),
            after_changes,
        )

    def _write(
        self,
        targets: dict[int, str],
        specs: dict[int, ParamSpec] | None,
        labels: dict[int, str],
        typed: set[int],
    ) -> None:
        def count_write() -> None:
            app = self.app  # type: ignore[attr-defined]
            app.config_writes = getattr(app, "config_writes", 0) + 1

        async def done(report: WriteReport) -> None:
            count_write()
            await self.show_outcome(report, None, labels, typed)

        async def failed(exc: BaseException, session: DeviceSession) -> bool:
            count_write()  # whatever happened, the configuration may have changed
            if not isinstance(exc, (WriteFailed, ReadbackMismatch)):
                return False
            await self.show_outcome(getattr(exc, "report", None), exc, labels, typed)
            if not session.alive:
                # The connect screen is coming: the outcome must not get lost.
                self.app.notify(  # type: ignore[attr-defined]
                    exc.message, title="Scrittura interrotta", severity="error", timeout=120
                )
            return True

        app = self.app  # type: ignore[attr-defined]

        def work(session: DeviceSession) -> WriteReport:
            # The outcome is noted from this thread: if the app is closing, the
            # result never reaches the screen, and run() prints it instead.
            try:
                report = session.write_config(targets, specs)
            except BaseException as exc:
                app.end_write(getattr(exc, "report", None), exc)
                raise
            app.end_write(report, None)
            return report

        app.begin_write()
        if not self.run_job(WRITE_LABEL, work, done, failed=failed, keep=True):
            app.abandon_write()


def busy_text(label: str | None) -> Text | str:
    return Text(f"Attendi: {label}") if label else ""
