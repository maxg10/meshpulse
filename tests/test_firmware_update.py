"""backend/firmware_update.py against a fake radio, a fake /sys and a fake drive."""

import hashlib
import io
import os
import shutil
import stat
import struct
import sys
import tempfile
import threading
import types
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))
import firmware_update as fu  # noqa: E402

SERIAL = '63DE32A35C4A9FEC'
OLD, NEW = '2.7.15.567b8ea', '2.7.26.54e0d8d'
TARGET = 'seeed_wio_tracker_L1'
ZIP = f'firmware-nrf52840-{NEW}.zip'


def make_uf2(n=10, family=fu.FAMILY_NRF52840, skip=None):
    out = b''
    for i in range(n):
        if i == skip:
            continue
        head = struct.pack('<8I', fu.UF2_MAGIC0, fu.UF2_MAGIC1, fu.UF2_FLAG_FAMILY, 0x27000 + i * 256,
                           256, i, n, family)
        out += head + bytes([i % 256]) * 256 + b'\0' * (476 - 256) + struct.pack('<I', fu.UF2_MAGIC_END)
    return out


def make_zip(members):
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        for name, data in members.items():
            z.writestr(name, data)
    return b.getvalue()


class Fake:
    """A Tracker L1 on USB: serial port, bootloader drive, meshtastic CLI."""

    def __init__(self, root, image_ok=True, disk_serial=SERIAL, report=NEW):
        self.root = root
        self.sys_block = os.path.join(root, 'sys', 'block')
        self.sys_tty = os.path.join(root, 'sys', 'class', 'tty')
        self.dev = os.path.join(root, 'dev')
        self.usb = os.path.join(root, 'sys', 'devices', 'usb1', '1-1.2')
        for d in (self.sys_block, self.sys_tty, self.dev, self.usb):
            os.makedirs(d, exist_ok=True)
        for name, val in (('idVendor', '2886'), ('serial', SERIAL)):
            with open(os.path.join(self.usb, name), 'w') as f:
                f.write(val + '\n')
        os.makedirs(os.path.join(self.usb, '1-1.2:1.0', 'tty'), exist_ok=True)
        self.port = os.path.join(self.dev, 'ttyACM0')
        open(self.port, 'w').close()
        os.makedirs(os.path.join(self.sys_tty, 'ttyACM0'))
        os.symlink(os.path.join(self.usb, '1-1.2:1.0'), os.path.join(self.sys_tty, 'ttyACM0', 'device'))
        self.disk_serial = disk_serial
        self.report = report
        self.calls = []
        self.in_bootloader = False

    def add_disk(self, name='sda', serial=None):
        usb = os.path.join(self.root, 'sys', 'devices', 'usb1', f'disk-{name}')
        os.makedirs(os.path.join(usb, 'host0'), exist_ok=True)
        for n, val in (('idVendor', '239a'), ('serial', serial or self.disk_serial)):
            with open(os.path.join(usb, n), 'w') as f:
                f.write(val + '\n')
        d = os.path.join(self.sys_block, name)
        os.makedirs(d)
        with open(os.path.join(usb, 'host0', 'model'), 'w') as f:
            f.write('nRF UF2         \n')
        os.symlink(os.path.join(usb, 'host0'), os.path.join(d, 'device'))
        with open(os.path.join(d, 'size'), 'w') as f:
            f.write('65536\n')
        with open(os.path.join(self.dev, name), 'wb') as f:
            f.write(b'\0' * 512)

    def written(self, name='sda'):
        with open(os.path.join(self.dev, name), 'rb') as f:
            return f.read()

    def run(self, cmd, **kw):
        self.calls.append(cmd[3:])
        out = ''
        if '--export-config' in cmd:
            out = 'owner: max0\nconfig:\n  lora:\n    region: EU_868\n'
            if self.report == NEW and not self.in_bootloader and len(self.calls) > 3:
                out += '  device:\n    lsSecs: 86400\n'
        elif '--enter-dfu' in cmd:
            self.in_bootloader = True
            os.remove(self.port)
            self.add_disk()
        elif '--device-metadata' in cmd:
            out = f'firmware_version: {self.report}\nhw_model: SEEED_WIO_TRACKER_L1\n'
        return types.SimpleNamespace(returncode=0, stdout=out, stderr='')

    def sleep(self, s):
        """Time passes: a drive that got the whole image restarts the radio."""
        d = os.path.join(self.sys_block, 'sda')
        if self.in_bootloader and os.path.exists(d) and len(self.written()) > fu.WRITE_OFFSET_BLOCKS * 512:
            shutil.rmtree(d)
            open(self.port, 'w').close()
            self.in_bootloader = False


