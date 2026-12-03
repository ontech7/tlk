import errno
import time
from pathlib import Path

import pytest
import serial
from serial.tools.list_ports_common import ListPortInfo

from tlk import commands, transport
from tlk.errors import ForbiddenCommand, NoDevice, PortBusy, PortPermission, TlkError
from tlk.fake import FakeDevice
from tlk.textproto import parse_getcfg, parse_info, parse_secstatus
from tlk.transport import DeviceCandidate, SerialTransport, find_devices

FIXTURES = Path(__file__).parent / "fixtures"


# --- find_devices -----------------------------------------------------------


def port_info(device, description="n/a", vid=None, pid=None, location=None, hwid="n/a"):
    info = ListPortInfo(device)
    info.description = description
    info.vid = vid
    info.pid = pid
    info.location = location
    info.hwid = hwid
    return info


def patch_ports(monkeypatch, infos):
    monkeypatch.setattr(transport.list_ports, "comports", lambda *a, **k: list(infos))


def test_find_devices_macos_picks_only_interface_0(monkeypatch):
    patch_ports(
        monkeypatch,
        [
            port_info("/dev/cu.Galaxy-Buds", "Galaxy Buds"),
            port_info("/dev/cu.debug-console", "n/a"),
            port_info("/dev/cu.usbmodem102", "GH5200 log", 0x0E8D, 0x0023),
            port_info("/dev/cu.usbmodem100", "GH5200", 0x0E8D, 0x0023),
            port_info("/dev/cu.usbserial-1", "Altro", 0x0403, 0x6001),
        ],
    )
    assert find_devices() == [
        DeviceCandidate("/dev/cu.usbmodem100", "GH5200", 0x0E8D, 0x0023, 0)
    ]


def test_find_devices_empty_when_no_teltonika(monkeypatch):
    patch_ports(monkeypatch, [port_info("/dev/cu.Galaxy-Buds"), port_info("/dev/cu.debug-console")])
    assert find_devices() == []
    patch_ports(monkeypatch, [])
    assert find_devices() == []


def test_find_devices_windows_interface_from_hwid_and_location(monkeypatch):
    patch_ports(
        monkeypatch,
        [
            port_info(
                "COM5", "USB Serial", 0x0E8D, 0x0023,
                hwid="USB VID:PID=0E8D:0023 LOCATION=1-2:x.2",
                location="1-2:x.2",
            ),
            port_info(
                "COM4", "USB Serial", 0x0E8D, 0x0023,
                hwid="USB VID:PID=0E8D:0023 LOCATION=1-2:x.0",
                location="1-2:x.0",
            ),
            port_info(
                "COM7", "USB Serial", 0x0E8D, 0x0023,
                hwid="USB\\VID_0E8D&PID_0023&MI_00\\7&1A2B&0&0000",
            ),
        ],
    )
    assert [c.port for c in find_devices()] == ["COM4", "COM7"]
    assert {c.interface for c in find_devices()} == {0}


def test_find_devices_linux_location(monkeypatch):
    patch_ports(
        monkeypatch,
        [
            port_info("/dev/ttyACM1", "x", 0x0E8D, 0x0023, location="1-2:1.2"),
            port_info("/dev/ttyACM0", "x", 0x0E8D, 0x0023, location="1-2:1.0"),
        ],
    )
    assert [c.port for c in find_devices()] == ["/dev/ttyACM0"]


def test_find_devices_unknown_interface_kept_only_if_sole(monkeypatch):
    patch_ports(monkeypatch, [port_info("/dev/ttyUSB9", "x", 0x0E8D, 0x0023)])
    assert find_devices() == [DeviceCandidate("/dev/ttyUSB9", "x", 0x0E8D, 0x0023, None)]
    patch_ports(
        monkeypatch,
        [
            port_info("/dev/ttyUSB9", "x", 0x0E8D, 0x0023),
            port_info("/dev/ttyUSB8", "x", 0x0E8D, 0x0023),
        ],
    )
    assert find_devices() == []


def test_find_devices_two_devices_both_listed(monkeypatch):
    patch_ports(
        monkeypatch,
        [
            port_info("/dev/cu.usbmodem1100", "A", 0x0E8D, 0x0023),
            port_info("/dev/cu.usbmodem1102", "A", 0x0E8D, 0x0023),
            port_info("/dev/cu.usbmodem2100", "B", 0x0E8D, 0x0023),
        ],
    )
    assert [c.port for c in find_devices()] == [
        "/dev/cu.usbmodem1100",
        "/dev/cu.usbmodem2100",
    ]


