"""Recording file names carry UTC+8 time, whatever time zone the machine runs in."""
import os
import re
import time
import unittest
from datetime import datetime, timedelta, timezone

from src import utils


class FilenameTimeTests(unittest.TestCase):
    def setUp(self):
        self.old_tz = os.environ.get('TZ')

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.old_tz
        time.tzset()

    def set_tz(self, name):
        os.environ['TZ'] = name
        time.tzset()

    def test_same_time_in_any_machine_time_zone(self):
        # 2026-12-08 16:30:05 UTC = 2026-12-09 00:30:05 UTC+8 (date rolls over)
        ts = datetime(2026, 12, 8, 16, 30, 5, tzinfo=timezone.utc).timestamp()
        for tz in ('UTC', 'America/New_York', 'Asia/Shanghai', 'Asia/Tokyo'):
            with self.subTest(tz=tz):
                self.set_tz(tz)
                self.assertEqual(utils.filename_time(ts), '2026-12-09_00-30-05')

    def test_default_is_now_in_utc8(self):
        self.set_tz('UTC')
        before = datetime.now(timezone(timedelta(hours=8)))
        stamp = utils.filename_time()
        after = datetime.now(timezone(timedelta(hours=8)))
        self.assertRegex(stamp, r'^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$')
        self.assertIn(stamp, {before.strftime('%Y-%m-%d_%H-%M-%S'), after.strftime('%Y-%m-%d_%H-%M-%S')})

    def test_main_uses_it_for_every_file_name_time(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'main.py'), encoding='utf-8') as f:
            source = f.read()
        self.assertNotRegex(source, r'strftime\(\s*["\']%Y-%m-%d_%H-%M-%S')
        self.assertEqual(len(re.findall(r'utils\.filename_time\(\)', source)), 7)


if __name__ == '__main__':
    unittest.main()
