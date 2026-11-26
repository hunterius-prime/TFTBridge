#!/usr/bin/env python3
"""BTT TFT <-> Klipper serial bridge.

Runs as its own process (systemd service tft-bridge), NOT inside Klipper.
Forwards G-code lines from the TFT UART to Klipper's G-code pseudo-tty
(klippy.serial) and Klipper's replies back to the TFT. Uses select(), so it
sleeps while there is no traffic.

The bridge answers a few Marlin queries itself, because Klipper can't answer them
the way the TFT expects:
  M115              firmware name + capabilities, which switch TFT menus on/off
  M220, M221        bare queries: current speed / flow factor, read through
                    Klipper's API socket (klippy.sock); Klipper itself would
                    reset them to 100 %
  M92 M211 M420 M500 M503  Marlin-only settings queries, answered with a plain "ok"

Klipper's "Mesh Bed Leveling ..." messages are reworded, because the TFT would read them
as "this printer uses manual mesh leveling" and drop its ABL menu.

pyserial is used for the TFT port because 250000 baud is not a standard POSIX
rate: socat/stty cannot set it, pyserial uses the Linux termios2 (BOTHER) call.

Exits with an error when either side goes away (e.g. Klipper service restart
creates a new pty); systemd then restarts the bridge.
"""
import argparse
import configparser
import errno
import json
import os
import re
import select
import socket
import sys
import time

VERSION = "2.0.2"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "tft_bridge.conf")

# Reported to the TFT as "Cap:<NAME>:<value>" in the M115 reply
DEFAULT_CAPABILITIES = {
    "EEPROM": "0",           # Klipper has no EEPROM: no "save settings" (M500) prompts
    "AUTOLEVEL": "1",        # ABL menu, sends G29 (macro in tft_macros.cfg)
    "Z_PROBE": "1",          # probe menus
    "LEVELING_DATA": "1",
    "AUTOREPORT_POS": "0",   # Klipper has no M154, the TFT polls M114
    "AUTOREPORT_TEMP": "0",  # Klipper has no M155, the TFT polls M105
}
DEFAULT_STUB_COMMANDS = "M92 M211 M420 M500 M503"

BRIDGE_OPTIONS = {"tft_device", "tft_baud", "klipper_device", "klipper_socket",
                  "wait", "trace", "stub_commands"}
PRINTER_OPTIONS = {"machine_type", "extruder_count"}

MAX_PARTIAL = 4096  # bytes kept while waiting for the end of a line

# Klipper messages the TFT misreads. It looks for these words in every reply to detect the
# leveling type, so Klipper's "Mesh Bed Leveling Complete" (end of BED_MESH_CALIBRATE)
# would switch it from its ABL menu to manual mesh leveling until the next power-on.
KLIPPER_REWRITES = (
    (b"Mesh Bed Leveling", b"Bed mesh calibration"),
    (b"Auto Bed Leveling", b"Bed mesh calibration"),
    (b"Unified Bed Leveling", b"Bed mesh calibration"),
)

LINE_NUMBER = re.compile(rb"^N\d+\s*")
CHECKSUM = re.compile(rb"\*\d+$")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


#
# settings: defaults < config file < command line
#
class Settings:
    def __init__(self):
        self.tft_device = "/dev/ttyS1"
        self.tft_baud = 250000
        self.klipper_device = "~/printer_data/comms/klippy.serial"
        self.klipper_socket = "~/printer_data/comms/klippy.sock"
        self.wait = 30
        self.trace = False
        self.stub_commands = DEFAULT_STUB_COMMANDS.split()
        self.machine_type = "3D Printer"
        self.extruder_count = 1
        self.capabilities = dict(DEFAULT_CAPABILITIES)


