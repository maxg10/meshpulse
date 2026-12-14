"""Firmware update for nRF52 radios connected over USB.

backend/firmware_check.py knows when newer stable firmware exists. This puts
it on the radio, the way the Meshtastic docs describe for nRF52 boards, with
nothing for the user to do but press a button:

1. Download the release package from GitHub and check it against the SHA-256
   GitHub publishes for it. Take the one .uf2 file for this exact board out
   of it and check that it is a complete UF2 image for an nRF52840.
2. Take the serial port from the listener, save the radio's settings with
   meshtastic --export-config, and tell the radio to start its bootloader
   (meshtastic --enter-dfu). The bootloader shows up as a small USB drive.
3. Write the image straight to that drive, without mounting it: the UF2
   bootloader takes any 512-byte block that carries the UF2 marks and flashes
   it, wherever on the drive it lands. A udev rule from install.sh gives the
   MeshPulse user write access to UF2 bootloader drives and nothing else, so
   no sudo is needed while MeshPulse runs.
4. The radio restarts on the new firmware by itself. Check the version it
   reports, compare its settings with the saved ones, give the port back.

Nothing reaches the radio before the package checked out. Up to the write
the radio keeps its old firmware: a failure before it leaves the radio as it
was (in the bootloader at worst, where one press of reset starts the old
firmware again). A MeshPulse that restarts with the radio waiting in its
bootloader writes the same checked image again.

Files go to ~/.local/share/meshpulse/firmware, outside the web root: the
saved settings hold the channel keys.
"""

import glob
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.request
import zipfile

from firmware_check import parse_version

ACTIVE = ('downloading', 'preparing', 'backup', 'dfu', 'writing', 'rebooting', 'verifying')
# From 'dfu' on the radio may sit in its bootloader: a restart has to finish the job.
RADIO_STAGES = ('dfu', 'writing', 'rebooting', 'verifying')

UF2_MAGIC0, UF2_MAGIC1, UF2_MAGIC_END = 0x0A324655, 0x9E5D5157, 0x0AB16F30
UF2_FLAG_FAMILY = 0x2000
FAMILY_NRF52840 = 0xADA52840
UF2_MAX_BYTES = 4 * 1024 * 1024
WRITE_OFFSET_BLOCKS = 2048        # 1 MiB in: past the drive's boot sector and FAT tables
WRITE_CHUNK = 64 * 1024

DOWNLOAD_PREFIX = 'https://github.com/meshtastic/firmware/releases/download/'
DOWNLOAD_TIMEOUT_S = 60
CLI_TIMEOUT_S = 90
DFU_WAIT_S = 60
DFU_RETRY_AT_S = 20               # the radio sometimes needs to be asked twice
REBOOT_WAIT_S = 120
SETTLE_S = 8                      # after the port is back, before asking the radio anything
VERIFY_TRIES = 3
RESUME_WAIT_S = 30
ACCESS_WAIT_S = 10                # udev hands the new drive to the MeshPulse user a moment after it appears
STATUS_EVERY_S = 1

UDEV_RULE = '/etc/udev/rules.d/60-meshpulse-uf2.rules'
SYS_BLOCK = '/sys/block'
# Lines of an exported config that hold keys: never compared out loud.
SECRET_LINE = re.compile(r'psk|key|url|password', re.I)


def _now():
    return int(time.time())


def default_work_dir():
    return os.path.join(os.path.expanduser('~'), '.local', 'share', 'meshpulse', 'firmware')


def check_uf2(data, family=FAMILY_NRF52840):
    """A complete UF2 image for this chip family: every block well formed and
    numbered, nothing missing. Returns the block count; raises ValueError."""
    if not data or len(data) % 512 or len(data) > UF2_MAX_BYTES:
        raise ValueError('not a UF2 image (size)')
    n = len(data) // 512
    for i in range(n):
        b = data[i * 512:(i + 1) * 512]
        m0, m1, flags, _addr, size, blockno, numblocks, fam = struct.unpack('<8I', b[:32])
        end, = struct.unpack('<I', b[508:])
        if (m0, m1, end) != (UF2_MAGIC0, UF2_MAGIC1, UF2_MAGIC_END):
            raise ValueError(f'not a UF2 image (block {i})')
        if blockno != i or numblocks != n or size > 476:
            raise ValueError(f'incomplete UF2 image (block {i} says {blockno}/{numblocks})')
        if not flags & UF2_FLAG_FAMILY or fam != family:
            raise ValueError(f'UF2 image for another chip (family {fam:#x})')
    return n


