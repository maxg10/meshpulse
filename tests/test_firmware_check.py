import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'backend'))
import firmware_check as fc  # noqa: E402


def release(tag, name=None, prerelease=False, draft=False, archs=('nrf52840', 'esp32s3', 'esp32', 'rp2040')):
    v = tag.lstrip('v')
    return {'tag_name': tag, 'name': name or f'Meshtastic Firmware {v}', 'prerelease': prerelease,
            'draft': draft, 'html_url': f'https://github.com/meshtastic/firmware/releases/tag/{tag}',
            'published_at': '2026-06-24T09:00:00Z',
            'assets': [{'name': f'firmware-{a}-{v}.zip'} for a in archs]}


RELEASES = [
    release('v2.8.3.65961e2', 'Meshtastic Firmware 2.8.3.65961e2 Alpha', prerelease=True),
    release('v2.8.0.7239fe8', 'Meshtastic Firmware 2.8.0.7239fe8 (Revoked)'),
    release('v2.7.26.54e0d8d', 'Meshtastic Firmware 2.7.26.54e0d8d Beta'),
    release('v2.7.25.104df5f', prerelease=True),
    release('v2.7.15.567b8ea'),
]
HARDWARE = [
    {'hwModel': 99, 'hwModelSlug': 'SEEED_WIO_TRACKER_L1', 'platformioTarget': 'seeed_wio_tracker_L1',
     'architecture': 'nrf52840', 'activelySupported': True, 'displayName': 'Seeed Wio Tracker L1'},
    {'hwModel': 43, 'hwModelSlug': 'HELTEC_V3', 'platformioTarget': 'heltec-v3',
     'architecture': 'esp32-s3', 'activelySupported': True, 'displayName': 'Heltec V3'},
    {'hwModel': 9, 'hwModelSlug': 'RAK4631', 'platformioTarget': 'rak4631',
     'architecture': 'nrf52840', 'activelySupported': True, 'displayName': 'RAK WisBlock 4631'},
    {'hwModel': 9, 'hwModelSlug': 'RAK4631', 'platformioTarget': 'rak_wismesh_pocket',
     'architecture': 'nrf52840', 'activelySupported': True, 'displayName': 'RAK WisMesh Pocket V3'},
    {'hwModel': 30, 'hwModelSlug': 'RP2040_LORA', 'platformioTarget': 'rp2040-lora',
     'architecture': 'rp2040', 'activelySupported': True, 'displayName': 'RP2040 LoRa'},
    {'hwModel': 66, 'hwModelSlug': 'HELTEC_V4', 'platformioTarget': 'heltec-v4',
     'architecture': 'esp32-c9', 'activelySupported': True, 'displayName': 'Made-up board'},
]


def checker(fetch=None, enabled=True):
    path = os.path.join(tempfile.mkdtemp(), 'firmware_check.json')
    answers = {fc.RELEASES_URL: RELEASES, fc.HARDWARE_URL: HARDWARE}
    c = fc.FirmwareCheck(path, enabled=lambda: enabled, fetch=fetch or answers.get)
    return c, path


class TestFirmwareCheck(unittest.TestCase):
    def setUp(self):
        self.c, self.path = checker()
        self.c.refresh()

    def test_versions(self):
        self.assertEqual(fc.parse_version('2.7.15.567b8ea'), (2, 7, 15))
        self.assertEqual(fc.parse_version('v2.7.26.54e0d8d'), (2, 7, 26))
        self.assertIsNone(fc.parse_version('Unknown'))
        self.assertIsNone(fc.parse_version(None))

    def test_latest_skips_alpha_and_revoked(self):
        self.assertEqual(fc.latest_stable(RELEASES)['version'], '2.7.26.54e0d8d')

    def test_tracker_over_usb(self):
        i = self.c.info('SEEED_WIO_TRACKER_L1', '2.7.15.567b8ea', 'serial')
        self.assertTrue(i['newer'])
        self.assertEqual((i['latest'], i['update_path'], i['arch']), ('2.7.26.54e0d8d', 'usb', 'nrf52840'))
        self.assertIn('releases/tag/v2.7.26.54e0d8d', i['url'])

    def test_up_to_date(self):
        i = self.c.info('SEEED_WIO_TRACKER_L1', '2.7.26.54e0d8d', 'serial')
        self.assertFalse(i['newer'])

    def test_heltec_over_wifi(self):
        i = self.c.info('HELTEC_V3', '2.7.21.1370b23', 'tcp')
        self.assertEqual((i['newer'], i['update_path']), (True, 'wifi'))

    def test_heltec_too_old_for_wifi(self):
        i = self.c.info('HELTEC_V3', '2.7.15.aaaaaaa', 'tcp')
        self.assertIsNone(i['update_path'])
        self.assertIn('2.7.18', i['reason'])

    def test_wrong_link_for_the_chip(self):
        self.assertIn('over Wi-Fi', self.c.info('HELTEC_V3', '2.7.21.1370b23', 'serial')['reason'])
        self.assertIn('over USB', self.c.info('SEEED_WIO_TRACKER_L1', '2.7.15.567b8ea', 'tcp')['reason'])

    def test_other_boards(self):
        rak = self.c.info('RAK4631', '2.7.15.567b8ea', 'serial')
        self.assertEqual(rak['update_path'], 'usb')
        self.assertEqual(rak['boards'], ['RAK WisBlock 4631', 'RAK WisMesh Pocket V3'])
        self.assertIn('BOOTSEL', self.c.info('RP2040_LORA', '2.7.15.567b8ea', 'serial')['reason'])
        self.assertIn('no firmware package', self.c.info('HELTEC_V4', '2.7.15.567b8ea', 'tcp')['reason'])
        unknown = self.c.info('NO_SUCH_BOARD', '2.7.15.567b8ea', 'serial')
        self.assertTrue(unknown['newer'])
        self.assertIn('not in the Meshtastic hardware list', unknown['reason'])

    def test_unknown_firmware_or_disabled(self):
        self.assertIsNone(self.c.info('HELTEC_V3', 'Unknown', 'tcp'))
        off, _ = checker(enabled=False)
        off.refresh()
        self.assertIsNone(off.info('HELTEC_V3', '2.7.21.1370b23', 'tcp'))

    def test_cache_survives_restart_and_failures(self):
        again = fc.FirmwareCheck(self.path, enabled=lambda: True,
                                 fetch=lambda url: (_ for _ in ()).throw(OSError('offline')))
        self.assertEqual(again.info('HELTEC_V3', '2.7.21.1370b23', 'tcp')['latest'], '2.7.26.54e0d8d')
        with self.assertRaises(OSError):
            again.refresh()
        self.assertEqual(again.info('HELTEC_V3', '2.7.21.1370b23', 'tcp')['latest'], '2.7.26.54e0d8d')

    def test_no_stable_release(self):
        bad, _ = checker(fetch={fc.RELEASES_URL: RELEASES[:2], fc.HARDWARE_URL: HARDWARE}.get)
        with self.assertRaises(ValueError):
            bad.refresh()


if __name__ == '__main__':
    unittest.main()
