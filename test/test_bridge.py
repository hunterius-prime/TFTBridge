#
# Unit tests for tft_bridge.py, no Klipper, pyserial or TFT needed:
#   python3 -m unittest discover test
# The socket and pty tests run on Linux only (skipped elsewhere).
#

import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import tft_bridge
from tft_bridge import Bridge, command_of, load_settings


class FakeApi:
    def __init__(self, version='v0.14.0-1', speed=1.0, flow=1.0):
        self.version = version
        self.status = {'gcode_move': {'speed_factor': speed, 'extrude_factor': flow}}
        self.requests = 0

    def software_version(self):
        self.requests += 1
        return self.version

    def query_objects(self, objects):
        self.requests += 1
        return self.status


def bridge(api=None, **settings):
    s = load_settings()
    for name, value in settings.items():
        setattr(s, name, value)
    return Bridge(s, api or FakeApi())


def write_config(text):
    f = tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False)
    f.write(text)
    f.close()
    return f.name


class CommandParsingTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual((b'M220', b''), command_of(b'M220'))

    def test_case_whitespace_args(self):
        self.assertEqual((b'M220', b'S110 D0'), command_of(b'  m220 S110 D0 \r'))

    def test_line_number_checksum_comment(self):
        self.assertEqual((b'M115', b''), command_of(b'N12 M115*39'))
        self.assertEqual((b'G28', b'X'), command_of(b'G28 X ; home'))


class TftToKlipperTests(unittest.TestCase):
    def test_commands_forwarded_with_lf(self):
        self.assertEqual((b'G28 X\n', b''), bridge().from_tft(b'G28 X\r\n'))

    def test_partial_lines_joined(self):
        b = bridge()
        self.assertEqual((b'', b''), b.from_tft(b'G1 X10'))
        self.assertEqual((b'G1 X10 Y20\n', b''), b.from_tft(b' Y20\n'))

    def test_several_lines_in_one_read(self):
        self.assertEqual((b'M105\nM114\n', b''), bridge().from_tft(b'M105\nM114\n'))

    def test_empty_lines_ignored(self):
        self.assertEqual((b'M105\n', b''), bridge().from_tft(b'\n\r\nM105\n'))

    def test_endless_garbage_dropped(self):
        b = bridge()
        with mock.patch.object(tft_bridge, 'log'):
            b.from_tft(b'x' * (tft_bridge.MAX_PARTIAL + 1))
        self.assertEqual((b'M105\n', b''), b.from_tft(b'\nM105\n'))


class LocalReplyTests(unittest.TestCase):
    def test_m115_reports_firmware_and_capabilities(self):
        to_klipper, reply = bridge(machine_type='V-Core 3', extruder_count=2).from_tft(b'M115\n')
        self.assertEqual(b'', to_klipper)
        lines = reply.decode().splitlines()
        self.assertTrue(lines[0].startswith('FIRMWARE_NAME:Klipper v0.14.0-1 SOURCE_CODE_URL:'))
        self.assertIn('MACHINE_TYPE:V-Core 3 EXTRUDER_COUNT:2', lines[0])
        for cap in ('Cap:EEPROM:0', 'Cap:AUTOLEVEL:1', 'Cap:Z_PROBE:1', 'Cap:AUTOREPORT_TEMP:0'):
            self.assertIn(cap, lines)
        self.assertEqual('ok', lines[-1])

    def test_m115_without_api(self):
        _, reply = bridge(FakeApi(version=None)).from_tft(b'M115\n')
        self.assertTrue(reply.startswith(b'FIRMWARE_NAME:Klipper SOURCE_CODE_URL:'))

    def test_m220_m221_queries_answered_from_klipper(self):
        b = bridge(FakeApi(speed=1.25, flow=0.9))
        self.assertEqual((b'', b'FR:125%\nok\n'), b.from_tft(b'M220\n'))
        self.assertEqual((b'', b'echo:E0 Flow: 90%\nok\n'), b.from_tft(b'M221\n'))

    def test_m220_query_without_api_does_not_reset(self):
        api = FakeApi()
        api.status = None
        self.assertEqual((b'', b'ok\n'), bridge(api).from_tft(b'M220\n'))

    def test_m220_m221_with_value_forwarded(self):
        api = FakeApi()
        self.assertEqual((b'M220 S110\nM221 S95 D0\n', b''), bridge(api).from_tft(b'M220 S110\nM221 S95 D0\n'))
        self.assertEqual(0, api.requests)

    def test_stub_commands(self):
        b = bridge()
        for command in (b'M92', b'M500', b'M503 S0'):
            with self.subTest(command=command):
                self.assertEqual((b'', b'ok\n'), b.from_tft(command + b'\n'))

    def test_commands_with_macros_forwarded(self):
        # M211, M420 and M851 are handled by tft_macros.cfg
        self.assertEqual((b'M211 S0\nM420 S1\nM851\n', b''), bridge().from_tft(b'M211 S0\nM420 S1\nM851\n'))

    def test_stub_commands_configurable(self):
        self.assertEqual((b'M92\n', b''), bridge(stub_commands=['M500']).from_tft(b'M92\n'))

    def test_reply_order_with_forwarded_commands(self):
        self.assertEqual((b'M105\nM114\n', b'ok\n'), bridge().from_tft(b'M105\nM500\nM114\n'))