def load_settings(path=None, overrides=None):
    s = Settings()
    if path:
        cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
        if not cp.read(path):
            raise FileNotFoundError("config file not found: %s" % path)
        for section in cp.sections():
            if section not in ("bridge", "printer", "capabilities"):
                raise ValueError("%s: unknown section [%s]" % (path, section))
        if cp.has_section("bridge"):
            b = cp["bridge"]
            check_options(path, "bridge", b, BRIDGE_OPTIONS)
            s.tft_device = b.get("tft_device", s.tft_device)
            s.tft_baud = b.getint("tft_baud", s.tft_baud)
            s.klipper_device = b.get("klipper_device", s.klipper_device)
            s.klipper_socket = b.get("klipper_socket", s.klipper_socket)
            s.wait = b.getint("wait", s.wait)
            s.trace = b.getboolean("trace", s.trace)
            s.stub_commands = b.get("stub_commands", " ".join(s.stub_commands)).upper().split()
        if cp.has_section("printer"):
            p = cp["printer"]
            check_options(path, "printer", p, PRINTER_OPTIONS)
            s.machine_type = p.get("machine_type", s.machine_type)
            s.extruder_count = p.getint("extruder_count", s.extruder_count)
        if cp.has_section("capabilities"):
            for name, value in cp["capabilities"].items():
                s.capabilities[name.upper()] = value.strip()
    for name, value in (overrides or {}).items():
        if value is not None:
            setattr(s, name, value)
    s.klipper_device = os.path.expanduser(s.klipper_device)
    s.klipper_socket = os.path.expanduser(s.klipper_socket)
    return s


def check_options(path, section, options, allowed):
    unknown = set(options) - allowed
    if unknown:
        raise ValueError("%s: unknown option(s) in [%s]: %s" % (path, section, ", ".join(sorted(unknown))))


#
# Klipper API socket (klippy.sock, started with "-a"), one short connection per request
#
class KlippyApi:
    def __init__(self, path, timeout=1.0):
        self.path = path
        self.timeout = timeout

    def request(self, method, params=None):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(self.path)
                message = {"id": 1, "method": method, "params": params or {}}
                sock.sendall(json.dumps(message).encode() + b"\x03")
                data = b""
                while b"\x03" not in data:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("connection closed")
                    data += chunk
            reply = json.loads(data.split(b"\x03", 1)[0])
            if "error" in reply:
                raise RuntimeError(reply["error"].get("message", reply["error"]))
            return reply["result"]
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            log("klippy API '%s' failed: %s" % (method, e))
            return None

    def software_version(self):
        result = self.request("info")
        return result.get("software_version") if result else None

    def query_objects(self, objects):
        result = self.request("objects/query", {"objects": objects})
        return result.get("status") if result else None


#
# "N12 m220 ; comment*85" -> (b"M220", b"")
#
def command_of(line):
    line = CHECKSUM.sub(b"", LINE_NUMBER.sub(b"", line.strip())).split(b";", 1)[0].strip()
    word, _, rest = line.partition(b" ")
    return word.upper(), rest.strip()


#
# protocol logic, no I/O: bytes in, bytes out
#
class Bridge:
    def __init__(self, settings, api):
        self.settings = settings
        self.api = api
        self.tft_buffer = bytearray()
        self.klipper_buffer = bytearray()

    def from_tft(self, data):
        """TFT data in -> (bytes for Klipper, bytes for the TFT)"""
        self.tft_buffer += data
        to_klipper, to_tft = bytearray(), bytearray()
        while True:
            end = self.tft_buffer.find(b"\n")
            if end < 0:
                break
            line = bytes(self.tft_buffer[:end]).strip()
            del self.tft_buffer[:end + 1]
            if not line:
                continue
            reply = self.local_reply(line)
            if reply is None:
                to_klipper += line + b"\n"
            else:
                to_tft += reply
        if len(self.tft_buffer) > MAX_PARTIAL:
            log("dropping %d bytes from the TFT without end of line" % len(self.tft_buffer))
            self.tft_buffer.clear()
        return bytes(to_klipper), bytes(to_tft)

    def from_klipper(self, data):
        """Klipper data in -> bytes for the TFT. Only whole lines are passed on, so
        the bridge's own replies never land in the middle of a Klipper line."""
        self.klipper_buffer += data
        end = self.klipper_buffer.rfind(b"\n")
        if end < 0:
            if len(self.klipper_buffer) < MAX_PARTIAL:
                return b""
            end = len(self.klipper_buffer) - 1
        out = bytes(self.klipper_buffer[:end + 1])
        del self.klipper_buffer[:end + 1]
        for old, new in KLIPPER_REWRITES:
            out = out.replace(old, new)
        return out

    def local_reply(self, line):
        command, args = command_of(line)
        if command == b"M115":
            return self.m115()
        if command in (b"M220", b"M221") and not args:
            return self.speed_query(command)
        if command.decode("ascii", "replace") in self.settings.stub_commands:
            return b"ok\n"
        return None

    def m115(self):
        s = self.settings
        name = ("Klipper " + (self.api.software_version() or "")).strip()
        lines = ["FIRMWARE_NAME:%s SOURCE_CODE_URL:github.com/Klipper3d/klipper PROTOCOL_VERSION:1.0"
                 " MACHINE_TYPE:%s EXTRUDER_COUNT:%d" % (name, s.machine_type, s.extruder_count)]
        lines += ["Cap:%s:%s" % item for item in s.capabilities.items()]
        lines.append("ok")
        return ("\n".join(lines) + "\n").encode()

    def speed_query(self, command):
        status = self.api.query_objects({"gcode_move": ["speed_factor", "extrude_factor"]})
        if not status or "gcode_move" not in status:
            return b"ok\n"  # better no value than letting Klipper reset it to 100 %
        gcode_move = status["gcode_move"]
        if command == b"M220":
            return ("FR:%d%%\nok\n" % round(gcode_move["speed_factor"] * 100)).encode()
        return ("echo:E0 Flow: %d%%\nok\n" % round(gcode_move["extrude_factor"] * 100)).encode()


