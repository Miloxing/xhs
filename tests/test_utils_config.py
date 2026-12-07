import codecs
import concurrent.futures
import os
import stat
import tempfile
import unittest
from pathlib import Path

from src import utils


class ConfigUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / 'config.ini'
        content = (
            '# keep this comment\r\n'
            '[Cookie]\r\n'
            'weibo_cookie = SUB=old%2Fvalue; WBPSESS=old=value\r\n'
            'other_cookie = unchanged\r\n'
            '\r\n'
            '[Authorization]\r\n'
            'token = old-token\r\n'
        )
        self.config_path.write_bytes(codecs.BOM_UTF8 + content.encode())
        os.chmod(self.config_path, 0o640)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_update_preserves_bom_format_permissions_and_special_characters(self):
        new_cookie = 'SUB=new%2Fvalue==; WBPSESS=session=value%20with%20spaces'

        self.assertTrue(utils.update_config(
            self.config_path, 'Cookie', 'weibo_cookie', new_cookie
        ))

        raw = self.config_path.read_bytes()
        self.assertTrue(raw.startswith(codecs.BOM_UTF8))
        self.assertIn(b'# keep this comment\r\n', raw)
        self.assertIn(b'other_cookie = unchanged\r\n', raw)
        self.assertEqual(new_cookie, utils.read_config_value(
            self.config_path, 'Cookie', 'weibo_cookie'
        ))
        self.assertEqual(0o640, stat.S_IMODE(self.config_path.stat().st_mode))

    def test_concurrent_updates_do_not_lose_other_values(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda update: utils.update_config(self.config_path, *update),
                [
                    ('Cookie', 'weibo_cookie', 'SUB=fresh; WBPSESS=fresh'),
                    ('Authorization', 'token', 'new-token'),
                ],
            ))

        self.assertEqual([True, True], results)
        self.assertEqual(
            'SUB=fresh; WBPSESS=fresh',
            utils.read_config_value(self.config_path, 'Cookie', 'weibo_cookie'),
        )
        self.assertEqual(
            'new-token',
            utils.read_config_value(self.config_path, 'Authorization', 'token'),
        )


if __name__ == '__main__':
    unittest.main()