class KlipperToTftTests(unittest.TestCase):
    def test_whole_lines_passed(self):
        self.assertEqual(b'ok T:20\nok\n', bridge().from_klipper(b'ok T:20\nok\n'))

    def test_partial_line_held_back(self):
        b = bridge()
        self.assertEqual(b'ok\n', b.from_klipper(b'ok\nX:1 Y'))
        self.assertEqual(b'X:1 Y:2\n', b.from_klipper(b':2\n'))

    def test_leveling_type_words_rewritten(self):
        # the TFT would switch from ABL to MBL mode on "Mesh Bed Leveling"
        self.assertEqual(b'// Bed mesh calibration Complete\nok\n',
                         bridge().from_klipper(b'// Mesh Bed Leveling Complete\nok\n'))

    def test_long_line_without_lf_not_held_forever(self):
        data = b'x' * tft_bridge.MAX_PARTIAL
        self.assertEqual(data, bridge().from_klipper(data))


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        s = load_settings()
        self.assertEqual('/dev/ttyS1', s.tft_device)
        self.assertEqual(250000, s.tft_baud)
        self.assertFalse(s.trace)
        self.assertEqual(os.path.expanduser('~/printer_data/comms/klippy.sock'), s.klipper_socket)
        self.assertEqual('0', s.capabilities['EEPROM'])

    def test_example_config_matches_defaults(self):
        example = os.path.join(os.path.dirname(tft_bridge.__file__), 'tft_bridge.conf.example')
        self.assertEqual(vars(load_settings()), vars(load_settings(example)))

    def test_config_file_and_overrides(self):
        path = write_config('[bridge]\ntft_device: /dev/ttyAMA0  # wired to GPIO\ntft_baud = 115200\n'
                            'trace: yes\nstub_commands: m92 m503\n'
                            '[printer]\nmachine_type: V-Core 3\n'
                            '[capabilities]\nz_probe: 0\nBABYSTEPPING: 1\n')
        self.addCleanup(os.unlink, path)
        s = load_settings(path, {'tft_baud': 250000, 'tft_device': None})
        self.assertEqual('/dev/ttyAMA0', s.tft_device)
        self.assertEqual(250000, s.tft_baud)
        self.assertTrue(s.trace)
        self.assertEqual(['M92', 'M503'], s.stub_commands)
        self.assertEqual('V-Core 3', s.machine_type)
        self.assertEqual('0', s.capabilities['Z_PROBE'])
        self.assertEqual('1', s.capabilities['BABYSTEPPING'])

    def test_unknown_option_rejected(self):
        path = write_config('[bridge]\ntft_devce: /dev/ttyS1\n')
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(ValueError, 'tft_devce'):
            load_settings(path)

    def test_unknown_section_rejected(self):
        path = write_config('[tftbridge]\ntft_device: /dev/ttyS1\n')
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(ValueError, 'tftbridge'):
            load_settings(path)

    def test_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            load_settings('/nonexistent/tft_bridge.conf')

    def test_main_reports_config_error(self):
        path = write_config('[bridge]\ntft_baud: fast\n')
        self.addCleanup(os.unlink, path)
        with mock.patch.object(tft_bridge, 'log'):
            self.assertEqual(2, tft_bridge.main(['--config', path]))


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'needs Unix sockets')
class KlippyApiTests(unittest.TestCase):
    def serve(self, reply):
        """fake klippy.sock answering one request, returns (path, received requests)"""
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'klippy.sock')
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(1)
        received = []

        def handle():
            conn, _ = server.accept()
            with conn:
                data = b''
                while b'\x03' not in data:
                    data += conn.recv(4096)
                request = json.loads(data[:-1])
                received.append(request)
                conn.sendall(json.dumps(dict(reply, id=request['id'])).encode() + b'\x03')
            server.close()
        threading.Thread(target=handle, daemon=True).start()
        return path, received

    def test_query_objects(self):
        path, received = self.serve({'result': {'eventtime': 1., 'status': {'gcode_move': {'speed_factor': 1.5}}}})
        status = tft_bridge.KlippyApi(path).query_objects({'gcode_move': ['speed_factor']})
        self.assertEqual({'gcode_move': {'speed_factor': 1.5}}, status)
        self.assertEqual('objects/query', received[0]['method'])
        self.assertEqual({'objects': {'gcode_move': ['speed_factor']}}, received[0]['params'])

    def test_software_version(self):
        path, _ = self.serve({'result': {'software_version': 'v0.14.0-1', 'state': 'ready'}})
        self.assertEqual('v0.14.0-1', tft_bridge.KlippyApi(path).software_version())

    def test_error_reply(self):
        path, _ = self.serve({'error': {'message': 'Klipper not ready'}})
        with mock.patch.object(tft_bridge, 'log') as log:
            self.assertIsNone(tft_bridge.KlippyApi(path).software_version())
        self.assertIn('Klipper not ready', log.call_args[0][0])

    def test_missing_socket(self):
        with mock.patch.object(tft_bridge, 'log'):
            self.assertIsNone(tft_bridge.KlippyApi('/nonexistent/klippy.sock').query_objects({}))


