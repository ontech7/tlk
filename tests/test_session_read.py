import threading
import time
from pathlib import Path

import pytest

from tlk import commands, router as router_module, session as session_module
from tlk.errors import ConnectionLost, DeviceProtected, ForbiddenCommand, ProtocolError, TlkError
from tlk.fake import FakeDevice
from tlk.router import PortOwner
from tlk.session import GETCFG_END, DeviceInfo, DeviceSession

FIXTURES = Path(__file__).parent / "fixtures"
SILENCE = 0.05  # shorter than the real 200 ms, to keep the tests fast

# Log lines in the format the device prints on the port.
NETWORK = "[2026.12.02 10:18:38]-[NETWORK]\tattempting to create pdp params..."
RECORD = "[2026.12.02 10:18:39]-[REC]\tRecord dump:"
TIMESTAMP = "\tTimestamp: 1796207503000"
IO_LINE = "\tIO ID[240]: 1"
GPS_FIX = "status FIX: 0"
DUMP_START = "DUMP DATA START:"
HEX = "00 00 00 02 "
DUMP_END = "DUMP DATA END"
LEAKED = [NETWORK, RECORD, TIMESTAMP, IO_LINE, DUMP_START, HEX, DUMP_END, GPS_FIX]


class Recorder:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


@pytest.fixture
def make_owner():
    owners: list[PortOwner] = []

    def make(device: FakeDevice, *, start: bool = True) -> PortOwner:
        owner = PortOwner(device, silence=SILENCE)
        owners.append(owner)
        if start:
            owner.start()
        return owner

    yield make
    for owner in owners:
        owner.stop()
        assert not owner.reader_alive


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr(session_module, "GETCFG_RETRY_DELAY", 0)


# --- DeviceSession ------------------------------------------------------------


def test_info_maps_the_fixture(make_owner):
    info = DeviceSession(make_owner(FakeDevice(FIXTURES))).info()
    assert info.hardware == "GH52:1"
    assert info == DeviceInfo(
        firmware="55.02.03",
        cfg_version="7.0.47",
        hardware="GH52:1",
        imei="350000000000001",
        spec_id="1",
        fw_revision="05",
        sim1="WORKING",
        raw=info.raw,
    )
    assert info.raw[14].startswith("GH52_MOD2_")


def test_sec_status(make_owner):
    status = DeviceSession(make_owner(FakeDevice(FIXTURES))).sec_status()
    assert status.ok and not status.protected and status.retries == 5


def test_read_config_reads_6173_params_and_disconnects(make_owner):
    device = FakeDevice(FIXTURES)
    config = DeviceSession(make_owner(device)).read_config()
    assert len(config) == 6173
    assert config[101] == "4"
    sent = device.received
    assert sent.index(commands.SEC_STATUS) < sent.index(commands.CFG_CONNECT)
    assert sent.index(commands.CFG_CONNECT) < sent.index(commands.CFG_GETCFG)
    assert sent[-1] == commands.CFG_DISCONNECT
    assert not device.log_enabled


def test_read_config_with_log_lines_mixed_in_the_replies(make_owner):
    # Review Focus 4: log lines arrive before <CFG_CONNECT> and in the middle
    # of the getcfg reply. The replies still parse, the log lines reach the log.
    device = FakeDevice(FIXTURES, inject_log=LEAKED)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    config = DeviceSession(owner).read_config()
    assert len(config) == 6173
    assert config[101] == "4" and config[7729] == "0"
    # Bracketed and tab-prefixed lines always go to the log, once per reply.
    for line in (NETWORK, RECORD, TIMESTAMP, IO_LINE):
        assert log.lines.count(line) == 2, line
    # Only log text reaches the subscriber, never a reply line.
    assert not any(line.startswith(("<", "cfg_info", "101:")) for line in log.lines)
    # The disconnect goes out with the log still on (no .log:0 wait before it).
    assert device.received[-2:] == [commands.LOG_ON, commands.CFG_DISCONNECT]
    assert device.log_enabled