#
# I/O
#
def open_klipper_pty(path, wait):
    import termios
    import tty
    deadline = time.monotonic() + wait
    while True:
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            break
        except FileNotFoundError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    tty.setraw(fd, termios.TCSANOW)
    return fd


def write_all(fd, data):
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
            view = view[n:]
        except BlockingIOError:
            select.select([], [fd], [], 1.0)


def read_some(fd):
    """b"" when the other side is gone, None when there is nothing to read"""
    try:
        return os.read(fd, 4096)
    except BlockingIOError:
        return None
    except OSError as e:
        if e.errno == errno.EIO:  # pty closed by Klipper
            return b""
        raise


def run(s):
    import serial  # pyserial, available in ~/klippy-env
    tft = serial.Serial(s.tft_device, s.tft_baud, timeout=0)
    tft_fd = tft.fileno()
    klipper_fd = open_klipper_pty(s.klipper_device, s.wait)
    bridge = Bridge(s, KlippyApi(s.klipper_socket))
    log("bridging %s @%d <-> %s (%s)" % (s.tft_device, s.tft_baud, s.klipper_device,
                                         os.path.realpath(s.klipper_device)))
    name = {tft_fd: "TFT", klipper_fd: "Klipper"}
    while True:
        readable, _, _ = select.select([tft_fd, klipper_fd], [], [])
        for fd in readable:
            data = read_some(fd)
            if data is None:
                continue
            if not data:
                log("%s side closed, exiting" % name[fd])
                return 1
            if s.trace:
                log("%s: %r" % (name[fd], data))
            if fd == tft_fd:
                to_klipper, to_tft = bridge.from_tft(data)
                if to_klipper:
                    write_all(klipper_fd, to_klipper)
                if to_tft:
                    if s.trace:
                        log("bridge -> TFT: %r" % to_tft)
                    write_all(tft_fd, to_tft)
            else:
                to_tft = bridge.from_klipper(data)
                if to_tft:
                    write_all(tft_fd, to_tft)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", help="config file (default: tft_bridge.conf next to this script, if present)")
    ap.add_argument("--tft", help="TFT serial device, e.g. /dev/ttyS1")
    ap.add_argument("--baud", type=int, help="TFT baud rate")
    ap.add_argument("--klipper", help="Klipper G-code pty (klippy.serial)")
    ap.add_argument("--socket", help="Klipper API socket (klippy.sock)")
    ap.add_argument("--wait", type=int, help="seconds to wait for klippy.serial")
    ap.add_argument("--trace", action="store_true", default=None, help="log all traffic (debugging)")
    ap.add_argument("--check", action="store_true", help="only check the config and print the settings")
    ap.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    args = ap.parse_args(argv)

    config = args.config
    if config is None and os.path.exists(DEFAULT_CONFIG):
        config = DEFAULT_CONFIG
    try:
        s = load_settings(config, {"tft_device": args.tft, "tft_baud": args.baud,
                                   "klipper_device": args.klipper, "klipper_socket": args.socket,
                                   "wait": args.wait, "trace": args.trace})
    except (OSError, ValueError, configparser.Error) as e:
        log("config error: %s" % e)
        return 2
    log("tft_bridge %s, config: %s" % (VERSION, config or "built-in defaults"))
    if args.check:
        for name, value in sorted(vars(s).items()):
            print("%s: %s" % (name, value))
        return 0
    return run(s)


if __name__ == "__main__":
    sys.exit(main())
