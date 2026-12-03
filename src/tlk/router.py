"""PortOwner: the single owner of the serial port.

The device writes replies and its debug log on the same port. A reader
thread reads continuously and splits the bytes into lines:

- a line starting with ``[YYYY.MM.DD`` (a log line) or with a tab (the
  continuation of a multi-line log record) goes to the log subscribers;
- any other line goes to the request in progress, or to the subscribers when
  no request is pending (other continuation lines: GPS block, hex dumps).

Requests run on the caller's thread, one at a time (a lock), and end when the
reply ends with ``until`` (a ``\n`` right after it is dropped) or, without
``until``, after ``silence`` seconds with no bytes. While a request runs the
device log is off: ``.log:0`` before the command and, if someone is
subscribed, ``.log:1`` after it. Without subscribers the log stays off. The
parsers skip the few log lines that can still slip into a reply.

FMBX requests (``request_frames``) are binary. From the first one on, an
``FMBX`` in the stream whose RequestId is one already sent starts a frame: it
is cut by its PayloadLength and decoded by a ``FrameReader``, never split into
lines, even while a text request runs or nothing is pending. Bytes before it
still go through the line router (an unterminated piece right before the frame
counts as a line, so a text reply keeps its bytes). A frame goes to the
pending FMBX request with the same RequestId; any other frame (late, stale) is
dropped. An Ack (0x0001) announces how many frames follow; the request ends
when all have arrived, or with the first frame when it is not an Ack.

Bytes still buffered when a command is written cannot belong to its reply:
with the log off, each exchange first routes them as a line (to the log), or
drops them if they are a partial frame that stopped arriving.
"""

import logging
import re
import threading
import time
from collections.abc import Callable

import serial

from tlk import commands, fmbx
from tlk.errors import ConnectionLost, ProtocolError, ResponseTimeout, TlkError
from tlk.transport import Transport

_logger = logging.getLogger(__name__)

SILENCE = 0.2  # seconds: without `until` a reply ends after this much silence
LOG_OFF_TIMEOUT = 5.0  # seconds to wait for silence after .log:0
READ_SIZE = 4096
READ_POLL = 0.05  # seconds: how often the reader notices stop()
STOP_GRACE = 2.0  # seconds stop() waits for the request in progress and the reader

_EOL = re.compile(rb"[\r\n]")
_LOG_LINE = re.compile(rb"\[\d{4}\.\d{2}\.\d{2}")
# Reply to .log:0 / .log:1 arriving with no request pending: not log text.
_LOG_ECHO = re.compile(rb"Log (?:Enabled|Disabled) for UART\[\d+\]")

LogCallback = Callable[[str], None]

# What the bytes at an "FMBX" in the stream are.
_WAIT = object()  # header not complete yet
_FRAME = object()
_TEXT = object()


def _is_log_line(text: bytes) -> bool:
    return text.startswith(b"\t") or _LOG_LINE.match(text) is not None


