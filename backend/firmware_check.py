"""Is there newer Meshtastic firmware for the connected radio?

Once a day MeshPulse asks two public sources:

* GitHub, for the newest stable Meshtastic firmware release. Alpha builds
  (marked pre-release) and releases the project revoked are skipped.
* The hardware list the Meshtastic web flasher uses, for which chip family
  (architecture) a board has, and so which firmware package it needs.

Nothing is downloaded or flashed here: this tells the browser that a newer
version exists and how MeshPulse could put it on this radio, and hands
backend/firmware_update.py the package address and checksum GitHub publishes.
Turned off with "firmware_check": false in config.json.
"""

import json
import os
import re
import threading
import time
import urllib.request

RELEASES_URL = 'https://api.github.com/repos/meshtastic/firmware/releases?per_page=30'
HARDWARE_URL = 'https://api.meshtastic.org/resource/deviceHardware'
CHECK_EVERY_S = 24 * 3600
RETRY_S = 3600              # after a failed check
FIRST_CHECK_S = 60          # after start-up, once the radio is connected
TIMEOUT_S = 20

# Release asset name per architecture: firmware-<zip>-<version>.zip
ZIP_ARCH = {'nrf52840': 'nrf52840', 'esp32': 'esp32', 'esp32-s3': 'esp32s3',
            'esp32-c3': 'esp32c3', 'esp32-c6': 'esp32c6', 'rp2040': 'rp2040'}
# Wi-Fi OTA (Unified OTA, TCP 3232) needs this firmware on the radio already.
WIFI_OTA_MIN = (2, 7, 18)


def parse_version(s):
    """'2.7.15.567b8ea' or 'v2.7.26.54e0d8d' -> (2, 7, 15); None if not a version."""
    m = re.match(r'v?(\d+)\.(\d+)\.(\d+)', str(s or '').strip())
    return tuple(int(x) for x in m.groups()) if m else None


def _get_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'MeshPulse firmware check',
                                               'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode('utf-8'))


def latest_stable(releases):
    """The newest release that is neither a draft, a pre-release nor revoked."""
    best = None
    for r in releases or []:
        if r.get('draft') or r.get('prerelease'):
            continue
        if 'revoked' in str(r.get('name') or '').lower():
            continue
        v = parse_version(r.get('tag_name'))
        if v is None:
            continue
        if best is None or v > best[0]:
            best = (v, r)
    if best is None:
        return None
    r = best[1]
    return {'tag': r.get('tag_name'), 'version': str(r.get('tag_name') or '').lstrip('v'),
            'url': r.get('html_url'), 'published': str(r.get('published_at') or '')[:10],
            'assets': sorted(a.get('name') for a in r.get('assets') or [] if a.get('name')),
            # Firmware packages, with what the update needs to fetch and check one.
            'zips': {a['name']: {'url': a.get('browser_download_url'), 'size': a.get('size'),
                                 'digest': a.get('digest')}
                     for a in r.get('assets') or []
                     if str(a.get('name') or '').startswith('firmware-') and a['name'].endswith('.zip')}}