def read_throttled():
    """Raspberry Pi power state from vcgencmd, or None off a Pi."""
    try:
        r = subprocess.run(['vcgencmd', 'get_throttled'], capture_output=True, text=True, timeout=5)
        m = re.search(r'throttled=(0x[0-9a-fA-F]+)', r.stdout)
        return int(m.group(1), 16) if m else None
    except Exception:
        return None


def _usb_serial(sys_path):
    """Serial number of the USB device a /sys entry belongs to, or None."""
    try:
        p = os.path.realpath(sys_path)
    except OSError:
        return None
    while p and p != '/':
        if os.path.isfile(os.path.join(p, 'idVendor')) and os.path.isfile(os.path.join(p, 'serial')):
            try:
                with open(os.path.join(p, 'serial')) as f:
                    return f.read().strip() or None
            except OSError:
                return None
        p = os.path.dirname(p)
    return None


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


class FirmwareUpdate:
    """One update at a time, in a background thread.

    mapper_getter returns the current mapper. check is the FirmwareCheck.
    broadcast(dict) reaches every browser. scan_busy() is True during a preset
    scan. on_flashed(version) runs once the radio reports its new firmware.
    """

    def __init__(self, mapper_getter, check, work_dir=None, broadcast=None, scan_busy=None,
                 on_flashed=None, runner=subprocess.run, sleep=time.sleep, opener=None,
                 sys_block=SYS_BLOCK, udev_rule=UDEV_RULE, throttled=read_throttled,
                 sys_tty='/sys/class/tty', dev_dir='/dev'):
        self._mapper = mapper_getter
        self._check = check
        self._dir = work_dir or default_work_dir()
        self._broadcast = broadcast or (lambda msg: None)
        self._scan_busy = scan_busy or (lambda: False)
        self._on_flashed = on_flashed or (lambda version: None)
        self._run_cmd = runner
        self._sleep = sleep
        self._open = opener or (lambda url: urllib.request.urlopen(
            urllib.request.Request(url, headers={'User-Agent': 'MeshPulse firmware update'}),
            timeout=DOWNLOAD_TIMEOUT_S))
        self._sys_block = sys_block
        self._sys_tty = sys_tty
        self._dev_dir = dev_dir
        self._udev_rule = udev_rule
        self._throttled = throttled
        self._lock = threading.RLock()
        self._thread = None
        self._last_push = 0.0
        self._held = None
        self._state = self._load() or {}

    # ── state on disk ───────────────────────────────────────────────────

    @property
    def _state_path(self):
        return os.path.join(self._dir, 'firmware_update.json')

    def _ensure_dir(self, sub=None):
        d = os.path.join(self._dir, sub) if sub else self._dir
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        return d

    def _load(self):
        try:
            with open(self._state_path) as f:
                s = json.load(f)
            return s if isinstance(s, dict) else None
        except (OSError, ValueError):
            return None

    def _save(self):
        with self._lock:
            data = json.dumps(self._state, ensure_ascii=False)
        try:
            self._ensure_dir()
            tmp = self._state_path + '.tmp'
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._state_path)
        except OSError as e:
            print(f"[FWUPDATE] Could not save state: {e}")

    def _set(self, push=True, **kw):
        with self._lock:
            self._state.update(kw)
        self._save()
        if push:
            self._push(force=True)

    def _log(self, msg):
        print(f"[FWUPDATE] {msg}")
        with self._lock:
            log = self._state.setdefault('log', [])
            log.append([_now(), msg])
            del log[:-40]

    def _push(self, force=False):
        if not force and time.time() - self._last_push < STATUS_EVERY_S:
            return
        self._last_push = time.time()
        try:
            self._broadcast({'type': 'firmware_update_status', **self.status()})
        except Exception as e:
            print(f"[FWUPDATE] Status broadcast failed: {e}")

    # ── what the rest of the core asks ──────────────────────────────────

    @property
    def active(self):
        """True while the update owns the radio, or is about to."""
        return self._state.get('status') in ACTIVE

    def status(self):
        with self._lock:
            s = dict(self._state)
        out = {k: s.get(k) for k in ('id', 'status', 'from', 'to', 'target', 'board', 'started', 'ended',
                                      'error', 'hint', 'progress', 'config_changes', 'backup_file')}
        out['active'] = self.active
        out['now'] = _now()
        out['log'] = [m for _, m in (s.get('log') or [])][-12:]
        return out

    def options(self):
        """What the browser needs for the update dialog."""
        m = self._mapper()
        problem, ctx = self._preflight(m, None)
        out = {'ok': problem is None, 'problem': problem, 'needs_choice': False}
        if ctx:
            out.update({'current': ctx.get('current'), 'latest': ctx['pkg']['version'],
                        'size': ctx['pkg'].get('size'), 'targets': ctx['targets'],
                        'target': ctx.get('target'), 'needs_choice': ctx.get('target') is None})
        return out

    # ── checks before anything happens ──────────────────────────────────

    @staticmethod
    def _iface(m):
        try:
            si = getattr(m, '_serial_iface', None)
            return si.iface if si is not None else None
        except Exception:
            return None

    def _port(self, m):
        port = getattr(m, 'port', None)
        if not port:
            port = getattr(self._iface(m), 'devPath', None)
        return port

    def _pio_env(self, m):
        try:
            return getattr(self._iface(m).myInfo, 'pio_env', None) or None
        except Exception:
            return None

    def _preflight(self, m, target):
        """(problem, ctx). ctx is filled as far as the checks got, for the dialog."""
        if self.active:
            return 'A firmware update is already running.', None
        if m is None:
            return 'The radio is not connected.', None
        if getattr(m, 'connection_type', None) != 'serial':
            return 'nRF52 radios are updated over USB; this one is connected over the network.', None
        ti = getattr(m, 'tracker_info', None) or {}
        current = ti.get('firmware')
        pkg = self._check.package(ti.get('hw_model')) if self._check is not None else None
        if pkg is None:
            return 'There is no firmware package for this radio in the newest stable release (yet).', None
        targets = [dict(t) for t in pkg.get('targets') or []]
        pio = self._pio_env(m)
        for t in targets:
            t['current'] = (t['target'] == pio)
        ctx = {'pkg': pkg, 'current': current, 'targets': targets, 'pio_env': pio}
        if target:
            ctx['target'] = target if any(t['target'] == target for t in targets) else None
            if ctx['target'] is None:
                return 'That board is not one this firmware package is for.', ctx
        elif pio and any(t['target'] == pio for t in targets):
            ctx['target'] = pio
        elif len(targets) == 1:
            ctx['target'] = targets[0]['target']
        else:
            ctx['target'] = None
        if pkg.get('arch') != 'nrf52840':
            return 'Only nRF52 radios can be updated from MeshPulse for now.', ctx
        cur_v, new_v = parse_version(current), parse_version(pkg['version'])
        if cur_v is None:
            return 'The radio has not told MeshPulse its firmware version.', ctx
        if new_v is None or new_v <= cur_v:
            return f'The radio already runs {current}.', ctx
        if not str(pkg.get('url') or '').startswith(DOWNLOAD_PREFIX):
            return 'The package is not on the Meshtastic release page.', ctx
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', str(pkg.get('digest') or '')):
            return 'GitHub publishes no checksum for this package, so it cannot be checked.', ctx
        if self._scan_busy():
            return 'A preset scan is running. Update once it is done.', ctx
        port = self._port(m)
        if not port or not os.path.exists(port):
            return 'The serial port of the radio is not known.', ctx
        ctx['port'] = port
        if not os.path.exists(self._udev_rule):
            return ('MeshPulse cannot write to the radio\'s bootloader drive on this system yet. '
                    'Run update.sh (or install.sh) once: it adds a udev rule for it. '
                    'This does not work from the Docker image.'), ctx
        th = self._throttled()
        if th is not None and th & 0x1:
            return ('The Raspberry Pi reports under-voltage right now. Fix the power supply first: '
                    'a power dip while writing could stop the update half way.'), ctx
        try:
            free = shutil.disk_usage(self._ensure_dir()).free
        except OSError:
            free = 0
        if free < int(pkg.get('size') or 0) + 50 * 1024 * 1024:
            return 'Not enough free disk space for the firmware package.', ctx
        if ctx['target'] is None:
            return 'Choose which board this is.', ctx
        return None, ctx

    # ── control ─────────────────────────────────────────────────────────

    def start(self, target=None):
        with self._lock:
            m = self._mapper()
            problem, ctx = self._preflight(m, target)
            if problem:
                return {'ok': False, 'error': problem, 'needs_choice': bool(ctx and ctx.get('target') is None)}
            pkg = ctx['pkg']
            name = next((t['name'] for t in ctx['targets'] if t['target'] == ctx['target']), ctx['target'])
            self._state = {
                'id': time.strftime('%Y%m%d-%H%M%S'), 'status': 'downloading', 'from': ctx['current'],
                'to': pkg['version'], 'target': ctx['target'], 'board': name,
                'hw_model': (m.tracker_info or {}).get('hw_model'), 'port': ctx['port'],
                'usb_serial': None, 'started': _now(), 'ended': None, 'error': None, 'hint': None,
                'progress': 0, 'config_changes': None, 'backup_file': None, 'uf2': None, 'log': [],
            }
            self._log(f"Updating {name} from {ctx['current']} to {pkg['version']}")
            self._save()
            self._thread = threading.Thread(target=self._run, args=(pkg,), name='firmware-update', daemon=True)
            self._thread.start()
            self._push(force=True)
            return {'ok': True, 'id': self._state['id']}

    def _run(self, pkg):
        try:
            data = self._fetch_image(pkg)
            self._hold()
            try:
                self._backup()
                self._enter_bootloader()
                self._write_image(data)
                self._finish()
            finally:
                self._release()
        except Exception as e:
            self._fail(str(e))

    def _fail(self, error):
        stage = self._state.get('status')
        hint = None
        if stage in ('dfu', 'writing', 'rebooting'):
            hint = ('If the radio does not start again, it waits in its bootloader: a drive appears when it is '
                    'plugged in. Restart MeshPulse with the radio connected and it writes the firmware again, '
                    'or press reset once to start the old firmware (only before a write began).')
        elif stage == 'verifying':
            hint = 'The radio was written; it did not answer as expected afterwards. Check it in a minute.'
        self._log(f"Failed while {stage}: {error}")
        self._set(status='failed', failed_stage=stage, error=error, hint=hint, ended=_now())

    # ── 1. the image ────────────────────────────────────────────────────

    def _fetch_image(self, pkg):
        d = self._ensure_dir()
        zpath = os.path.join(d, pkg['zip'])
        want = pkg['digest'].split(':', 1)[1]
        if not (os.path.exists(zpath) and self._sha256(zpath) == want):
            self._download(pkg['url'], zpath, int(pkg.get('size') or 0), want)
        else:
            self._log('Package already downloaded and checked')
        self._set(status='preparing', progress=None)
        member = f"firmware-{self._state['target']}-{pkg['version']}.uf2"
        with zipfile.ZipFile(zpath) as z:
            names = z.namelist()
            if member not in names:
                raise RuntimeError(f'the package has no {member}')
            info = z.getinfo(member)
            if info.file_size > UF2_MAX_BYTES:
                raise RuntimeError(f'{member} is too big for a UF2 image')
            data = z.read(member)
        blocks = check_uf2(data)
        upath = os.path.join(d, member)
        fd = os.open(upath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        try:
            os.remove(zpath)                       # 30 to 40 MB; the image is all that is needed now
        except OSError:
            pass
        self._log(f'{member}: {blocks} blocks, checked')
        self._set(uf2=upath)
        return data

    @staticmethod
    def _sha256(path):
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                h.update(chunk)
        return h.hexdigest()

    def _download(self, url, path, size, want):
        self._log(f'Downloading {os.path.basename(path)}')
        part = path + '.part'
        h = hashlib.sha256()
        got = 0
        limit = (size or 64 * 1024 * 1024) + 1024 * 1024
        with self._open(url) as r:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > limit:
                        raise RuntimeError('the download is bigger than GitHub says the package is')
                    h.update(chunk)
                    f.write(chunk)
                    if size:
                        with self._lock:
                            self._state['progress'] = min(100, got * 100 // size)
                        self._push()
        if h.hexdigest() != want:
            os.remove(part)
            raise RuntimeError('the download does not match the checksum GitHub publishes')
        os.replace(part, path)
        self._log(f'Downloaded {got // 1024} KB, checksum matches')

    # ── 2. the radio ────────────────────────────────────────────────────

    def _cli(self, *args, timeout=CLI_TIMEOUT_S):
        m = self._mapper()
        cmd = [getattr(m, 'meshtastic_cmd', None) or 'meshtastic', '--port', self._state['port'], *args]
        return self._run_cmd(cmd, capture_output=True, text=True, timeout=timeout)

    def _hold(self):
        """Take the serial port from the listener, as preset_scan.py does for the CLI."""
        m = self._mapper()
        hold = getattr(m, '_port_hold', None)
        if hold is not None:
            hold.set()
        self._held = m
        si = getattr(m, '_serial_iface', None)
        if si is not None:
            try:
                si.disconnect()
            except Exception as e:
                print(f"[FWUPDATE] Disconnecting the listener: {e}")
            m._serial_iface = None
            self._sleep(2)

    def _release(self):
        m = self._held
        self._held = None
        if m is None:
            return
        hold = getattr(m, '_port_hold', None)
        if hold is not None:
            hold.clear()
        m._force_reconnect = True
        m._last_radio_packet_time = time.time()     # the watchdog starts counting afresh

    def _backup(self):
        self._set(status='backup')
        d = self._ensure_dir('backups')
        name = f"{self._state.get('hw_model') or 'radio'}-{self._state['from']}-{self._state['id']}.yaml"
        r = self._cli('--export-config')
        text = r.stdout or ''
        if r.returncode != 0 or 'config:' not in text:
            raise RuntimeError('could not save the radio settings first: ' + (r.stderr or text).strip()[-200:])
        path = os.path.join(d, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        self._log(f'Settings saved to {path}')
        self._set(backup_file=path, push=False)

    def _uf2_disks(self):
        """{'/dev/sdX': usb serial} for every UF2 bootloader drive present."""
        out = {}
        for d in glob.glob(os.path.join(self._sys_block, 'sd*')):
            if 'UF2' not in _read(os.path.join(d, 'device', 'model')):
                continue
            out[os.path.join(self._dev_dir, os.path.basename(d))] = _usb_serial(os.path.join(d, 'device'))
        return out

    def _port_serial(self, port):
        try:
            tty = os.path.basename(os.path.realpath(port))
        except OSError:
            return None
        return _usb_serial(os.path.join(self._sys_tty, tty, 'device'))

    def _enter_bootloader(self):
        self._set(status='dfu')
        port = self._state['port']
        serial = self._port_serial(port)
        self._set(usb_serial=serial, push=False)
        before = set(self._uf2_disks())
        self._log('Starting the radio\'s bootloader')
        r = self._cli('--enter-dfu', timeout=60)
        if r.returncode != 0:
            self._log(f'meshtastic --enter-dfu: {(r.stderr or r.stdout or "").strip()[-200:]}')
        start = time.time()
        retried = False
        while time.time() - start < DFU_WAIT_S:
            new = {dev: s for dev, s in self._uf2_disks().items() if dev not in before}
            if new:
                break
            if not retried and time.time() - start >= DFU_RETRY_AT_S and os.path.exists(port):
                retried = True
                self._log('No bootloader drive yet, asking again')
                self._cli('--enter-dfu', timeout=60)
            self._sleep(1)
        else:
            raise RuntimeError('the bootloader drive did not appear')
        dev = self._pick_disk(new, serial)
        self._set(disk=dev, push=False)
        self._log(f'Bootloader drive {dev}')

    @staticmethod
    def _pick_disk(new, serial):
        if serial:
            mine = [dev for dev, s in new.items() if s == serial]
            if len(mine) == 1:
                return mine[0]
            raise RuntimeError('the bootloader drive that appeared is not this radio\'s')
        if len(new) == 1:
            return next(iter(new))
        raise RuntimeError('more than one bootloader drive appeared; unplug the other device')

    def _write_image(self, data):
        dev = self._state['disk']
        self._set(status='writing', progress=0)
        sectors = _read(os.path.join(self._sys_block, os.path.basename(dev), 'size'))
        if sectors.isdigit() and (int(sectors) - WRITE_OFFSET_BLOCKS) * 512 < len(data):
            raise RuntimeError('the bootloader drive is too small for the image')
        # Whole 4 KB pages: the kernel then never reads the drive back to fill one.
        buf = data + b'\0' * ((-len(data)) % 4096)
        waited = 0.0
        while not os.access(dev, os.W_OK) and waited < ACCESS_WAIT_S:
            self._sleep(0.5)
            waited += 0.5
        t0 = time.time()
        try:
            fd = os.open(dev, os.O_WRONLY | os.O_SYNC)
        except PermissionError:
            raise RuntimeError('MeshPulse may not write to the bootloader drive (udev rule missing?)')
        written = 0
        try:
            os.lseek(fd, WRITE_OFFSET_BLOCKS * 512, os.SEEK_SET)
            while written < len(buf):
                written += os.write(fd, buf[written:written + WRITE_CHUNK])
                with self._lock:
                    self._state['progress'] = min(100, written * 100 // len(buf))
                self._push()
            os.fsync(fd)
        except OSError as e:
            # The bootloader restarts the radio as soon as the last block is in:
            # the drive can vanish under the final sync.
            if written < len(data):
                raise RuntimeError(f'writing stopped at {written * 100 // len(buf)}%: {e}')
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        self._log(f'Wrote {len(data) // 512} blocks in {time.time() - t0:.0f} s')
        self._set(progress=100)

    def _finish(self):
        self._set(status='rebooting', progress=None)
        port, dev = self._state['port'], self._state.get('disk')
        start = time.time()
        while time.time() - start < REBOOT_WAIT_S:
            if dev not in self._uf2_disks() and os.path.exists(port):
                break
            self._sleep(1)
        else:
            raise RuntimeError('the radio did not come back after the write')
        self._sleep(SETTLE_S)
        self._set(status='verifying')
        version = None
        for attempt in range(VERIFY_TRIES):
            r = self._cli('--device-metadata')
            m = re.search(r'firmware_version:\s*"?([0-9][\w.\-]*)', r.stdout or '')
            if m:
                version = m.group(1)
                break
            self._sleep(10)
        if version is None:
            raise RuntimeError('the radio did not report its firmware version')
        if parse_version(version) != parse_version(self._state['to']):
            raise RuntimeError(f'the radio reports {version}, not {self._state["to"]}')
        self._log(f'The radio runs {version}')
        changes = self._compare_settings()
        try:
            self._on_flashed(version)
        except Exception as e:
            print(f"[FWUPDATE] on_flashed: {e}")
        uf2 = self._state.get('uf2')
        if uf2:
            try:
                os.remove(uf2)
            except OSError:
                pass
        self._set(status='done', ended=_now(), config_changes=changes, uf2=None)

    def _compare_settings(self):
        """How many settings lines differ from the saved ones (new firmware may
        bring new defaults). Lines with keys are left out of the count."""
        before = self._state.get('backup_file')
        if not before:
            return None
        r = self._cli('--export-config')
        if r.returncode != 0 or 'config:' not in (r.stdout or ''):
            return None
        try:
            with open(before) as f:
                old = [l.rstrip() for l in f if not SECRET_LINE.search(l)]
        except OSError:
            return None
        new = [l.rstrip() for l in (r.stdout or '').splitlines() if not SECRET_LINE.search(l)]
        changed = len(set(new) - set(old))
        self._log(f'Settings compared with the saved ones: {changed} differ')
        return changed

    # ── after a restart ─────────────────────────────────────────────────

    def resume(self):
        """At start-up: an update cut short before the radio was touched is
        simply over. One that left the radio in its bootloader, cut short or
        failed, is finished from the checked image on disk."""
        stage = self._state.get('status')
        recover = (stage == 'failed' and self._state.get('failed_stage') in ('dfu', 'writing', 'rebooting')
                   and self._state.get('uf2') and os.path.exists(self._state['uf2']))
        if not self.active and not recover:
            return
        if self.active and stage not in RADIO_STAGES:
            self._fail('MeshPulse restarted before the radio was touched')
            return

        def find_drive():
            serial = self._state.get('usb_serial')
            disks = self._uf2_disks()
            dev = next((d for d, s in disks.items() if serial and s == serial), None)
            if dev is None and not serial and len(disks) == 1:
                dev = next(iter(disks))
            return dev

        def run():
            dev = None
            for _ in range(RESUME_WAIT_S):
                dev = find_drive()
                if dev or os.path.exists(self._state.get('port') or ''):
                    break
                self._sleep(1)
            if recover and not dev:
                return                               # the radio is not in its bootloader: nothing to finish
            try:
                if dev:
                    with open(self._state['uf2'], 'rb') as f:
                        data = f.read()
                    check_uf2(data)
                    self._log('The radio waits in its bootloader: writing the checked image again')
                    self._set(status='writing', error=None, hint=None, ended=None, disk=dev)
                    while self._mapper() is None:
                        self._sleep(1)
                    self._hold()
                    try:
                        self._write_image(data)
                        self._finish()
                    finally:
                        self._release()
                elif os.path.exists(self._state.get('port') or ''):
                    self._log('MeshPulse restarted during the update; the radio is back, checking it')
                    while self._mapper() is None:
                        self._sleep(1)
                    self._hold()
                    try:
                        self._finish()
                    finally:
                        self._release()
                else:
                    raise RuntimeError('MeshPulse restarted during the update and the radio is not there')
            except Exception as e:
                self._fail(str(e))

        print(f"[FWUPDATE] Radio left in the middle of an update ({stage}), finishing it")
        self._thread = threading.Thread(target=run, name='firmware-update-resume', daemon=True)
        self._thread.start()
