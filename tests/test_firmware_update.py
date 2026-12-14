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
            (lambda: self.pkg.update(arch='esp32-s3'), 'Only nRF52'),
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
        self.assertTrue(self.mapper._force_reconnect)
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


if __name__ == '__main__':
    unittest.main()