def test_protected_device_refuses_read_config_without_connecting(make_owner):
    device = FakeDevice(FIXTURES, protected=True)
    with pytest.raises(DeviceProtected) as exc:
        DeviceSession(make_owner(device)).read_config()
    assert exc.value.exit_code == 12
    assert commands.CFG_CONNECT not in device.received
    assert commands.CFG_GETCFG not in device.received


def test_exception_inside_config_mode_still_disconnects(make_owner):
    device = FakeDevice(FIXTURES)
    session = DeviceSession(make_owner(device))
    with pytest.raises(RuntimeError):
        with session.config_mode():
            raise RuntimeError("boom")
    assert device.received[-2:] == [commands.CFG_CONNECT, commands.CFG_DISCONNECT]


def test_exception_inside_config_mode_with_log_subscriber_still_disconnects(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.subscribe_log(Recorder())
    with pytest.raises(KeyboardInterrupt):
        with DeviceSession(owner).config_mode():
            raise KeyboardInterrupt
    assert commands.CFG_DISCONNECT in device.received
    assert device.received.index(commands.CFG_DISCONNECT) > device.received.index(commands.CFG_CONNECT)


def test_connect_timeout_still_sends_disconnect(make_owner, monkeypatch):
    monkeypatch.setattr(session_module, "CONNECT_TIMEOUT", 0.2)
    device = FakeDevice(FIXTURES)
    device._replies[commands.CFG_CONNECT] = b"no tag\r"  # the device never confirms
    with pytest.raises(ProtocolError):
        with DeviceSession(make_owner(device)).config_mode():
            pass
    assert device.received[-1] == commands.CFG_DISCONNECT


class FlakyGetcfg(FakeDevice):
    """The first ``failures`` getcfg replies lose a parameter line."""

    def __init__(self, *args, failures: int, **kwargs):
        super().__init__(*args, **kwargs)
        self.failures = failures

    def _getcfg_reply(self) -> bytes:
        reply = super()._getcfg_reply()
        if self.failures:
            self.failures -= 1
            return reply.replace(b"\r101:4\r", b"\r", 1)
        return reply


def test_read_config_retries_getcfg(make_owner, fast_retry):
    device = FlakyGetcfg(FIXTURES, failures=2)
    assert len(DeviceSession(make_owner(device)).read_config()) == 6173
    assert device.received.count(commands.CFG_GETCFG) == 3
    assert device.received[-1] == commands.CFG_DISCONNECT


def test_read_config_gives_up_after_three_attempts(make_owner, fast_retry):
    device = FlakyGetcfg(FIXTURES, failures=3)
    with pytest.raises(ProtocolError) as exc:
        DeviceSession(make_owner(device)).read_config()
    assert "6173" in exc.value.message
    assert device.received.count(commands.CFG_GETCFG) == 3
    assert device.received[-1] == commands.CFG_DISCONNECT


def test_cable_pulled_during_getcfg_is_a_tlk_error_without_retries(make_owner, fast_retry):
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_getcfg")
    with pytest.raises(ConnectionLost) as exc:
        DeviceSession(make_owner(device)).read_config()
    assert isinstance(exc.value, ProtocolError)
    assert "scollegato" in exc.value.message
    assert device.received.count(commands.CFG_GETCFG) == 1


# --- PortOwner ------------------------------------------------------------------


def test_start_turns_the_log_off_and_keeps_it_off_without_subscribers(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    assert device.received == [commands.LOG_OFF]
    assert not device.log_enabled
    owner.request(commands.CFG_INFO, None, 2)
    assert device.received == [commands.LOG_OFF, commands.CFG_INFO]
    assert not device.log_enabled


def test_with_subscribers_each_request_is_wrapped_in_log_off_and_log_on(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.subscribe_log(Recorder())
    assert wait_until(lambda: device.log_enabled)  # subscribing turns the log on
    reply = owner.request(commands.CFG_INFO, None, 2)
    assert reply.endswith((FIXTURES / "cfg_info.bin").read_bytes())
    assert device.received == [
        commands.LOG_OFF,  # start()
        commands.LOG_ON,  # subscribe_log()
        commands.LOG_OFF,
        commands.CFG_INFO,
        commands.LOG_ON,
    ]
    assert device.log_enabled


def test_idle_log_lines_including_continuations_reach_subscribers(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    assert wait_until(lambda: device.log_enabled)
    device.emit_log([NETWORK, TIMESTAMP, DUMP_START, HEX, DUMP_END, GPS_FIX + "\r\n", "", RECORD])
    assert wait_until(lambda: len(log.lines) >= 7)
    time.sleep(SILENCE)
    # The echo of .log:1 and empty lines are not log text.
    assert log.lines == [NETWORK, TIMESTAMP, DUMP_START, HEX, DUMP_END, GPS_FIX, RECORD]


def test_unsubscribe_stops_delivery_and_the_next_request_leaves_the_log_off(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    log = Recorder()
    unsubscribe = owner.subscribe_log(log)
    assert wait_until(lambda: device.log_enabled)
    unsubscribe()
    unsubscribe()  # harmless twice
    device.emit_log([NETWORK])
    owner.request(commands.CFG_INFO, None, 2)
    assert log.lines == []
    assert device.received[-2:] == [commands.LOG_OFF, commands.CFG_INFO]
    assert not device.log_enabled


def test_a_failing_subscriber_does_not_stop_the_reader(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)

    def broken(line):
        raise ValueError("subscriber bug")

    good = Recorder()
    owner.subscribe_log(broken)
    owner.subscribe_log(good)
    assert wait_until(lambda: device.log_enabled)
    device.emit_log([NETWORK])
    assert wait_until(lambda: good.lines == [NETWORK])
    assert owner.reader_alive
    assert parse_ok(owner.request(commands.CFG_INFO, None, 2))


def parse_ok(reply: bytes) -> bool:
    return b"cfg_info:2:GH52:1\r" in reply


def test_request_with_until_returns_at_the_terminator(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    connect = owner.request(commands.CFG_CONNECT, b"<CFG_CONNECT>\r", 2)
    assert connect.endswith(b"<CFG_CONNECT>\r")
    start = time.monotonic()
    getcfg = owner.request(commands.CFG_GETCFG, GETCFG_END, 5)
    assert getcfg == (FIXTURES / "getcfg.bin").read_bytes()
    # The terminator 17 1C 14 00 0D is binary: it must not be split as text.
    assert time.monotonic() - start < 1


def test_request_timeout_is_a_protocol_error_in_italian(make_owner):
    owner = make_owner(FakeDevice(FIXTURES))
    # Outside config mode the fake does not answer getcfg.
    start = time.monotonic()
    with pytest.raises(ProtocolError) as exc:
        owner.request(commands.CFG_GETCFG, GETCFG_END, 0.2)
    assert time.monotonic() - start < 1
    assert "non ha risposto" in exc.value.message
    assert not isinstance(exc.value, ConnectionLost)


def test_forbidden_command_sends_nothing(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.subscribe_log(Recorder())
    assert wait_until(lambda: device.log_enabled)
    before = list(device.received)
    with pytest.raises(ForbiddenCommand):
        owner.request(b".reset\r", None, 1)
    assert device.received == before


def test_cable_pulled_during_request_is_connection_lost(make_owner):
    device = FakeDevice(FIXTURES, disconnect_after=":cfg_info")
    owner = make_owner(device)
    with pytest.raises(ConnectionLost) as exc:
        owner.request(commands.CFG_INFO, None, 2)
    assert "scollegato" in exc.value.message
    assert wait_until(lambda: not owner.reader_alive)
    with pytest.raises(ConnectionLost):
        owner.request(commands.SEC_STATUS, None, 2)


def test_stop_interrupts_a_pending_request_and_closes(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    errors: list[BaseException] = []

    def pending():
        try:
            owner.request(commands.CFG_GETCFG, GETCFG_END, 30)  # never answered
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)

    worker = threading.Thread(target=pending)
    worker.start()
    assert wait_until(lambda: commands.CFG_GETCFG in device.received)
    start = time.monotonic()
    owner.stop()
    worker.join(2)
    assert not worker.is_alive()
    assert time.monotonic() - start < 2
    assert len(errors) == 1 and isinstance(errors[0], TlkError)
    assert not owner.reader_alive
    assert not device._is_open
    owner.stop()  # idempotent


def test_stop_inside_config_mode_sends_disconnect(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    session = DeviceSession(owner)
    errors: list[BaseException] = []
    entered = threading.Event()
    release = threading.Event()

    def work():
        try:
            with session.config_mode():
                entered.set()
                release.wait(2)
                # Answered, but never with this terminator: stays pending.
                owner.request(commands.CFG_GETCFG, b"<NEVER>\r", 30)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=work)
    worker.start()
    assert entered.wait(2)
    release.set()
    assert wait_until(lambda: commands.CFG_GETCFG in device.received)
    owner.stop()
    worker.join(2)
    assert not worker.is_alive()
    assert device.received[-1] == commands.CFG_DISCONNECT
    assert errors and isinstance(errors[0], TlkError)


def test_request_before_start_or_after_stop_is_a_tlk_error(make_owner):
    owner = make_owner(FakeDevice(FIXTURES), start=False)
    with pytest.raises(ProtocolError):
        owner.request(commands.CFG_INFO, None, 1)
    owner.start()
    owner.stop()
    with pytest.raises(ProtocolError):
        owner.request(commands.CFG_INFO, None, 1)


def test_busy_port_on_start(make_owner):
    owner = make_owner(FakeDevice(FIXTURES, busy=True), start=False)
    with pytest.raises(TlkError) as exc:
        owner.start()
    assert exc.value.exit_code == 11
    assert not owner.reader_alive


@pytest.mark.parametrize("read_size", [1, 7])
def test_small_reads_split_lines_and_terminators(make_owner, monkeypatch, read_size):
    # The real transport returns one byte plus whatever is waiting: line ends,
    # "\r\n" pairs, <CFG_CONNECT>\r and 17 1C 14 00 0D arrive split.
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    device = FakeDevice(FIXTURES, inject_log=[NETWORK + "\r\n", TIMESTAMP, GPS_FIX])
    owner = make_owner(device)
    log = Recorder()
    owner.subscribe_log(log)
    session = DeviceSession(owner)
    assert session.info().hardware == "GH52:1"
    if read_size == 7:
        assert len(session.read_config()) == 6173
        assert log.lines.count(NETWORK) == 2 and log.lines.count(TIMESTAMP) == 2
    else:
        with session.config_mode():
            pass
        assert log.lines.count(NETWORK) == 1 and log.lines.count(TIMESTAMP) == 1
    assert "" not in log.lines
    device.emit_log([RECORD + "\r\n", IO_LINE])
    assert wait_until(lambda: log.lines[-2:] == [RECORD, IO_LINE])


def test_request_from_a_log_callback_is_refused(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    errors: list[BaseException] = []

    def callback(line):
        try:
            owner.request(commands.CFG_INFO, None, 1)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    owner.subscribe_log(callback)
    assert wait_until(lambda: device.log_enabled)
    device.emit_log([NETWORK])
    assert wait_until(lambda: errors)
    assert isinstance(errors[0], ProtocolError)
    assert commands.CFG_INFO not in device.received


class InterruptOnce(FakeDevice):
    """Ctrl+C the first time ``interrupt`` is written in config mode (not recorded)."""

    def __init__(self, *args, interrupt: bytes, **kwargs):
        super().__init__(*args, **kwargs)
        self.interrupt = interrupt
        self.armed = True

    def write(self, data: bytes) -> None:
        if self.armed and self.config_mode and data == self.interrupt:
            self.armed = False
            raise KeyboardInterrupt
        super().write(data)


def test_disconnect_with_subscriber_is_not_behind_the_log_off_wait(make_owner):
    # A Ctrl+C during the .log:0 that used to precede the disconnect skipped it.
    device = InterruptOnce(FIXTURES, interrupt=commands.LOG_OFF)
    owner = make_owner(device)
    owner.subscribe_log(Recorder())
    assert wait_until(lambda: device.log_enabled)
    with DeviceSession(owner).config_mode():
        pass
    assert device.armed  # no .log:0 was sent in config mode
    assert device.received[-2:] == [commands.LOG_ON, commands.CFG_DISCONNECT]
    assert not device.config_mode


def test_ctrl_c_in_config_mode_with_subscriber_after_a_request_still_disconnects(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.subscribe_log(Recorder())
    with pytest.raises(KeyboardInterrupt):
        with DeviceSession(owner).config_mode():
            owner.request(commands.CFG_GETCFG, GETCFG_END, 5)
            raise KeyboardInterrupt
    assert commands.CFG_DISCONNECT in device.received
    assert not device.config_mode


def test_interrupted_disconnect_is_sent_by_the_owner_on_exit():
    device = InterruptOnce(FIXTURES, interrupt=commands.CFG_DISCONNECT)
    with pytest.raises(KeyboardInterrupt):
        with PortOwner(device, silence=SILENCE) as owner:
            owner.subscribe_log(Recorder())
            with DeviceSession(owner).config_mode():
                pass
    assert not device.armed
    assert device.received[-1] == commands.CFG_DISCONNECT
    assert not device.config_mode
    assert not owner.reader_alive
    assert not device._is_open


def test_config_mode_on_a_protected_device_never_connects(make_owner):
    device = FakeDevice(FIXTURES, protected=True)
    session = DeviceSession(make_owner(device))
    with pytest.raises(DeviceProtected):
        with session.config_mode():
            pytest.fail("config mode entered on a protected device")
    assert commands.CFG_CONNECT not in device.received
    assert commands.CFG_DISCONNECT not in device.received


def test_read_config_asks_sec_status_once(make_owner):
    device = FakeDevice(FIXTURES)
    DeviceSession(make_owner(device)).read_config()
    assert device.received.count(commands.SEC_STATUS) == 1


def test_disconnect_without_silence_afterwards_is_not_an_error(make_owner, monkeypatch):
    # With the log on the port may never go quiet after :cfg_disconnect.
    monkeypatch.setattr(session_module, "DISCONNECT_TIMEOUT", SILENCE / 5)
    device = FakeDevice(FIXTURES)
    with DeviceSession(make_owner(device)).config_mode():
        pass
    assert device.received[-1] == commands.CFG_DISCONNECT


class CrLfAfterTag(FakeDevice):
    def _reply(self, data: bytes) -> bytes:
        reply = super()._reply(data)
        if data == commands.CFG_CONNECT:
            return reply.replace(b"<CFG_CONNECT>\r", b"<CFG_CONNECT>\r\n")
        return reply


@pytest.mark.parametrize("read_size", [1, 4096])
def test_until_matches_when_crlf_follows_the_terminator(make_owner, monkeypatch, read_size):
    monkeypatch.setattr(router_module, "READ_SIZE", read_size)
    owner = make_owner(CrLfAfterTag(FIXTURES))
    start = time.monotonic()
    reply = owner.request(commands.CFG_CONNECT, b"<CFG_CONNECT>\r", 2)
    assert time.monotonic() - start < 1
    assert reply.endswith(b"<CFG_CONNECT>\r")


def test_stop_after_a_reader_bug_in_config_mode_still_disconnects(make_owner, caplog):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.request(commands.CFG_CONNECT, b"<CFG_CONNECT>\r", 5)
    assert device.config_mode

    def broken_read(n, timeout):
        raise ValueError("a bug in the reader, not the port")

    device.read = broken_read
    assert wait_until(lambda: not owner.reader_alive)
    owner.stop()
    assert device.received[-1] == commands.CFG_DISCONNECT
    assert not device.config_mode


def test_stop_after_the_port_failed_sends_nothing(make_owner):
    device = FakeDevice(FIXTURES)
    owner = make_owner(device)
    owner.request(commands.CFG_CONNECT, b"<CFG_CONNECT>\r", 5)

    def pulled(n, timeout):
        raise OSError(5, "Input/output error")

    device.read = pulled
    assert wait_until(lambda: not owner.reader_alive)
    sent = len(device.received)
    owner.stop()
    assert len(device.received) == sent