class FakeSI:
    def __init__(self, pio=None):
        self.iface = types.SimpleNamespace(myInfo=types.SimpleNamespace(pio_env=pio), devPath=None)
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True


class FakeCheck:
    def __init__(self, pkg):
        self.pkg = pkg

    def package(self, hw):
        return self.pkg if hw == 'SEEED_WIO_TRACKER_L1' else None


class FirmwareUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = Fake(self.tmp)
        self.image = make_uf2(12)
        self.zip = make_zip({f'firmware-{TARGET}-{NEW}.uf2': self.image,
                             f'firmware-{TARGET}_eink-{NEW}.uf2': make_uf2(3)})
        self.rule = os.path.join(self.tmp, '60-meshpulse-uf2.rules')
        open(self.rule, 'w').close()
        self.pkg = {'version': NEW, 'arch': 'nrf52840', 'zip': ZIP,
                    'url': fu.DOWNLOAD_PREFIX + f'v{NEW}/{ZIP}', 'size': len(self.zip),
                    'digest': 'sha256:' + hashlib.sha256(self.zip).hexdigest(),
                    'targets': [{'target': TARGET, 'name': 'Seeed Wio Tracker L1'}]}
        self.si = FakeSI()
        self.mapper = types.SimpleNamespace(
            connection_type='serial', port=self.fake.port, meshtastic_cmd='meshtastic',
            tracker_info={'hw_model': 'SEEED_WIO_TRACKER_L1', 'firmware': OLD},
            _port_hold=threading.Event(), _serial_iface=self.si, _force_reconnect=False,
            _last_radio_packet_time=0)
        self.flashed = []
        self.downloads = []
        self.throttled = 0x50000
        self.scan = False

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, payload=None, **kw):
        def opener(url):
            self.downloads.append(url)
            return io.BytesIO(payload or self.zip)
        args = dict(work_dir=os.path.join(self.tmp, 'work'), runner=self.fake.run, sleep=self.fake.sleep,
                    opener=opener, sys_block=self.fake.sys_block, sys_tty=self.fake.sys_tty,
                    dev_dir=self.fake.dev, udev_rule=self.rule, throttled=lambda: self.throttled,
                    scan_busy=lambda: self.scan, on_flashed=self.flashed.append)
        args.update(kw)
        return fu.FirmwareUpdate(lambda: self.mapper, FakeCheck(self.pkg), **args)

    def run_update(self, u, target=None):
        res = u.start(target)
        self.assertTrue(res['ok'], res)
        u._thread.join(10)
        return u.status()

    # ── the image ───────────────────────────────────────────────────────

    def test_check_uf2(self):
        self.assertEqual(fu.check_uf2(make_uf2(5)), 5)
        for bad in (make_uf2(5, skip=2), make_uf2(5, family=0xE48BFF56), b'x' * 512, make_uf2(5)[:-1]):
            with self.assertRaises(ValueError):
                fu.check_uf2(bad)

    # ── before anything happens ─────────────────────────────────────────

    def test_refuses(self):
        cases = [
            (lambda: setattr(self.mapper, 'connection_type', 'tcp'), 'over the network'),
            (lambda: self.mapper.tracker_info.update(firmware=NEW), 'already runs'),
            (lambda: os.remove(self.rule), 'udev rule'),
            (lambda: setattr(self, 'throttled', 0x50005), 'under-voltage'),
            (lambda: setattr(self, 'scan', True), 'preset scan'),
            (lambda: self.pkg.update(digest=None), 'no checksum'),
            (lambda: self.pkg.update(url='https://example.com/x.zip'), 'release page'),
            (lambda: self.pkg.update(arch='esp32-s3'), 'over TCP'),
            (lambda: self.pkg.update(arch='rp2040'), 'nRF52 and ESP32'),
        ]
        for change, words in cases:
            self.setUp()
            change()
            res = self.make().start()
            self.assertFalse(res['ok'])
            self.assertIn(words, res['error'])
            self.assertEqual(self.fake.calls, [])
            self.assertEqual(self.downloads, [])
            self.tearDown()

    def test_board_choice(self):
        self.pkg['targets'].append({'target': TARGET + '_eink', 'name': 'Seeed Wio Tracker L1 E-Ink'})
        u = self.make()
        opts = u.options()
        self.assertTrue(opts['needs_choice'])
        self.assertFalse(u.start()['ok'])
        self.assertFalse(u.start('rak4631')['ok'])
        self.si.iface.myInfo.pio_env = TARGET      # the radio says which build it runs
        opts = u.options()
        self.assertTrue(opts['ok'], opts)
        self.assertEqual(opts['target'], TARGET)
        self.assertTrue([t for t in opts['targets'] if t['target'] == TARGET][0]['current'])

    # ── the whole update ────────────────────────────────────────────────

    def test_update(self):
        u = self.make()
        st = self.run_update(u)
        self.assertEqual(st['status'], 'done', st)
        self.assertEqual(self.flashed, [NEW])
        data = self.fake.written()
        off = fu.WRITE_OFFSET_BLOCKS * 512
        self.assertEqual(data[off:off + len(self.image)], self.image)
        self.assertEqual(data[:512], b'\0' * 512)                  # the boot sector is left alone
        self.assertTrue(self.si.disconnected)
        self.assertFalse(self.mapper._port_hold.is_set())
        self.assertFalse(self.mapper._force_reconnect)     # the listener reconnects by itself
        self.assertEqual([c[0] for c in self.fake.calls],
                         ['--export-config', '--enter-dfu', '--device-metadata', '--export-config'])
        self.assertEqual(st['config_changes'], 2)
        backup = st['backup_file']
        self.assertEqual(stat.S_IMODE(os.stat(backup).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(backup)).st_mode), 0o700)
        left = os.listdir(os.path.join(self.tmp, 'work'))
        self.assertFalse([f for f in left if f.endswith(('.zip', '.uf2', '.part'))], left)

    def test_bad_download_touches_nothing(self):
        u = self.make(payload=self.zip[:-10] + b'0123456789')
        st = self.run_update(u)
        self.assertEqual(st['status'], 'failed')
        self.assertIn('checksum', st['error'])
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.mapper._port_hold.is_set())
        self.assertEqual(self.flashed, [])

    def test_missing_board_file(self):
        self.zip = make_zip({f'firmware-{TARGET}_eink-{NEW}.uf2': make_uf2(3)})
        self.pkg.update(size=len(self.zip), digest='sha256:' + hashlib.sha256(self.zip).hexdigest())
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        self.assertIn('has no', st['error'])
        self.assertEqual(self.fake.calls, [])

    def test_other_radios_drive_is_not_written(self):
        self.fake.disk_serial = 'FFFFFFFFFFFFFFFF'
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        self.assertIn('not this radio', st['error'])
        self.assertEqual(self.fake.written(), b'\0' * 512)
        self.assertFalse(self.mapper._port_hold.is_set())
        self.assertTrue(st['hint'])

    def test_wrong_version_after(self):
        self.fake.report = OLD
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        self.assertIn('reports', st['error'])
        self.assertEqual(self.flashed, [])

    def test_resume_in_bootloader(self):
        u = self.make()
        # A run cut short right after the radio entered its bootloader.
        u._state = {'id': 'x', 'status': 'dfu', 'from': OLD, 'to': NEW, 'target': TARGET,
                    'port': self.fake.port, 'usb_serial': SERIAL, 'log': []}
        os.makedirs(u._dir, exist_ok=True)
        path = os.path.join(u._dir, f'firmware-{TARGET}-{NEW}.uf2')
        with open(path, 'wb') as f:
            f.write(self.image)
        u._state['uf2'] = path
        u._save()
        os.remove(self.fake.port)
        self.fake.in_bootloader = True
        self.fake.add_disk()
        u2 = self.make()
        self.assertTrue(u2.active)
        u2.resume()
        u2._thread.join(10)
        st = u2.status()
        self.assertEqual(st['status'], 'done', st)
        self.assertEqual(self.flashed, [NEW])
        off = fu.WRITE_OFFSET_BLOCKS * 512
        self.assertEqual(self.fake.written()[off:off + len(self.image)], self.image)

    def test_failed_write_is_finished_after_restart(self):
        # The drive appears before udev hands it over: the first write is refused.
        real_open = fu.os.open
        refused = []

        def no_access(path, *a, **kw):
            if path.endswith('/sda') and not refused:
                refused.append(path)
                raise PermissionError('denied')
            return real_open(path, *a, **kw)
        fu.os.open = no_access
        try:
            st = self.run_update(self.make())
        finally:
            fu.os.open = real_open
        self.assertEqual(st['status'], 'failed')
        self.assertIn('udev', st['error'])
        self.assertEqual(self.flashed, [])
        u2 = self.make()                            # MeshPulse restarts, the radio still in its bootloader
        u2.resume()
        u2._thread.join(10)
        st = u2.status()
        self.assertEqual(st['status'], 'done', st)
        self.assertEqual(self.flashed, [NEW])

    def test_failed_before_bootloader_is_left_alone(self):
        self.fake.disk_serial = 'FFFFFFFFFFFFFFFF'
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        u2 = self.make()
        u2.resume()                                  # 'dfu' failure, but no drive of this radio: nothing to do
        if u2._thread:
            u2._thread.join(10)
        self.assertEqual(u2.status()['status'], 'failed')
        self.assertEqual(self.fake.written(), b'\0' * 512)

    def test_resume_before_radio(self):
        u = self.make()
        u._state = {'id': 'x', 'status': 'downloading', 'log': []}
        u._save()
        u2 = self.make()
        u2.resume()
        self.assertEqual(u2.status()['status'], 'failed')
        self.assertFalse(u2.active)