# --- SerialTransport (serial.Serial is always replaced) ---------------------


class FakeSerial:
    """Stand-in for serial.Serial. ``open_errors`` is consumed one per open()."""

    instances: list["FakeSerial"] = []
    open_errors: list[Exception] = []

    def __init__(self, **kwargs):
        self.config = dict(kwargs)
        self.port = None
        self.is_open = False
        self.dtr = None
        self.rts = None
        self.timeout = None
        self.written: list[bytes] = []
        self.incoming = bytearray()
        self.in_waiting = 0
        FakeSerial.instances.append(self)

    def open(self):
        if FakeSerial.open_errors:
            raise FakeSerial.open_errors.pop(0)
        self.is_open = True

    def close(self):
        self.is_open = False

    def write(self, data):
        if not self.is_open:
            raise serial.PortNotOpenError()
        self.written.append(data)
        return len(data)

    def flush(self):
        pass

    def read(self, n=1):
        chunk = bytes(self.incoming[:n])
        del self.incoming[:n]
        self.in_waiting = len(self.incoming)
        return chunk


@pytest.fixture
def fake_serial(monkeypatch):
    FakeSerial.instances = []
    FakeSerial.open_errors = []
    monkeypatch.setattr(serial, "Serial", FakeSerial)
    monkeypatch.setattr(transport, "OPEN_RETRY_DELAY", 0)
    return FakeSerial


def test_open_configures_port(fake_serial):
    t = SerialTransport("/dev/cu.usbmodem100")
    t.open()
    ser = fake_serial.instances[-1]
    assert ser.port == "/dev/cu.usbmodem100"
    assert ser.config["baudrate"] == 115200
    assert ser.config["bytesize"] == serial.EIGHTBITS
    assert ser.config["parity"] == serial.PARITY_NONE
    assert ser.config["stopbits"] == serial.STOPBITS_ONE
    assert ser.config["dsrdtr"] is False
    assert ser.config["rtscts"] is False
    assert ser.is_open and ser.dtr is True and ser.rts is True
    # A device that stops reading must not block a write forever.
    assert ser.config["write_timeout"] == 2


class FailingDtrSerial(FakeSerial):
    @property
    def dtr(self):
        return None

    @dtr.setter
    def dtr(self, value):
        if value is not None:
            raise serial.SerialException("could not set DTR: [Errno 6] Device not configured")


def test_dtr_failure_after_open_closes_the_port_and_raises_tlk_error(fake_serial, monkeypatch):
    monkeypatch.setattr(serial, "Serial", FailingDtrSerial)
    t = SerialTransport("/dev/cu.usbmodem100")
    with pytest.raises(TlkError) as exc:
        t.open()
    assert "/dev/cu.usbmodem100" in exc.value.message
    assert fake_serial.instances[-1].is_open is False
    with pytest.raises(serial.SerialException):  # nothing left half-open
        t.read(1, 0.01)


def test_read_zero_bytes_returns_at_once(fake_serial):
    t = SerialTransport("p")
    t.open()
    ser = fake_serial.instances[-1]
    ser.incoming = bytearray(b"abc")
    ser.in_waiting = 3
    assert t.read(0, 5) == b""
    assert t.read(-1, 5) == b""
    assert ser.timeout is None  # the port was not touched
    assert t.read(10, 0.01) == b"abc"


@pytest.mark.parametrize(
    "error",
    [
        serial.SerialException("could not open port 'COM3': PermissionError(13, 'Access is denied.', None, 5)"),
        # Localized Windows: single string, no errno, no English marker.
        serial.SerialException("could not open port 'COM3': PermissionError(13, 'Accesso negato.', None, 5)"),
        serial.SerialException("could not open port 'COM3': PermissionError(13, 'Zugriff verweigert', None, 5)"),
        serial.SerialException(errno.EBUSY, "could not open port /dev/x: [Errno 16] Resource busy"),
        serial.SerialException("device busy"),
        serial.SerialException(errno.EACCES, "could not open port /dev/x"),
        serial.SerialException("Could not exclusively lock port /dev/x: [Errno 35]"),
    ],
)
def test_busy_port_maps_to_portbusy_naming_configurator(fake_serial, error, monkeypatch):
    monkeypatch.setattr(transport, "POSIX", False)  # EACCES is "busy" only on Windows
    fake_serial.open_errors = [error] * 4
    t = SerialTransport("/dev/cu.usbmodem100")
    with pytest.raises(PortBusy) as exc:
        t.open()
    assert "Configurator" in exc.value.message
    assert len(fake_serial.instances) == 4  # four attempts, then give up
    assert exc.value.exit_code == 11


