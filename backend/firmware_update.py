"""Firmware update: nRF52 radios over USB, ESP32 radios over Wi-Fi.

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

ESP32 radios connected over TCP take the update over Wi-Fi instead, with the
Meshtastic OTA the radio has had since 2.7.18 (meshtastic --ota-update,
library 2.7.11 or newer): the app image (never the .factory.bin) is checked
for the ESP32 image mark and the radio's chip, the TCP connection is let go
(an ESP32 keeps one client), the settings are saved, the image is sent, and
the radio is checked once it is back on its API port. There is no bootloader
drive to fall back on: a radio that does not come back needs USB and the
Meshtastic web flasher, so a restart in the middle of it is reported, not
repeated.

Files go to ~/.local/share/meshpulse/firmware, outside the web root: the
saved settings hold the channel keys.
"""

import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.request
import zipfile

from firmware_check import WIFI_OTA_MIN, parse_version

ACTIVE = ('downloading', 'preparing', 'backup', 'dfu', 'writing', 'uploading', 'rebooting', 'verifying')
# From 'dfu' on an nRF52 radio may sit in its bootloader: a restart has to finish the job.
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

# ESP32 app images (esp_image_header_t): first byte, and the chip id at offset 12.
ESP_IMAGE_MAGIC = 0xE9
ESP_CHIP_ID = {'esp32': 0, 'esp32-s3': 9, 'esp32-c3': 5, 'esp32-c6': 13}
ESP_MAX_BYTES = 8 * 1024 * 1024
API_PORT = 4403
OTA_TIMEOUT_S = 600               # the whole --ota-update run; about 30 s for 2 MB on a Heltec V3
CLI_TRIES = 3                     # a TCP CLI call can hang once and answer the next time
# An ESP32 keeps one API client, and a connection opened right after the last
# one closed hangs or times out (seen again and again on a Heltec V3): every
# Wi-Fi step waits this long after the previous connection to the radio.
ESP_GAP_S = 10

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


def check_esp_image(data, arch):
    """An ESP32 app image for this chip. Returns its size; raises ValueError."""
    if not data or len(data) < 24 or len(data) > ESP_MAX_BYTES:
        raise ValueError('not an ESP32 image (size)')
    if data[0] != ESP_IMAGE_MAGIC:
        raise ValueError('not an ESP32 image')
    want = ESP_CHIP_ID.get(arch)
    chip = int.from_bytes(data[12:14], 'little')
    if want is None or chip != want:
        raise ValueError(f'ESP32 image for another chip (chip id {chip})')
    return len(data)


def ota_available():
    """The meshtastic library can send firmware over Wi-Fi (2.7.11 and newer)."""
    try:
        return importlib.util.find_spec('meshtastic.ota') is not None
    except Exception:
        return False