class PortOwner:
    """Owns a Transport: reader thread, log routing, serialized requests.

    Single use: ``start()`` once, ``stop()`` once (extra calls are harmless).
    Use it as a context manager so ``stop()`` always runs: it also sends
    ``:cfg_disconnect`` if config mode was left open.
    Log callbacks run on the reader thread: keep them short and never call
    ``request()`` from them.
    """

    def __init__(self, transport: Transport, *, silence: float = SILENCE):
        self._transport = transport
        self._silence = silence
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        # Serializes requests and every write to the port.
        self._request_lock = threading.Lock()
        # Guarded by _request_lock.
        self._log_on = True  # a plugged-in device may already be sending its log
        self._config_mode = False
        self._next_request_id = 1  # FMBX RequestId: starts at 1, one more per request

        # Shared with the reader thread, guarded by _cond.
        self._cond = threading.Condition()
        self._running = False
        self._stopped = False
        self._error: Exception | None = None
        self._fragment = bytearray()  # bytes after the last line end
        self._response: bytearray | None = None  # None: no text request pending
        self._until: bytes | None = None
        self._matched = False  # the reader saw the end of the reply (stops filling)
        self._complete = False  # ... and delivered that chunk's log lines
        self._last_rx = 0.0
        self._frame_reader = fmbx.FrameReader()  # fed whole frames only
        self._last_sent_request_id = 0  # 0: no FMBX sent, frames not recognized
        # FMBX request pending: _frames is not None.
        self._frames: list[fmbx.Frame] | None = None
        self._frame_request_id = 0
        self._frames_expected: int | None = None  # None until the first frame
        self._frame_error: ProtocolError | None = None
        self._last_frame_rx = 0.0

        # Log lines flushed by a request, emitted by the reader (guarded by _cond).
        self._deferred_log: list[str] = []

        # Copy-on-write, so the reader iterates without a lock.
        self._subscribers: tuple[LogCallback, ...] = ()
        self._subscribers_lock = threading.Lock()
        self._log_sync_wanted = False

    # --- lifecycle --------------------------------------------------------------

    @property
    def port(self) -> str:
        """Name of the port (``""`` when the transport has none)."""
        return str(getattr(self._transport, "port", "") or "")

    @property
    def reader_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Open the port, start the reader and turn the device log off."""
        with self._cond:
            if self._running or self._stopped:
                raise ProtocolError("Il collegamento con il dispositivo è già stato avviato")
        self._transport.open()
        self._thread = threading.Thread(target=self._read_loop, name="tlk-port-reader", daemon=True)
        with self._cond:
            self._running = True
        self._thread.start()
        try:
            with self._request_lock:
                self._log_off_locked()
                self._sync_log_locked()
            self._after_request()
        except BaseException:
            self.stop()
            raise

    def __enter__(self) -> "PortOwner":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def stop(self) -> None:
        """Interrupt the pending request, leave config mode, close the port."""
        with self._cond:
            if self._stopped:
                return
            self._stopped = True
            was_running, self._running = self._running, False
            self._cond.notify_all()
        if not was_running:
            return
        # The pending request fails at once; wait for its caller to let go.
        got_lock = self._request_lock.acquire(timeout=STOP_GRACE)
        try:
            # A reader that failed on the port itself (cable pulled) cannot write
            # either; after any other failure (a bug, odd bytes) the port works.
            if got_lock and self._config_mode and not isinstance(self._error, OSError):
                # The device must never be left in config mode.
                try:
                    self._transport.write(commands.CFG_DISCONNECT)
                except (OSError, TlkError):
                    pass
                self._config_mode = False
        finally:
            self._stop_event.set()
            if self._thread is not threading.current_thread():
                self._thread.join(STOP_GRACE)
            try:
                self._transport.close()
            except OSError:
                pass
            if got_lock:
                self._request_lock.release()

    # --- log subscribers --------------------------------------------------------

    def subscribe_log(self, callback: LogCallback) -> Callable[[], None]:
        """Receive each log line (str, without line end). Returns the unsubscribe."""
        with self._subscribers_lock:
            self._subscribers = (*self._subscribers, callback)
        self._sync_log_soon()

        def unsubscribe() -> None:
            with self._subscribers_lock:
                subscribers = list(self._subscribers)
                for i, cb in enumerate(subscribers):
                    if cb is callback:
                        del subscribers[i]
                        break
                self._subscribers = tuple(subscribers)

        return unsubscribe

    # --- requests -----------------------------------------------------------------

    def request(self, cmd: bytes, until: bytes | None, timeout: float) -> bytes:
        """Send ``cmd`` and return the reply bytes (log lines removed).

        Raises ``ProtocolError`` on timeout and ``ConnectionLost`` when the
        port stops working or the owner is stopped.
        """
        # Checked before .log:0: a forbidden command causes no traffic at all.
        commands.assert_allowed(cmd)
        if threading.current_thread() is self._thread:
            raise ProtocolError("Una richiesta non può partire da un sottoscrittore del log")
        with self._request_lock:
            try:
                # :cfg_disconnect goes out first, never behind the .log:0 wait:
                # a Ctrl+C during that wait must not leave the device in config
                # mode. It has no reply, so log lines cannot spoil one.
                if self._log_on and cmd != commands.CFG_DISCONNECT:
                    self._log_off_locked()
                reply = self._exchange(cmd, until, timeout)
            finally:
                self._sync_log_locked()
        self._after_request()
        return reply

    def request_frames(self, command_id: int, payload: bytes, timeout: float) -> list[fmbx.Frame]:
        """Send an FMBX command and return its reply frames.

        After an Ack the frames it announced are returned (the Ack itself is
        not); otherwise the single reply frame (it may be an error response).
        ``timeout`` restarts at each frame of the reply. Raises
        ``ProtocolError`` on timeout or on a bad frame and ``ConnectionLost``
        when the port stops working.
        """
        if threading.current_thread() is self._thread:
            raise ProtocolError("Una richiesta non può partire da un sottoscrittore del log")
        with self._request_lock:
            request_id = self._next_request_id
            frame = fmbx.build_frame(request_id, command_id, payload)
            # Checked before .log:0: a forbidden command causes no traffic at all.
            commands.assert_allowed(frame)
            self._next_request_id += 1
            try:
                if self._log_on:
                    self._log_off_locked()
                frames = self._exchange_frames(frame, request_id, timeout)
            finally:
                self._sync_log_locked()
        self._after_request()
        return frames

    # --- internals: requests (caller's thread, _request_lock held) ----------------

    def _log_off_locked(self) -> None:
        try:
            self._exchange(commands.LOG_OFF, None, LOG_OFF_TIMEOUT)
        except ConnectionLost:
            raise
        except ProtocolError:
            # The port never went quiet: go on, log lines are routed anyway.
            return
        self._log_on = False

    def _sync_log_locked(self) -> None:
        """Turn the log on if someone listens. Best effort, never raises."""
        self._log_sync_wanted = False
        if not self._subscribers or self._log_on or not self._usable():
            return
        try:
            # Write only: once on, the log flows and silence never comes.
            self._write(commands.LOG_ON)
        except TlkError:
            return
        self._log_on = True

    def _sync_log_soon(self) -> None:
        # The flag is set before trying the lock: if a request holds it, the
        # request sees the flag right after releasing (see _after_request).
        self._log_sync_wanted = True
        if self._request_lock.acquire(blocking=False):
            try:
                self._sync_log_locked()
            finally:
                self._request_lock.release()

    def _after_request(self) -> None:
        if self._log_sync_wanted:
            self._sync_log_soon()

    def _exchange(self, cmd: bytes, until: bytes | None, timeout: float) -> bytes:
        with self._cond:
            self._raise_if_unusable()
            self._flush_stale_locked()
            self._response = bytearray()
            self._until = until
            self._matched = False
            self._complete = False
        try:
            if cmd == commands.CFG_CONNECT:
                self._config_mode = True  # even if the write fails half way
            self._write(cmd)
            if cmd == commands.CFG_DISCONNECT:
                self._config_mode = False
            with self._cond:
                self._last_rx = start = time.monotonic()
                deadline = start + timeout
                while not self._complete:
                    self._raise_if_unusable()
                    now = time.monotonic()
                    if until is None and now - self._last_rx >= self._silence:
                        break
                    if now >= deadline:
                        raise ResponseTimeout(f"Il dispositivo non ha risposto entro {timeout:g} s")
                    wake = deadline
                    if until is None:
                        wake = min(wake, self._last_rx + self._silence)
                    self._cond.wait(wake - now)
                return bytes(self._response)
        finally:
            with self._cond:
                self._response = None
                self._until = None

    def _exchange_frames(self, frame: bytes, request_id: int, timeout: float) -> list[fmbx.Frame]:
        with self._cond:
            self._raise_if_unusable()
            self._flush_stale_locked()
            self._frames = []
            self._frame_request_id = request_id
            self._last_sent_request_id = request_id
            self._frames_expected = None
            self._frame_error = None
            self._matched = False
            self._complete = False
        try:
            self._write(frame)
            with self._cond:
                self._last_frame_rx = time.monotonic()
                while not self._complete:
                    self._raise_if_unusable()
                    now = time.monotonic()
                    deadline = self._last_frame_rx + timeout
                    if now >= deadline:
                        raise ResponseTimeout(f"Il dispositivo non ha risposto entro {timeout:g} s")
                    self._cond.wait(deadline - now)
                if self._frame_error is not None:
                    raise self._frame_error
                return list(self._frames)
        finally:
            with self._cond:
                self._frames = None
                self._frame_error = None

    def _flush_stale_locked(self) -> None:
        """Clear bytes buffered before a command is written (log off only).

        With the log on, the buffer may hold a log line still arriving.
        A partial frame still arriving is kept (it completes and is dropped);
        one that stopped arriving is dropped. Other bytes are routed as a line:
        the reader emits them, since callbacks never run on a requesting thread.
        """
        if self._log_on or not self._fragment:
            return
        if self._fragment.startswith(fmbx.MAGIC) and self._frame_head_locked(0) is not _TEXT:
            if time.monotonic() - self._last_rx < self._silence:
                return
            _logger.debug("Dropped a partial FMBX frame of %d bytes", len(self._fragment))
        else:
            self._route_line_locked(bytes(self._fragment), self._deferred_log)
        self._fragment.clear()

    def _write(self, data: bytes) -> None:
        try:
            self._transport.write(data)
        except serial.SerialTimeoutException as exc:
            raise ProtocolError("Il dispositivo non accetta dati: scrittura scaduta") from exc
        except OSError as exc:  # SerialException is an OSError
            raise ConnectionLost() from exc

    def _usable(self) -> bool:
        return self._running and self._error is None

    def _raise_if_unusable(self) -> None:
        # Called with _cond held.
        if self._error is not None:
            if isinstance(self._error, OSError):
                raise ConnectionLost() from self._error
            raise ProtocolError(f"Errore nella lettura dalla porta: {self._error}") from self._error
        if self._stopped:
            raise ConnectionLost("Il collegamento con il dispositivo è stato chiuso")
        if not self._running:
            raise ProtocolError("Il collegamento con il dispositivo non è stato avviato")

    # --- internals: reader thread -------------------------------------------------

    def _read_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                data = self._transport.read(READ_SIZE, READ_POLL)
                if self._deferred_log:
                    self._emit_deferred()
                if data:
                    self._on_data(data)
        except Exception as exc:
            if not isinstance(exc, OSError):
                _logger.exception("Port reader failed")
            with self._cond:
                self._error = exc
                self._cond.notify_all()

    def _emit_deferred(self) -> None:
        with self._cond:
            lines, self._deferred_log = self._deferred_log, []
        for line in lines:
            self._emit(line)

    def _on_data(self, data: bytes) -> None:
        with self._cond:
            self._last_rx = time.monotonic()
            self._fragment += data
            log_lines, matched = self._route_locked()
            self._cond.notify_all()
        # Callbacks run without our lock; a completed reply is released only
        # after its log lines are delivered.
        for line in log_lines:
            self._emit(line)
        if matched is not None:
            with self._cond:
                if matched is self._response or matched is self._frames:
                    self._complete = True
                    self._cond.notify_all()

    def _route_locked(self) -> tuple[list[str], object | None]:
        """Take the complete lines and frames out of the fragment and route them.

        Returns the log lines and, when the pending reply just ended, its
        buffer (``_response`` or ``_frames``).
        """
        log_lines: list[str] = []
        matched = None
        while True:
            start = self._fragment.find(fmbx.MAGIC) if self._last_sent_request_id else -1
            head = _TEXT if start == -1 else self._frame_head_locked(start)
            if head is not _TEXT:
                if start > 0 and _EOL.search(self._fragment, 0, start) is None:
                    if head is _WAIT:
                        break  # frame or text: the next bytes tell
                    # Unterminated text right before a frame: a line of its own.
                    line = bytes(self._fragment[:start])
                    del self._fragment[:start]
                    if self._route_line_locked(line, log_lines):
                        matched = self._response
                    continue
                if start == 0:
                    size = fmbx.frame_length(self._fragment)
                    if head is _WAIT or len(self._fragment) < size:
                        break  # wait for the rest of the frame
                    raw = bytes(self._fragment[:size])
                    del self._fragment[:size]
                    if self._take_frame_locked(raw):
                        matched = self._frames
                    continue
            m = _EOL.search(self._fragment)
            if m is None:
                break
            end = m.end()
            # "\r\n" is one line end (a lone "\n" split off later is an empty line).
            if self._fragment[m.start()] == 0x0D and self._fragment[end : end + 1] == b"\n":
                end += 1
            line = bytes(self._fragment[:end])
            del self._fragment[:end]
            if self._route_line_locked(line, log_lines):
                matched = self._response
        return log_lines, matched

    def _route_line_locked(self, line: bytes, log_lines: list[str]) -> bool:
        """Route one line; True when it ends the pending text reply."""
        text = line.rstrip(b"\r\n")
        if _is_log_line(text):
            log_lines.append(text.decode("latin-1"))
        elif self._response is not None and not self._matched:
            self._response += line  # verbatim, line end included
            until = self._until
            if until is None:
                return False
            if (
                not self._response.endswith(until)
                and self._response.endswith(b"\n")
                and self._response[:-1].endswith(until)
            ):
                # "\r\n" after a terminator ending in "\r": the "\n" is not part of it.
                del self._response[-1:]
            if self._response.endswith(until):
                self._matched = True
                return True
        elif text and not _LOG_ECHO.fullmatch(text):
            log_lines.append(text.decode("latin-1"))
        return False

    def _frame_head_locked(self, start: int) -> object:
        """_WAIT, _FRAME or _TEXT for the ``FMBX`` at ``_fragment[start]``."""
        # Only RequestIds already sent: text after "FMBX" never starts with 00 00 00.
        # Decided as soon as the RequestId bytes rule it out, so a line ending
        # in "FMBX" is not held back waiting for a header.
        id_start = start + len(fmbx.MAGIC)
        id_bytes = bytes(self._fragment[id_start : id_start + 4])
        lowest = int.from_bytes(id_bytes.ljust(4, b"\x00"), "big")
        highest = int.from_bytes(id_bytes.ljust(4, b"\xff"), "big")
        if highest < 1 or lowest > self._last_sent_request_id:
            return _TEXT
        if len(self._fragment) - start < fmbx.HEADER_SIZE:
            return _WAIT
        return _FRAME

    def _take_frame_locked(self, raw: bytes) -> bool:
        """Route one whole frame; True when it ends the pending FMBX request."""
        request_id = fmbx.parse_header(raw)[0]
        waiting = self._frames is not None and not self._matched
        if not waiting or request_id != self._frame_request_id:
            _logger.debug("Dropped FMBX frame of request %d", request_id)
            try:
                self._frame_reader.feed(raw)  # keep the reader's buffer empty
            except ProtocolError:
                pass
            return False
        try:
            frames = self._frame_reader.feed(raw)
        except ProtocolError as exc:
            # Fail the request, keep the reader alive.
            self._frame_error = exc
            self._matched = True
            return True
        for frame in frames:
            self._last_frame_rx = time.monotonic()
            if self._frames_expected is None and frame.response_id == fmbx.ACK:
                try:
                    self._frames_expected = fmbx.ack_count(frame)
                except ProtocolError as exc:
                    self._frame_error = exc
                    self._matched = True
                    return True
            elif self._frames_expected is None:
                self._frames.append(frame)  # a single-frame reply
                self._frames_expected = 1
            else:
                self._frames.append(frame)
            if len(self._frames) >= self._frames_expected:
                self._matched = True
                return True
        return False

    def _emit(self, line: str) -> None:
        for callback in self._subscribers:
            try:
                callback(line)
            except Exception:
                _logger.exception("Log subscriber failed")