def test_open_retries_then_succeeds(fake_serial):
    fake_serial.open_errors = [serial.SerialException("Resource busy")] * 2
    t = SerialTransport("/dev/cu.usbmodem100")
    t.open()
    assert len(fake_serial.instances) == 3
    assert fake_serial.instances[-1].is_open


def test_open_waits_between_attempts(fake_serial, monkeypatch):
    sleeps = []
    monkeypatch.setattr(transport.time, "sleep", sleeps.append)
    monkeypatch.setattr(transport, "OPEN_RETRY_DELAY", 0.3)
    fake_serial.open_errors = [serial.SerialException("Resource busy")] * 4
    with pytest.raises(PortBusy):
        SerialTransport("p").open()
    assert sleeps == [0.3, 0.3, 0.3]


def test_open_missing_port_is_nodevice(fake_serial):
    fake_serial.open_errors = [serial.SerialException(errno.ENOENT, "could not open port: No such file")] * 4
    with pytest.raises(NoDevice):
        SerialTransport("/dev/cu.gone").open()


def test_open_other_failure_is_a_tlk_error(fake_serial):
    fake_serial.open_errors = [serial.SerialException("boom")] * 4
    with pytest.raises(TlkError) as exc:
        SerialTransport("/dev/cu.x").open()
    assert not isinstance(exc.value, (PortBusy, NoDevice))
    assert "boom" in exc.value.message


def test_write_forbidden_does_not_open_the_port(fake_serial):
    t = SerialTransport("/dev/cu.usbmodem100")
    with pytest.raises(ForbiddenCommand):
        t.write(b".reset\r")
    assert fake_serial.instances == []


def test_write_forbidden_on_open_port_writes_nothing(fake_serial):
    t = SerialTransport("p")
    t.open()
    with pytest.raises(ForbiddenCommand):
        t.write(b":cfg_default\r")
    assert fake_serial.instances[-1].written == []


def test_write_rejects_bytearray_and_sends_the_validated_object(fake_serial):
    t = SerialTransport("p")
    t.open()
    with pytest.raises(ForbiddenCommand):
        t.write(bytearray(commands.CFG_INFO))
    t.write(commands.CFG_INFO)
    assert fake_serial.instances[-1].written[0] is commands.CFG_INFO


def test_read_returns_what_is_available_without_waiting_for_n(fake_serial):
    t = SerialTransport("p")
    t.open()
    ser = fake_serial.instances[-1]
    ser.incoming = bytearray(b"abc")
    ser.in_waiting = 3
    assert t.read(100, 0.5) == b"abc"
    assert ser.timeout == 0.5
    assert t.read(100, 0.01) == b""


def test_io_on_closed_transport_raises_serial_exception(fake_serial):
    t = SerialTransport("p")
    with pytest.raises(serial.SerialException):
        t.read(1, 0.01)
    with pytest.raises(serial.SerialException):
        t.write(commands.CFG_INFO)
    t.open()
    t.close()
    with pytest.raises(serial.SerialException):
        t.read(1, 0.01)
    t.close()  # closing twice is harmless


# --- FakeDevice -------------------------------------------------------------


def exchange(dev, command, timeout=0.01):
    dev.write(command)
    out = b""
    while chunk := dev.read(4096, timeout):
        out += chunk
    return out


@pytest.fixture
def dev():
    d = FakeDevice(FIXTURES)
    d.open()
    return d


def test_fake_replies_with_fixtures(dev):
    assert parse_info(exchange(dev, commands.CFG_INFO))[2] == "GH52:1"
    assert exchange(dev, commands.CFG_INFO) == (FIXTURES / "cfg_info.bin").read_bytes()
    assert parse_secstatus(exchange(dev, commands.SEC_STATUS)).retries == 5
    assert exchange(dev, commands.CFG_CONNECT) == (FIXTURES / "cfg_connect.bin").read_bytes()
    assert exchange(dev, commands.CFG_GETCFG) == (FIXTURES / "getcfg.bin").read_bytes()


def test_fake_log_replies_and_no_reply_to_disconnect(dev):
    assert exchange(dev, commands.LOG_OFF) == b"Log Disabled for UART[2]\r"
    assert exchange(dev, commands.LOG_ON) == b"Log Enabled for UART[2]\r"
    assert exchange(dev, commands.CFG_DISCONNECT) == b""