def tcp_open(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def split_host(raw):
    """'192.168.1.200' or '192.168.1.200:4403' -> (host, port)."""
    raw = str(raw or '').strip()
    if raw.count(':') == 1 and raw.rsplit(':', 1)[1].isdigit():
        h, p = raw.rsplit(':', 1)
        return h, int(p)
    return raw, API_PORT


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
                 sys_tty='/sys/class/tty', dev_dir='/dev', popen=subprocess.Popen,
                 ota_ok=ota_available, port_open=tcp_open):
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
        self._popen = popen
        self._ota_ok = ota_ok
        self._port_open = port_open
        self._lock = threading.RLock()
        self._thread = None
        self._last_push = 0.0
        self._held = None
        self._tcp_closed_at = 0.0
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
        out = {k: s.get(k) for k in ('id', 'status', 'path', 'from', 'to', 'target', 'board', 'started', 'ended',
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
            out.update({'current': ctx.get('current'), 'latest': ctx['pkg']['version'], 'path': ctx.get('path'),
                        'size': ctx['pkg'].get('size'), 'targets': ctx['targets'],
                        'target': ctx.get('target'), 'needs_choice': ctx.get('target') is None})
        return out

    # ── checks before anything happens ──────────────────────────────────

    @staticmethod
    def _iface(m):
        try:
            if getattr(m, 'connection_type', None) == 'tcp':
                t = getattr(m, '_tcp_iface', None)
                return getattr(t, 'interface', None) or t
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
        conn = getattr(m, 'connection_type', None)
        ti = getattr(m, 'tracker_info', None) or {}
        current = ti.get('firmware')
        pkg = self._check.package(ti.get('hw_model')) if self._check is not None else None
        if pkg is None:
            return 'There is no firmware package for this radio in the newest stable release (yet).', None
        targets = [dict(t) for t in pkg.get('targets') or []]
        pio = self._pio_env(m)
        for t in targets:
            t['current'] = (t['target'] == pio)
        arch = str(pkg.get('arch') or '')
        path = 'usb' if arch == 'nrf52840' else 'wifi' if arch.startswith('esp32') else None
        ctx = {'pkg': pkg, 'current': current, 'targets': targets, 'pio_env': pio, 'path': path}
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
        if path is None:
            return 'Only nRF52 and ESP32 radios can be updated from MeshPulse.', ctx
        if path == 'usb' and conn != 'serial':
            return 'nRF52 radios are updated over USB; this one is connected over the network.', ctx
        if path == 'wifi' and conn != 'tcp':
            return ('ESP32 radios are updated over Wi-Fi: connect MeshPulse to this one over TCP '
                    '(its IP address) to update it.'), ctx
        if path == 'wifi' and arch not in ESP_CHIP_ID:
            return f'No Wi-Fi update for {arch} radios.', ctx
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
        if path == 'wifi':
            return self._preflight_wifi(m, ctx, cur_v)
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
        return self._preflight_common(ctx)

    def _preflight_wifi(self, m, ctx, cur_v):
        if cur_v < WIFI_OTA_MIN:
            return ('Wi-Fi updates need firmware 2.7.18 or newer on the radio. Update it over USB once '
                    '(Meshtastic web flasher); after that MeshPulse can do it.'), ctx
        if not self._ota_ok():
            return ('The meshtastic library on this system is too old for Wi-Fi updates (2.7.11 or newer '
                    'is needed). ./install.sh updates it, or: pip3 install --user --upgrade '
                    '"meshtastic>=2.7.11" --break-system-packages'), ctx
        host, port = split_host(getattr(m, 'host', None))
        if not host:
            return 'The address of the radio is not known.', ctx
        ctx['host'], ctx['api_port'] = host, port
        return self._preflight_common(ctx)

    def _preflight_common(self, ctx):
        pkg = ctx['pkg']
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
                'hw_model': (m.tracker_info or {}).get('hw_model'), 'path': ctx['path'],
                'arch': pkg.get('arch'), 'port': ctx.get('port'), 'host': ctx.get('host'),
                'api_port': ctx.get('api_port'),
                'usb_serial': None, 'started': _now(), 'ended': None, 'error': None, 'hint': None,
                'progress': 0, 'config_changes': None, 'backup_file': None, 'image': None, 'log': [],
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
                if self._state.get('path') == 'wifi':
                    self._ota_upload()
                    self._finish_wifi()
                else:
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
        if self._state.get('path') == 'wifi' and stage in ('uploading', 'rebooting', 'verifying'):
            hint = ('Give the radio a few minutes: it may still be restarting. If it does not come back on '
                    'Wi-Fi, connect it by USB and install the firmware with the Meshtastic web flasher '
                    '(flasher.meshtastic.org).')
        elif stage in ('dfu', 'writing', 'rebooting'):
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
        wifi = self._state.get('path') == 'wifi'
        # The app image, never the .factory.bin (it starts with the bootloader).
        member = f"firmware-{self._state['target']}-{pkg['version']}.{'bin' if wifi else 'uf2'}"
        with zipfile.ZipFile(zpath) as z:
            names = z.namelist()
            if member not in names:
                raise RuntimeError(f'the package has no {member}')
            info = z.getinfo(member)
            if info.file_size > (ESP_MAX_BYTES if wifi else UF2_MAX_BYTES):
                raise RuntimeError(f'{member} is too big for a firmware image')
            data = z.read(member)
        if wifi:
            size = check_esp_image(data, self._state.get('arch'))
            what = f'{size // 1024} KB ESP32 image'
        else:
            what = f'{check_uf2(data)} blocks'
        upath = os.path.join(d, member)
        fd = os.open(upath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        try:
            os.remove(zpath)                       # 40 to 400 MB; the image is all that is needed now
        except OSError:
            pass
        self._log(f'{member}: {what}, checked')
        self._set(image=upath)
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

    def _base_cmd(self):
        m = self._mapper()
        cli = getattr(m, 'meshtastic_cmd', None) or 'meshtastic'
        if self._state.get('path') == 'wifi':
            host, port = self._state['host'], self._state.get('api_port') or API_PORT
            return [cli, '--host', host if port == API_PORT else f'{host}:{port}']
        return [cli, '--port', self._state['port']]

    def _gap(self):
        """Over Wi-Fi: let the radio settle after the last connection closed."""
        if self._state.get('path') != 'wifi':
            return
        wait = ESP_GAP_S - (time.time() - self._tcp_closed_at)
        if wait > 0:
            self._sleep(wait)

    def _closed(self):
        self._tcp_closed_at = time.time()

    def _cli(self, *args, timeout=CLI_TIMEOUT_S):
        """One meshtastic CLI call. A call that hangs is stopped and reported
        as failed (returncode -1), never left holding the radio."""
        self._gap()
        try:
            return self._run_cmd(self._base_cmd() + list(args), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._log(f'meshtastic {" ".join(args)} did not answer within {timeout} s')
            return subprocess.CompletedProcess(args, -1, '', 'timed out')
        finally:
            self._closed()

    def _hold(self):
        """Take the serial port from the listener, as preset_scan.py does for the CLI."""
        m = self._mapper()
        hold = getattr(m, '_port_hold', None)
        if hold is not None:
            hold.set()
        self._held = m
        attr = '_tcp_iface' if self._state.get('path') == 'wifi' else '_serial_iface'
        conn = getattr(m, attr, None)
        if conn is not None:
            try:
                conn.disconnect()             # an ESP32 keeps one TCP client: the CLI needs it
            except Exception as e:
                print(f"[FWUPDATE] Disconnecting the listener: {e}")
            setattr(m, attr, None)
            self._closed()
            self._sleep(2)

    def _release(self):
        m = self._held
        self._held = None
        if m is None:
            return
        self._gap()                            # the listener connects as soon as the port is free
        # The listener was let go in _hold and waits for the port: it connects
        # afresh on its own. Asking it to reconnect as well made it connect twice.
        attr = '_tcp_iface' if self._state.get('path') == 'wifi' else '_serial_iface'
        if getattr(m, attr, None) is not None:
            m._force_reconnect = True          # something connected while the update had the radio
        m._last_radio_packet_time = time.time()     # the watchdog starts counting afresh
        hold = getattr(m, '_port_hold', None)
        if hold is not None:
            hold.clear()

    def _backup(self):
        self._set(status='backup')
        d = self._ensure_dir('backups')
        name = f"{self._state.get('hw_model') or 'radio'}-{self._state['from']}-{self._state['id']}.yaml"
        for attempt in range(CLI_TRIES):
            r = self._cli('--export-config', timeout=60)
            text = r.stdout or ''
            if r.returncode == 0 and 'config:' in text:
                break
            self._sleep(ESP_GAP_S if self._state.get('path') == 'wifi' else 5)
        else:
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
        self._verify()

    def _ota_upload(self):
        """meshtastic --ota-update: the radio restarts into its OTA loader and
        takes the image over Wi-Fi. Progress comes from the CLI's own output."""
        path = self._state['image']
        self._set(status='uploading', progress=0)
        self._log('Sending the firmware over Wi-Fi')
        cmd = self._base_cmd() + ['--ota-update', path]
        self._gap()
        proc = self._popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(OTA_TIMEOUT_S, proc.kill)
        timer.daemon = True
        timer.start()
        tail = b''
        t0 = time.time()
        try:
            read = getattr(proc.stdout, 'read1', proc.stdout.read)
            while True:
                chunk = read(4096)
                if not chunk:
                    break
                tail = (tail + chunk)[-4096:]
                pct = re.findall(rb'\[\s*([\d.]+)%\]', chunk)
                if pct:
                    with self._lock:
                        self._state['progress'] = min(100, int(float(pct[-1])))
                    self._push()
            rc = proc.wait(timeout=30)
        finally:
            timer.cancel()
            self._closed()
        text = tail.decode('utf-8', 'replace')
        if rc != 0 or 'completed successfully' not in text:
            last = [l.strip() for l in re.split(r'[\r\n]+', text) if l.strip()][-1:] or ['no answer']
            raise RuntimeError(f'the Wi-Fi update did not complete ({last[0][-160:]})')
        self._log(f'Firmware sent in {time.time() - t0:.0f} s')
        self._set(progress=100)

    def _finish_wifi(self):
        self._set(status='rebooting', progress=None)
        host, port = self._state['host'], self._state.get('api_port') or API_PORT
        start = time.time()
        while time.time() - start < REBOOT_WAIT_S:
            up = self._port_open(host, port)
            self._closed()                      # the check itself opened and closed a connection
            if up:
                break
            self._sleep(2)
        else:
            raise RuntimeError('the radio did not come back on Wi-Fi')
        self._verify()

    def _verify(self):
        """The radio reports the new version; its settings are compared."""
        self._sleep(SETTLE_S)
        self._set(status='verifying')
        version = None
        for attempt in range(VERIFY_TRIES):
            r = self._cli('--device-metadata', timeout=60)
            m = re.search(r'firmware_version:\s*"?([0-9][\w.\-]*)', r.stdout or '')
            if not m:
                # Some firmware never answers the metadata request (2.7.21 on a
                # Heltec V3); --info carries the version too, as MeshPulse reads it.
                r = self._cli('--info', timeout=90)
                m = re.search(r'"firmwareVersion":\s*"([0-9][\w.\-]*)"', r.stdout or '')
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
        self._gap()                            # on_flashed reads the radio with --info
        try:
            self._on_flashed(version)
        except Exception as e:
            print(f"[FWUPDATE] on_flashed: {e}")
        self._closed()
        image = self._state.get('image') or self._state.get('uf2')
        if image:
            try:
                os.remove(image)
            except OSError:
                pass
        self._set(status='done', ended=_now(), config_changes=changes, image=None, uf2=None)

    def _compare_settings(self):
        """How many settings lines differ from the saved ones (new firmware may
        bring new defaults). Lines with keys are left out of the count."""
        before = self._state.get('backup_file')
        if not before:
            return None
        r = self._cli('--export-config', timeout=60)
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
        image = self._state.get('image') or self._state.get('uf2')     # 'uf2': state from 2.9.9
        usb = self._state.get('path', 'usb') == 'usb'
        recover = (usb and stage == 'failed' and self._state.get('failed_stage') in ('dfu', 'writing', 'rebooting')
                   and image and os.path.exists(image))
        if not self.active and not recover:
            return
        if self.active and stage not in RADIO_STAGES + ('uploading',):
            self._fail('MeshPulse restarted before the radio was touched')
            return
        if self.active and not usb:
            # No bootloader drive to write again: say what happened, leave the radio alone.
            self._fail('MeshPulse restarted during the Wi-Fi update')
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
                    with open(image, 'rb') as f:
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