HOST = '192.168.1.200'
TARGET_ESP = 'heltec-v3'
ZIP_ESP = f'firmware-esp32s3-{NEW}.zip'


def make_esp(size=4096, chip=9):
    head = bytes([fu.ESP_IMAGE_MAGIC, 7, 2, 0x3f]) + b'\0' * 8 + chip.to_bytes(2, 'little')
    return head + bytes(range(256)) * ((size - len(head)) // 256 + 1)


class FakeProc:
    def __init__(self, out, rc):
        self.stdout = io.BytesIO(out)
        self.rc = rc

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        pass


class FakeTCP:
    def __init__(self):
        self.interface = types.SimpleNamespace(myInfo=types.SimpleNamespace(pio_env=TARGET_ESP))
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True


class WifiUpdateTest(unittest.TestCase):
    """An ESP32 radio on TCP: the CLI and --ota-update are faked."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.image = make_esp()
        self.zip = make_zip({f'firmware-{TARGET_ESP}-{NEW}.bin': self.image,
                             f'firmware-{TARGET_ESP}-{NEW}.factory.bin': make_esp(8192),
                             f'mt-esp32s3-ota.bin': make_esp(1024)})
        self.pkg = {'version': NEW, 'arch': 'esp32-s3', 'zip': ZIP_ESP,
                    'url': fu.DOWNLOAD_PREFIX + f'v{NEW}/{ZIP_ESP}', 'size': len(self.zip),
                    'digest': 'sha256:' + hashlib.sha256(self.zip).hexdigest(),
                    'targets': [{'target': TARGET_ESP, 'name': 'Heltec V3'}]}
        self.tcp = FakeTCP()
        self.mapper = types.SimpleNamespace(
            connection_type='tcp', host=HOST, port=None, meshtastic_cmd='meshtastic',
            tracker_info={'hw_model': 'HELTEC_V3', 'firmware': '2.7.21.abcdef0'},
            _port_hold=threading.Event(), _tcp_iface=self.tcp, _serial_iface=None,
            _force_reconnect=False, _last_radio_packet_time=0)
        self.calls, self.popens, self.flashed = [], [], []
        self.version = NEW
        self.ota_out = b'[  0.0%] Sent 1024 of 4096 bytes...\r[ 50.0%] Sent 2048 of 4096 bytes...\r' \
                       b'[100.0%] Sent 4096 of 4096 bytes...\nINFO OTA update completed successfully!\n'
        self.ota_rc = 0
        self.hang = set()
        self.ota_ok = True
        self.port_checks = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, cmd, **kw):
        self.calls.append(cmd[1:])
        arg = cmd[3]
        if arg in self.hang:
            self.hang.discard(arg)
            raise fu.subprocess.TimeoutExpired(cmd, kw.get('timeout'))
        if arg == '--export-config':
            out = 'owner: max0\nconfig:\n  lora:\n    region: EU_868\n'
        elif arg == '--device-metadata':
            out = f'firmware_version: {self.version}\nhw_model: HELTEC_V3\n'
        else:
            out = ''
        return types.SimpleNamespace(returncode=0, stdout=out, stderr='')

    def popen(self, cmd, **kw):
        self.popens.append(cmd)
        return FakeProc(self.ota_out, self.ota_rc)

    def port_open(self, host, port):
        self.port_checks += 1
        return self.port_checks > 1                 # down while the radio restarts, then back

    def make(self):
        return fu.FirmwareUpdate(
            lambda: self.mapper, types.SimpleNamespace(package=lambda hw: self.pkg if hw == 'HELTEC_V3' else None),
            work_dir=os.path.join(self.tmp, 'work'), runner=self.run_cli, sleep=lambda s: None, opener=lambda url: io.BytesIO(self.zip),
            udev_rule=os.path.join(self.tmp, 'no-rule'), throttled=lambda: 0x1,
            on_flashed=self.flashed.append, popen=self.popen, ota_ok=lambda: self.ota_ok,
            port_open=self.port_open)

    def run_update(self, u):
        res = u.start()
        self.assertTrue(res['ok'], res)
        u._thread.join(10)
        return u.status()

    def test_check_esp_image(self):
        self.assertEqual(fu.check_esp_image(make_esp(), 'esp32-s3'), len(make_esp()))
        for data, arch in ((make_esp(chip=0), 'esp32-s3'), (b'\x00' * 64, 'esp32-s3'),
                           (make_esp(), 'esp32-h2'), (b'', 'esp32-s3')):
            with self.assertRaises(ValueError):
                fu.check_esp_image(data, arch)

    def test_split_host(self):
        self.assertEqual(fu.split_host('192.168.1.200'), ('192.168.1.200', 4403))
        self.assertEqual(fu.split_host('10.0.0.5:4404'), ('10.0.0.5', 4404))

    def test_wifi_update(self):
        # No udev rule and a Pi under-voltage: neither matters over Wi-Fi.
        u = self.make()
        opts = u.options()
        self.assertTrue(opts['ok'], opts)
        self.assertEqual(opts['path'], 'wifi')
        st = self.run_update(u)
        self.assertEqual(st['status'], 'done', st)
        self.assertEqual(st['path'], 'wifi')
        self.assertEqual(self.flashed, [NEW])
        self.assertTrue(self.tcp.disconnected)
        self.assertIsNone(self.mapper._tcp_iface)
        self.assertFalse(self.mapper._port_hold.is_set())
        self.assertFalse(self.mapper._force_reconnect)     # the listener reconnects by itself
        cmd = self.popens[0]
        self.assertEqual(cmd[1:3], ['--host', HOST])
        self.assertEqual(cmd[3], '--ota-update')
        self.assertTrue(cmd[4].endswith(f'firmware-{TARGET_ESP}-{NEW}.bin'))
        self.assertEqual([c[2] for c in self.calls], ['--export-config', '--device-metadata', '--export-config'])
        self.assertTrue(all(c[:2] == ['--host', HOST] for c in self.calls))
        self.assertEqual(st['config_changes'], 0)
        left = os.listdir(os.path.join(self.tmp, 'work'))
        self.assertFalse([f for f in left if f.endswith(('.zip', '.bin', '.part'))], left)

    def test_wifi_refuses(self):
        cases = [
            (lambda: self.mapper.tracker_info.update(firmware='2.7.15.567b8ea'), '2.7.18'),
            (lambda: setattr(self, 'ota_ok', False), 'too old'),
            (lambda: setattr(self.mapper, 'connection_type', 'serial'), 'over TCP'),
            (lambda: setattr(self.mapper, 'host', ''), 'address'),
        ]
        for change, words in cases:
            self.setUp()
            change()
            res = self.make().start()
            self.assertFalse(res['ok'])
            self.assertIn(words, res['error'])
            self.assertEqual(self.calls + self.popens, [])
            self.tearDown()

    def test_wrong_chip_is_not_sent(self):
        self.zip = make_zip({f'firmware-{TARGET_ESP}-{NEW}.bin': make_esp(chip=0)})
        self.pkg.update(size=len(self.zip), digest='sha256:' + hashlib.sha256(self.zip).hexdigest())
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        self.assertIn('another chip', st['error'])
        self.assertEqual(self.calls + self.popens, [])
        self.assertFalse(self.tcp.disconnected)

    def test_ota_failure(self):
        self.ota_out = b'[ 10.0%] Sent 410 of 4096 bytes...\nError: connection reset by peer\n'
        self.ota_rc = 1
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'failed')
        self.assertIn('connection reset', st['error'])
        self.assertIn('web flasher', st['hint'])
        self.assertFalse(self.mapper._port_hold.is_set())
        self.assertEqual(self.flashed, [])

    def test_hanging_cli_is_retried(self):
        self.hang = {'--export-config', '--device-metadata'}
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'done', st)
        self.assertTrue(any('did not answer' in l for l in st['log']))

    def test_gap_between_connections(self):
        # Every connection to the ESP32 waits for the last one to settle.
        events = []
        cli, popen = self.run_cli, self.popen
        self.run_cli = lambda cmd, **kw: (events.append('cli'), cli(cmd, **kw))[1]
        self.popen = lambda cmd, **kw: (events.append('ota'), popen(cmd, **kw))[1]
        u = self.make()
        u._sleep = lambda s: events.append(round(s))
        st = self.run_update(u)
        self.assertEqual(st['status'], 'done', st)
        for i, e in enumerate(events):
            if e in ('cli', 'ota'):
                self.assertGreaterEqual(events[i - 1], 8, events)

    def test_version_from_info_when_metadata_is_silent(self):
        cli = self.run_cli

        def no_metadata(cmd, **kw):
            if cmd[3] == '--device-metadata':
                self.calls.append(cmd[1:])
                return types.SimpleNamespace(returncode=-1, stdout='', stderr='timed out')
            if cmd[3] == '--info':
                self.calls.append(cmd[1:])
                return types.SimpleNamespace(returncode=0, stderr='',
                                             stdout=f'Metadata: {{"firmwareVersion": "{NEW}", "hwModel": "HELTEC_V3"}}')
            return cli(cmd, **kw)
        self.run_cli = no_metadata
        st = self.run_update(self.make())
        self.assertEqual(st['status'], 'done', st)
        self.assertIn(['--host', HOST, '--info'], self.calls)

    def test_restart_during_wifi_update_is_reported(self):
        u = self.make()
        u._state = {'id': 'x', 'status': 'uploading', 'path': 'wifi', 'host': HOST, 'log': []}
        u._save()
        u2 = self.make()
        u2.resume()
        st = u2.status()
        self.assertEqual(st['status'], 'failed')
        self.assertIn('web flasher', st['hint'])
        self.assertEqual(self.popens, [])


if __name__ == '__main__':
    unittest.main()