def test_fake_records_everything_written(dev):
    dev.write(commands.LOG_OFF)
    dev.write(commands.CFG_INFO)
    assert dev.received == [commands.LOG_OFF, commands.CFG_INFO]


def test_fake_rejects_forbidden_bytes_and_does_not_record_them(dev):
    for bad in (b".reset\r", b":cfg_default\r", bytearray(commands.CFG_INFO), b":cfg_setparam:10:1\r"):
        with pytest.raises(ForbiddenCommand):
            dev.write(bad)
    assert dev.received == []


def test_fake_keeps_written_params_and_getcfg_reflects_them(dev):
    exchange(dev, commands.CFG_CONNECT)
    original = parse_getcfg(exchange(dev, commands.CFG_GETCFG))
    assert original[101] == "4"
    cmd = commands.setparam([(101, "9"), (102, "7")])
    reply = exchange(dev, cmd)
    assert reply == b"<SETPARAM_RESULT>:2\r"
    assert dev.params == {101: "9", 102: "7"}
    assert exchange(dev, commands.CFG_SAVE) == b"<SAVE_CFG_RESULT>:1\r"
    changed = parse_getcfg(exchange(dev, commands.CFG_GETCFG))
    assert changed[101] == "9" and changed[102] == "7"
    assert {k: v for k, v in changed.items() if k not in (101, 102)} == {
        k: v for k, v in original.items() if k not in (101, 102)
    }


def test_fake_read_returns_fewer_than_n_and_empty_waits(dev):
    dev.write(commands.LOG_OFF)
    first = dev.read(5, 0.01)
    assert first == b"Log D"
    rest = dev.read(1000, 0.01)
    assert first + rest == b"Log Disabled for UART[2]\r"
    start = time.monotonic()
    assert dev.read(10, 0.1) == b""
    assert time.monotonic() - start >= 0.09


def test_fake_busy_raises_portbusy_on_open():
    d = FakeDevice(FIXTURES, busy=True)
    with pytest.raises(PortBusy) as exc:
        d.open()
    assert "Configurator" in exc.value.message


def test_fake_io_before_open_raises_serial_exception():
    d = FakeDevice(FIXTURES)
    with pytest.raises(serial.SerialException):
        d.write(commands.CFG_INFO)
    with pytest.raises(serial.SerialException):
        d.read(1, 0.01)


def test_fake_disconnect_after_command():
    dev = FakeDevice(FIXTURES, disconnect_after=":cfg_save")
    dev.open()
    exchange(dev, commands.CFG_CONNECT)
    dev.write(commands.CFG_SAVE)  # processed, then the cable is pulled
    assert dev.received[-1] == commands.CFG_SAVE
    with pytest.raises(serial.SerialException):
        dev.read(10, 0.01)
    with pytest.raises(serial.SerialException):
        dev.write(commands.CFG_DISCONNECT)
    assert dev.received[-1] == commands.CFG_SAVE


def test_fake_disconnect_after_setparam_by_name():
    dev = FakeDevice(FIXTURES, disconnect_after=":cfg_setparam")
    dev.open()
    exchange(dev, commands.CFG_CONNECT)
    dev.write(commands.setparam([(101, "9")]))
    assert dev.params == {101: "9"}
    with pytest.raises(serial.SerialException):
        dev.read(1, 0.01)


def test_fake_config_commands_answer_only_in_config_mode(dev):
    # Outside config mode the fake stays silent, so a forgotten connect times out.
    assert exchange(dev, commands.CFG_GETCFG) == b""
    assert exchange(dev, commands.setparam([(101, "9")])) == b""
    assert exchange(dev, commands.CFG_SAVE) == b""
    assert dev.params == {}
    exchange(dev, commands.CFG_CONNECT)
    assert exchange(dev, commands.CFG_GETCFG) == (FIXTURES / "getcfg.bin").read_bytes()
    assert exchange(dev, commands.setparam([(101, "9")])) == b"<SETPARAM_RESULT>:1\r"
    exchange(dev, commands.CFG_DISCONNECT)
    assert exchange(dev, commands.CFG_GETCFG) == b""


def test_fake_protected_secstatus():
    d = FakeDevice(FIXTURES, protected=True)
    d.open()
    status = parse_secstatus(exchange(d, commands.SEC_STATUS))
    assert status.protected and not status.authorized and status.retries == 5