@unittest.skipUnless(hasattr(os, 'openpty'), 'needs ptys')
class RunLoopTests(unittest.TestCase):
    """run() with two ptys: one plays the TFT UART, one Klipper's klippy.serial"""

    def setUp(self):
        import tty
        self.tft_master, tft_slave = os.openpty()
        self.klipper_master, klipper_slave = os.openpty()
        for fd in (self.tft_master, self.klipper_master):
            tty.setraw(fd)
        self.klipper_path = os.ttyname(klipper_slave)
        tft_path = os.ttyname(tft_slave)

        class FakeSerial:
            def __init__(self, device, baud, timeout=None):
                self.fd = os.open(tft_path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)

            def fileno(self):
                return self.fd
        self.result = []
        s = load_settings(None, {'klipper_device': self.klipper_path, 'wait': 1,
                                 'klipper_socket': '/nonexistent/klippy.sock'})
        for patch in (mock.patch.dict(sys.modules, {'serial': types.SimpleNamespace(Serial=FakeSerial)}),
                      mock.patch.object(tft_bridge, 'log')):
            patch.start()
            self.addCleanup(patch.stop)
        self.thread = threading.Thread(target=lambda: self.result.append(tft_bridge.run(s)), daemon=True)
        self.thread.start()
        time.sleep(0.3)
        self.open_fds = {self.tft_master, self.klipper_master, tft_slave, klipper_slave}
        self.addCleanup(self.close_all)

    def close_all(self):
        for fd in self.open_fds:
            os.close(fd)
        self.thread.join(2.)  # klippy.serial closed -> run() returns

    def read(self, fd, expected, timeout=2.):
        data = b''
        end = time.monotonic() + timeout
        while len(data) < len(expected) and time.monotonic() < end:
            import select
            if select.select([fd], [], [], 0.1)[0]:
                data += os.read(fd, 4096)
        return data

    def test_traffic_both_ways_and_local_replies(self):
        os.write(self.tft_master, b'M105\r\nM500\n')
        self.assertEqual(b'M105\n', self.read(self.klipper_master, b'M105\n'))
        self.assertEqual(b'ok\n', self.read(self.tft_master, b'ok\n'))
        os.write(self.klipper_master, b'ok T:20.0 /0.0\n')
        self.assertEqual(b'ok T:20.0 /0.0\n', self.read(self.tft_master, b'ok T:20.0 /0.0\n'))

    def test_exits_when_klipper_closes(self):
        os.close(self.klipper_master)
        self.open_fds.discard(self.klipper_master)
        self.thread.join(2.)
        self.assertEqual([1], self.result)


if __name__ == '__main__':
    unittest.main()