class FirmwareCheck:
    def __init__(self, cache_path, enabled=lambda: True, on_update=None, fetch=_get_json,
                 sleep=time.sleep):
        self._path = cache_path
        self._enabled = enabled
        self._on_update = on_update or (lambda: None)
        self._fetch = fetch
        self._sleep = sleep
        self._lock = threading.Lock()
        self._data = self._load() or {}
        self._thread = None

    # ── cache ──────────────────────────────────────────────────────────
    def _load(self):
        try:
            with open(self._path) as f:
                return json.load(f)
        except Exception:
            return None

    def _save(self):
        tmp = self._path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(self._data, f)
            os.replace(tmp, self._path)
        except Exception as e:
            print(f"[FIRMWARE] Could not save {self._path}: {e}")

    # ── checking ───────────────────────────────────────────────────────
    def refresh(self):
        """Ask GitHub and the hardware list; keep the last good answer on failure."""
        releases = self._fetch(RELEASES_URL)
        hardware = self._fetch(HARDWARE_URL)
        latest = latest_stable(releases)
        if latest is None or not isinstance(hardware, list):
            raise ValueError('no stable release or no hardware list in the answer')
        boards = {}
        for e in hardware:
            slug = e.get('hwModelSlug')
            if not slug:
                continue
            b = boards.setdefault(slug, {'arch': e.get('architecture'), 'targets': []})
            b['targets'].append({'target': e.get('platformioTarget'), 'name': e.get('displayName'),
                                 'supported': bool(e.get('activelySupported'))})
        with self._lock:
            self._data = {'checked': int(time.time()), 'latest': latest, 'boards': boards}
        self._save()
        print(f"[FIRMWARE] Latest stable Meshtastic firmware: {latest['version']} ({latest['published']})")

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name='firmware-check', daemon=True)
        self._thread.start()

    def _run(self):
        self._sleep(FIRST_CHECK_S)
        while True:
            wait = CHECK_EVERY_S
            if self._enabled():
                age = time.time() - (self._data.get('checked') or 0)
                latest = self._data.get('latest') or {}
                # 'zips' came with firmware updates: a cache from before has no addresses.
                if age >= CHECK_EVERY_S or not latest or 'zips' not in latest:
                    try:
                        self.refresh()
                        self._on_update()
                    except Exception as e:
                        print(f"[FIRMWARE] Check failed, retrying in {RETRY_S // 60} min: {e}")
                        wait = RETRY_S
                else:
                    wait = max(60, CHECK_EVERY_S - age)
            self._sleep(wait)

    # ── answer for one radio ───────────────────────────────────────────
    def info(self, hw_model, firmware, connection_type):
        """What the browser shows next to the radio's firmware, or None."""
        if not self._enabled():
            return None
        with self._lock:
            latest = self._data.get('latest')
            boards = self._data.get('boards') or {}
            checked = self._data.get('checked')
        current = parse_version(firmware)
        if not latest or current is None:
            return None
        newest = parse_version(latest['version'])
        out = {'current': firmware, 'latest': latest['version'], 'newer': bool(newest and newest > current),
               'url': latest['url'], 'published': latest['published'], 'checked': checked,
               'update_path': None, 'reason': None}
        board = boards.get(str(hw_model or ''))
        if board is None:
            out['reason'] = 'This board is not in the Meshtastic hardware list.'
            return out
        arch = board.get('arch')
        out['arch'] = arch
        out['boards'] = [t['name'] for t in board['targets'] if t.get('name')]
        out['targets'] = [{'target': t['target'], 'name': t.get('name') or t['target']}
                          for t in board['targets'] if t.get('target')]
        zip_name = f"firmware-{ZIP_ARCH.get(arch, arch)}-{latest['version']}.zip"
        if zip_name not in latest.get('assets', []):
            out['reason'] = f'The release has no firmware package for {arch}.'
        elif arch == 'nrf52840':
            if connection_type == 'serial':
                out['update_path'] = 'usb'
            else:
                out['reason'] = 'nRF52 radios are updated over USB; this one is connected over the network.'
        elif str(arch).startswith('esp32'):
            if connection_type != 'tcp':
                out['reason'] = 'ESP32 radios are updated over Wi-Fi; this one is connected over USB.'
            elif current < WIFI_OTA_MIN:
                out['reason'] = 'Wi-Fi updates need firmware 2.7.18 or newer on the radio first.'
            else:
                out['update_path'] = 'wifi'
        elif arch == 'rp2040':
            out['reason'] = 'RP2040 boards need the BOOTSEL button pressed to take new firmware.'
        else:
            out['reason'] = f'No update path for {arch}.'
        return out

    def package(self, hw_model):
        """The firmware package for this board in the newest stable release, or None:
        {version, arch, zip, url, size, digest, targets: [{target, name}]}."""
        with self._lock:
            latest = self._data.get('latest')
            boards = self._data.get('boards') or {}
        board = boards.get(str(hw_model or ''))
        if not latest or board is None:
            return None
        arch = board.get('arch')
        zip_name = f"firmware-{ZIP_ARCH.get(arch, arch)}-{latest['version']}.zip"
        z = (latest.get('zips') or {}).get(zip_name)
        if not z:
            return None
        return {'version': latest['version'], 'arch': arch, 'zip': zip_name, 'url': z.get('url'),
                'size': z.get('size'), 'digest': z.get('digest'),
                'targets': [{'target': t['target'], 'name': t.get('name') or t['target']}
                            for t in board['targets'] if t.get('target')]}