def test_fake_log_state_follows_log_commands_and_gates_emit_log(dev):
    assert dev.log_enabled  # on at start, like a plugged-in device
    dev.emit_log(["[2026.12.02 10:18:38]-[NETWORK]\tattempting to create pdp params..."])
    assert exchange(dev, commands.LOG_OFF).startswith(b"[2026.12.02 10:18:38]-[NETWORK]\t")
    assert not dev.log_enabled
    dev.emit_log(["[2026.12.02 10:18:39]-[NETWORK]\tnot sent"])
    assert dev.read(100, 0.01) == b""
    exchange(dev, commands.LOG_ON)
    dev.emit_log(["\tTimestamp: 1796207503000", "status FIX: 0\r\n"])
    assert dev.read(100, 0.01) == b"\tTimestamp: 1796207503000\rstatus FIX: 0\r\n"


def test_fake_inject_log_goes_before_cfg_connect_tag_and_inside_getcfg():
    lines = ["[2026.12.02 10:18:38]-[NETWORK]\tattempting to create pdp params...", "\tIO ID[240]: 1"]
    d = FakeDevice(FIXTURES, inject_log=lines)
    d.open()
    d.write(commands.LOG_OFF)  # injected lines leak even with the log off
    d.read(100, 0.01)
    block = b"[2026.12.02 10:18:38]-[NETWORK]\tattempting to create pdp params...\r\tIO ID[240]: 1\r"
    connect = exchange(d, commands.CFG_CONNECT)
    assert connect.endswith(block + b"<CFG_CONNECT>\r")
    getcfg = exchange(d, commands.CFG_GETCFG)
    original = (FIXTURES / "getcfg.bin").read_bytes()
    assert getcfg.replace(block, b"", 1) == original
    position = getcfg.index(block)
    assert len(original) * 0.25 < position < len(original) * 0.75


def test_posix_eacces_is_a_permission_problem_not_a_busy_port(fake_serial, monkeypatch):
    monkeypatch.setattr(transport, "POSIX", True)
    fake_serial.open_errors = [
        serial.SerialException(errno.EACCES, "could not open port /dev/ttyACM0: [Errno 13] Permission denied")
    ] * 4
    with pytest.raises(PortPermission) as exc:
        SerialTransport("/dev/ttyACM0").open()
    assert "dialout" in exc.value.message and "/dev/ttyACM0" in exc.value.message
    assert not isinstance(exc.value, PortBusy) and exc.value.exit_code == 1


def test_windows_access_denied_stays_a_busy_port(fake_serial, monkeypatch):
    monkeypatch.setattr(transport, "POSIX", False)
    fake_serial.open_errors = [
        serial.SerialException("could not open port 'COM3': PermissionError(13, 'Accesso negato.', None, 5)")
    ] * 4
    with pytest.raises(PortBusy):
        SerialTransport("COM3").open()


def test_windows_missing_com_port_is_nodevice(fake_serial, monkeypatch):
    monkeypatch.setattr(transport, "POSIX", False)
    fake_serial.open_errors = [
        serial.SerialException(
            "could not open port 'COM9': FileNotFoundError(2, 'Impossibile trovare il file specificato.', None, 2)"
        )
    ] * 4
    with pytest.raises(NoDevice) as exc:
        SerialTransport("COM9").open()
    assert exc.value.exit_code == 10 and "COM9" in exc.value.message


def test_could_not_open_port_without_errno_is_nodevice(fake_serial):
    fake_serial.open_errors = [serial.SerialException("could not open port 'COM9': OSError(22, 'x')")] * 4
    with pytest.raises(NoDevice):
        SerialTransport("COM9").open()


class CountingSerial(FakeSerial):
    """Counts the assignments of ``timeout`` (pyserial on Windows reconfigures the port each time)."""

    def __init__(self, **kwargs):
        self.timeout_sets = 0
        super().__init__(**kwargs)

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        self._timeout = value
        self.timeout_sets += 1


def test_read_sets_the_timeout_only_when_it_changes(fake_serial, monkeypatch):
    monkeypatch.setattr(serial, "Serial", CountingSerial)
    t = SerialTransport("p")
    t.open()
    ser = fake_serial.instances[-1]
    before = ser.timeout_sets  # the constructor's own assignment
    for _ in range(20):
        t.read(10, 0.05)
    assert ser.timeout_sets == before + 1 and ser.timeout == 0.05
    t.read(10, 0.2)
    assert ser.timeout_sets == before + 2
