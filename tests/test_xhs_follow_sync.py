import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import httpx

from src import xhs_app

BOM = b'\xef\xbb\xbf'
SID = 'session.1700000000000000000001'

ZHOU = '5ad78361e8ac2b1fca15ff66'      # 周二珂, configured through a short link
NAINAI = '5d735f4a0000000001009ba0'
EVIE = '6008150100000000010057de'
DOLLY_LAMO = '65efd1c5000000000500cfeb'
YEXIAO = '668bf015000000000f037544'
DOLLY_CC = '64ccd397000000000b007399'
UNRELATED = {f'aa{i:022x}': f'摄影小组{i}' for i in range(10)}
NEW = 'bb0000000000000000000001'
NEW2 = 'bb0000000000000000000002'
MANUAL = 'cc0000000000000000000001'

SHORT_LINKS = {
    '/m/5tqRRmITnv4': NAINAI,
    '/m/3MAakEs7GMX': ZHOU,
    '/m/uyzWhdSmV7': EVIE,
    '/o/1Y5KG8PpTNi': DOLLY_CC,
}

TEN_LINES = [
    'https://weibo.com/u/1696708922,主播: 周雪',
    'https://weibo.com/u/7845888153,主播: 某某',
    'http://xhslink.com/m/5tqRRmITnv4,主播: 奈奈',
    'http://xhslink.com/m/3MAakEs7GMX,主播: 周二珂',
    'http://xhslink.com/m/uyzWhdSmV7,主播: Evieee',
    f'https://www.xiaohongshu.com/livestream/570505278677098291?host_id={DOLLY_LAMO},主播: Dolly_Lamo拉茉',
    f'https://www.xiaohongshu.com/user/profile/{YEXIAO},主播: 不吃夜宵睡不着',
    'http://xhslink.com/o/1Y5KG8PpTNi,主播: Dolly_吃吃',
]
TEN_CONFIG = BOM + ('\n'.join(TEN_LINES) + '\n').encode('utf-8')


def u(nickname, live=False):
    return {'nickname': nickname, 'is_live': live, 'room_id': '', 'stream_id': '', 'flv_url': '',
            'title': '', 'start_time': ''}


def snap(users, complete=True, ok=True):
    return {'ok': ok, 'kind': 'ok' if ok else 'http', 'msg': '', 'complete': complete, 'fetched_at': 1.0,
            'users': {uid: u(name) for uid, name in users.items()}}


def ten_follows(**extra):
    users = {ZHOU: '周二珂'}
    users.update(UNRELATED)
    users.update(extra)
    return users


def profile_line(uid, name):
    return f'https://www.xiaohongshu.com/user/profile/{uid},主播: {name}'


class LinkServer:
    """httpx.MockTransport stand-in for xhslink.com."""

    def __init__(self, links=None, fail=False):
        self.links = dict(SHORT_LINKS if links is None else links)
        self.fail = fail
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        if self.fail:
            raise httpx.ConnectError('boom', request=request)
        host_id = self.links.get(request.url.path)
        if not host_id:
            return httpx.Response(404, text='not found')
        location = (f'https://www.xiaohongshu.com/livestream/dynpathAbc/570213970195347535'
                    f'?timestamp=1&share_source=share_link&source=share_out_of_app&host_id={host_id}')
        return httpx.Response(302, headers={'Location': location})

    def client(self, proxy_addr=None):
        return httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)


class FollowSyncTestCase(unittest.TestCase):
    def setUp(self):
        xhs_app.reset_state()
        self.dir = tempfile.mkdtemp(prefix='xhsfollow-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        mock.patch.object(xhs_app, 'FOLLOW_CONFIG_DIR', self.dir).start()
        mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', True).start()
        self.logger = mock.patch.object(xhs_app, 'logger').start()
        self.links = LinkServer()
        mock.patch.object(xhs_app, '_make_link_client', self.links.client).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(xhs_app.reset_state)
        self.config = os.path.join(self.dir, 'URL_config.ini')
        self.exclude = os.path.join(self.dir, 'xhs_follow_exclude.txt')
        self.state = os.path.join(self.dir, 'xhs_follow_state.json')

    # helpers
    def write_config(self, data: bytes):
        with open(self.config, 'wb') as f:
            f.write(data)

    def config_bytes(self) -> bytes:
        with open(self.config, 'rb') as f:
            return f.read()

    def config_lines(self):
        return self.config_bytes().decode('utf-8-sig').split('\n')

    def write_exclude(self, text=''):
        with open(self.exclude, 'w', encoding='utf-8') as f:
            f.write(text)

    def load_state(self):
        with open(self.state, encoding='utf-8') as f:
            return json.load(f)

    def warnings(self):
        return [c.args[0] for c in self.logger.warning.call_args_list]

    def sync(self, users, complete=True, ok=True):
        return xhs_app.sync_follows(snap(users, complete=complete, ok=ok), '127.0.0.1:7890')

    def bootstrap_ten(self):
        self.write_config(TEN_CONFIG)
        res = self.sync(ten_follows())
        self.assertEqual(10, res['bootstrapped'])
        self.logger.reset_mock()
        return res


class BootstrapTests(FollowSyncTestCase):
    def test_bootstrap_lists_unrelated_and_adds_nobody(self):
        self.write_config(TEN_CONFIG)
        res = self.sync(ten_follows())
        self.assertEqual(10, res['bootstrapped'])
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        with open(self.exclude, encoding='utf-8') as f:
            text = f.read()
        self.assertTrue(text.startswith('# 小红书「关注即录制」排除名单'))
        self.assertIn('直接删掉自动加入的那一行没用', text)
        entries = [line for line in text.splitlines() if line and not line.startswith('#')]
        self.assertEqual(sorted(f'{uid}  # {name}' for uid, name in UNRELATED.items()), sorted(entries))
        self.assertNotIn(ZHOU, text)
        warnings = self.warnings()
        self.assertEqual(1, len(warnings))
        self.assertIn('排除名单', warnings[0])
        self.assertIn('10', warnings[0])
        # the four short links were resolved once, without cookies, and cached
        self.assertEqual(4, len(self.links.requests))
        for request in self.links.requests:
            self.assertEqual('xhslink.com', request.url.host)
            self.assertNotIn('cookie', request.headers)
            self.assertIn('ios', request.headers['user-agent'])
        self.assertEqual({f'http://xhslink.com{p}': uid for p, uid in SHORT_LINKS.items()},
                         self.load_state()['links'])
        # the exclusion list now works: nothing to add on the next rounds either
        self.logger.reset_mock()
        res = self.sync(ten_follows())
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertEqual([], self.warnings())
        self.assertEqual(4, len(self.links.requests))

    def test_no_bootstrap_on_incomplete_or_unresolved(self):
        self.write_config(TEN_CONFIG)
        res = self.sync(ten_follows(), complete=False)
        self.assertIsNone(res['bootstrapped'])
        self.assertFalse(os.path.exists(self.exclude))
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.links.fail = True
        xhs_app.reset_state()
        mock.patch.object(xhs_app, '_load_state', return_value={'links': {}, 'auto': {}, 'missing': {},
                                                                'removed': {}}).start()
        res = self.sync(ten_follows())
        self.assertIsNone(res['bootstrapped'])
        self.assertFalse(os.path.exists(self.exclude))
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_other_configured_hosts_followed_later_are_known(self):
        self.bootstrap_ten()
        res = self.sync(ten_follows(**{NAINAI: '奈奈', EVIE: 'Evieee', DOLLY_LAMO: 'Dolly_Lamo拉茉',
                                       YEXIAO: '不吃夜宵睡不着', DOLLY_CC: 'Dolly_吃吃'}))
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_ignored_snapshots(self):
        self.write_config(TEN_CONFIG)
        self.assertIsNone(self.sync(ten_follows(), ok=False))
        self.assertIsNone(xhs_app.sync_follows(None))
        self.assertIsNone(xhs_app.sync_follows({'ok': True, 'users': ['x']}))
        os.remove(self.config)
        self.assertIsNone(self.sync(ten_follows()))
        self.assertEqual([], os.listdir(self.dir))
        self.assertEqual(0, len(self.links.requests))


class AddTests(FollowSyncTestCase):
    def test_add_new_follow_exact_line_bom_and_newline(self):
        self.write_config(TEN_CONFIG.rstrip(b'\n'))          # last line without newline
        os.chmod(self.config, 0o640)
        self.write_exclude('')
        res = self.sync({ZHOU: '周二珂', NEW: '小,红，书#主播:喵\n酱'})
        self.assertEqual([NEW], res['added'])
        data = self.config_bytes()
        self.assertTrue(data.startswith(BOM))
        self.assertFalse(data[3:].startswith(BOM))
        expected = TEN_CONFIG + (profile_line(NEW, '小红书喵 酱') + '\n').encode('utf-8')
        self.assertEqual(expected, data)
        self.assertEqual(0o640, stat.S_IMODE(os.stat(self.config).st_mode))
        self.assertEqual(['小号关注的主播已自动加入录制：小红书喵 酱(bb0000000000000000000001)'], self.warnings())
        self.assertEqual({NEW: '小红书喵 酱'}, self.load_state()['auto'])
        self.assertEqual([], [n for n in os.listdir(self.dir) if n.endswith('.tmp')])
        # idempotent
        self.logger.reset_mock()
        self.assertEqual([], self.sync({ZHOU: '周二珂', NEW: 'x'})['added'])
        self.assertEqual(expected, data)
        self.assertEqual([], self.warnings())

    def test_without_bom_and_empty_nickname(self):
        self.write_config(b'https://weibo.com/u/1,\xe4\xb8\xbb\xe6\x92\xad: a\n')
        self.write_exclude('')
        self.sync({NEW: ',#，'})
        self.assertEqual(b'https://weibo.com/u/1,\xe4\xb8\xbb\xe6\x92\xad: a\n'
                         + (profile_line(NEW, f'小红书主播_{NEW}') + '\n').encode(), self.config_bytes())

    def test_crlf_file_and_unknown_bytes_kept(self):
        raw = b'https://weibo.com/u/1,x\r\n\xff\xfe broken line\r\n'
        self.write_config(raw)
        self.write_exclude('')
        self.sync({NEW: 'n'})
        self.assertEqual(raw + (profile_line(NEW, 'n') + '\r\n').encode(), self.config_bytes())

    def test_excluded_by_id_and_nickname(self):
        self.bootstrap_ten()
        with open(self.exclude, 'a', encoding='utf-8') as f:
            f.write(f'\n{NEW.upper()}   # 某人\n  不录这个  \n')
        res = self.sync(ten_follows(**{NEW: 'whatever', NEW2: '不录这个'}))
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_removing_entry_from_exclusion_list_starts_recording(self):
        self.bootstrap_ten()
        first = sorted(UNRELATED)[0]
        with open(self.exclude, encoding='utf-8') as f:
            text = f.read()
        self.write_exclude(text.replace(f'{first}  # {UNRELATED[first]}\n', ''))
        res = self.sync(ten_follows())
        self.assertEqual([first], res['added'])
        self.assertEqual(profile_line(first, UNRELATED[first]), self.config_lines()[-2])

    def test_commented_lines_never_readded(self):
        lines = TEN_LINES + [f'#{profile_line(NEW, "x")}', '#http://xhslink.com/m/gone1,主播: y',
                             f'## https://www.xiaohongshu.com/livestream/1?host_id={MANUAL}']
        self.links.links['/m/gone1'] = NEW2
        data = BOM + ('\n'.join(lines) + '\n').encode()
        self.write_config(data)
        self.write_exclude('')
        res = self.sync({NEW: 'x', NEW2: 'y', MANUAL: 'm', ZHOU: '周二珂'})
        self.assertEqual([], res['added'])
        self.assertEqual(data, self.config_bytes())

    def test_short_links_resolved_once_and_cached_across_restarts(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({ZHOU: '周二珂'})
        self.assertEqual(4, len(self.links.requests))
        self.sync({ZHOU: '周二珂'})
        xhs_app.reset_state()       # "restart": the cache lives in the state file
        self.sync({ZHOU: '周二珂', NAINAI: '奈奈'})
        self.assertEqual(4, len(self.links.requests))
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_unresolvable_short_link_blocks_adds(self):
        self.write_config(TEN_CONFIG + b'http://xhslink.com/m/broken,\xe4\xb8\xbb\xe6\x92\xad: z\n')
        self.write_exclude('')
        before = self.config_bytes()
        for _ in range(3):
            res = self.sync({ZHOU: '周二珂', NEW: 'new'})
            self.assertEqual([], res['added'])
            self.assertEqual(['http://xhslink.com/m/broken'], res['unresolved'])
        self.assertEqual(before, self.config_bytes())
        warnings = self.warnings()
        self.assertEqual(1, len(warnings))
        self.assertIn('http://xhslink.com/m/broken', warnings[0])
        # resolved ones are cached, only the failing one is retried
        self.assertEqual(4 + 3, len(self.links.requests))
        # network errors block as well
        self.links.fail = True
        state = self.load_state()
        state['links'].pop('http://xhslink.com/m/5tqRRmITnv4')
        with open(self.state, 'w', encoding='utf-8') as f:
            json.dump(state, f)
        self.write_config(TEN_CONFIG)
        self.assertEqual([], self.sync({ZHOU: '周二珂', NEW: 'new'})['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_cap(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        many = {f'dd{i:022x}': f'n{i}' for i in range(xhs_app.FOLLOW_ADD_CAP + 1)}
        res = self.sync(dict(many, **{ZHOU: '周二珂'}))
        self.assertEqual([], res['added'])
        self.assertEqual(21, res['skipped_cap'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertIn('上限', self.warnings()[0])
        many.popitem()
        res = self.sync(many)
        self.assertEqual(20, len(res['added']))
        self.assertEqual(len(TEN_LINES) + 20 + 1, len(self.config_lines()))

    def test_deleted_auto_line_is_readded(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW: 'n'})
        self.write_config(TEN_CONFIG)
        self.assertEqual([NEW], self.sync({NEW: 'n'})['added'])
        self.assertIn(profile_line(NEW, 'n'), self.config_lines())


class RemoveTests(FollowSyncTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW: 'new', ZHOU: '周二珂'})
        self.line = profile_line(NEW, 'new')
        self.assertIn(self.line, self.config_lines())
        self.logger.reset_mock()

    def test_removed_after_two_consecutive_complete_missing_snapshots(self):
        others = {ZHOU: '周二珂'}
        self.sync(others)                                   # missing 1
        self.assertIn(self.line, self.config_lines())
        self.sync(others, complete=False)                   # incomplete: not counted
        self.sync({}, complete=True)                        # empty list: not counted either
        self.assertIn(self.line, self.config_lines())
        self.sync(dict(others, **{NEW: 'new'}))             # back: counter reset
        self.sync(others)                                   # missing 1
        self.assertIn(self.line, self.config_lines())
        self.assertEqual([], self.warnings())
        res = self.sync(others)                             # missing 2 -> commented
        self.assertEqual([NEW], res['removed'])
        self.assertIn('#' + self.line, self.config_lines())
        self.assertNotIn(self.line, self.config_lines())
        self.assertEqual(TEN_CONFIG + ('#' + self.line + '\n').encode(), self.config_bytes())
        self.assertEqual(['小红书主播已被小号取关，已从录制中注释掉：new(bb0000000000000000000001)'], self.warnings())
        state = self.load_state()
        self.assertEqual({}, state['auto'])
        self.assertEqual({}, state['missing'])
        # stays commented
        self.sync(others)
        self.assertEqual(TEN_CONFIG + ('#' + self.line + '\n').encode(), self.config_bytes())
        # re-follow: our line is uncommented, no duplicate
        res = self.sync(dict(others, **{NEW: 'renamed'}))
        self.assertEqual([NEW], res['restored'])
        self.assertEqual(TEN_CONFIG + (self.line + '\n').encode(), self.config_bytes())
        self.assertEqual({NEW: 'new'}, self.load_state()['auto'])

    def test_exclusion_of_auto_added_host_comments_it(self):
        self.write_exclude('new\n')
        res = self.sync({NEW: 'new', ZHOU: '周二珂'})
        self.assertEqual([NEW], res['removed'])
        self.assertIn('#' + self.line, self.config_lines())
        self.assertIn('已加入排除名单', self.warnings()[0])
        self.sync({NEW: 'new', ZHOU: '周二珂'})
        self.assertEqual(1, sum(1 for line in self.config_lines() if NEW in line))
        # off the list again -> recorded again (an emptied list is believed on the second sync)
        self.write_exclude('')
        res = self.sync({NEW: 'new', ZHOU: '周二珂'})
        self.assertEqual('exclude_empty', res['skipped'])
        self.assertEqual([NEW], self.sync({NEW: 'new', ZHOU: '周二珂'})['restored'])
        self.assertIn(self.line, self.config_lines())

    def test_user_commented_auto_line_is_left_alone(self):
        data = self.config_bytes().replace(self.line.encode(), b'#' + self.line.encode())
        self.write_config(data)
        self.sync({NEW: 'new'})
        self.assertEqual({}, self.load_state()['auto'])
        for users in ({}, {ZHOU: 'z'}, {ZHOU: 'z'}, {NEW: 'new'}):
            self.sync(users)
        self.assertEqual(data, self.config_bytes())

    def test_manual_lines_never_touched(self):
        data = BOM + ('\n'.join(TEN_LINES + [profile_line(MANUAL, 'm')]) + '\n').encode()
        self.write_config(data)
        self.write_exclude(f'{MANUAL}\n{ZHOU}\n周二珂\n')
        for _ in range(4):
            self.sync({NEW2: 'other'}, complete=True)
        lines = self.config_lines()
        self.assertIn(profile_line(MANUAL, 'm'), lines)
        self.assertIn('http://xhslink.com/m/3MAakEs7GMX,主播: 周二珂', lines)
        self.assertEqual(TEN_LINES, lines[:len(TEN_LINES)])

    def test_lost_comment_is_reasserted(self):
        self.sync({ZHOU: 'z'})
        self.sync({ZHOU: 'z'})
        self.assertIn('#' + self.line, self.config_lines())
        # a racing main.py rewrite put the uncommented line back
        self.write_config(TEN_CONFIG + (self.line + '\n').encode())
        self.sync({ZHOU: 'z'})
        self.assertEqual(TEN_CONFIG + ('#' + self.line + '\n').encode(), self.config_bytes())


class RaceAndFailureTests(FollowSyncTestCase):
    def test_main_py_write_during_edit_is_kept(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        real_edit = xhs_app._edit_lines
        calls = {'n': 0}

        def racing_edit(text, *args):
            calls['n'] += 1
            if calls['n'] == 1:
                # main.py (update_file) rewrites the file in place while we compute our edit
                with open(self.config, 'w', encoding='utf-8-sig') as f:
                    f.write(text.replace('主播: 某某', '主播: 某某改名') + 'https://weibo.com/u/9,主播: 新\n')
            return real_edit(text, *args)

        with mock.patch.object(xhs_app, '_edit_lines', racing_edit):
            res = self.sync({NEW: 'new'})
        self.assertEqual([NEW], res['added'])
        self.assertEqual(2, calls['n'])
        lines = self.config_lines()
        self.assertIn('https://weibo.com/u/7845888153,主播: 某某改名', lines)
        self.assertIn('https://weibo.com/u/9,主播: 新', lines)
        self.assertIn(profile_line(NEW, 'new'), lines)
        self.assertTrue(self.config_bytes().startswith(BOM))

    def test_concurrent_in_place_rewrites_lose_no_lines(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        stop = threading.Event()

        def main_py():
            # plain open()/write like main.py's update_file (lines kept, rewritten in place)
            while not stop.is_set():
                try:
                    with open(self.config, 'r', encoding='utf-8-sig') as f:
                        data = f.read()
                    if data:
                        with open(self.config, 'w', encoding='utf-8-sig') as f:
                            f.write(data)
                except OSError:
                    pass

        thread = threading.Thread(target=main_py, daemon=True)
        thread.start()
        try:
            users = {ZHOU: 'z'}
            for i in range(15):
                users[f'ee{i:022x}'] = f'n{i}'
                xhs_app.sync_follows(snap(users))
        finally:
            stop.set()
            thread.join(5)
        # a rare lost append is redone by the next sync
        for _ in range(3):
            xhs_app.sync_follows(snap(users))
        lines = self.config_lines()
        self.assertEqual(TEN_LINES, lines[:len(TEN_LINES)])
        for i in range(15):
            self.assertEqual(1, lines.count(profile_line(f'ee{i:022x}', f'n{i}')))
        self.assertTrue(self.config_bytes().startswith(BOM))

    def test_empty_file_is_never_written(self):
        self.write_config(BOM)
        self.write_exclude('')
        self.assertEqual([], self.sync({NEW: 'n'})['added'])
        self.assertEqual(BOM, self.config_bytes())
        self.assertTrue(any('URL_config.ini' in w for w in self.warnings()))

    def test_sync_errors_never_raise(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        with mock.patch.object(xhs_app, '_scan_config', side_effect=ValueError('bad')):
            self.assertIsNone(self.sync({NEW: 'n'}))
            self.assertIsNone(self.sync({NEW: 'n'}))
        self.assertEqual(1, len(self.warnings()))
        with mock.patch.object(xhs_app, '_make_link_client', side_effect=RuntimeError('x')):
            os.remove(self.state) if os.path.exists(self.state) else None
            self.assertIsNone(self.sync({NEW: 'n'}))
        self.assertFalse(xhs_app._sync_lock.locked())
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        with open(self.state, 'w') as f:
            f.write('{broken')
        self.assertEqual([], self.sync({ZHOU: 'z'})['added'])

    def test_only_one_sync_at_a_time(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        with xhs_app._sync_lock:
            self.assertIsNone(self.sync({NEW: 'n'}))
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_disabled(self):
        self.write_config(TEN_CONFIG)
        with mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', False):
            self.assertIsNone(self.sync({NEW: 'n'}))
        self.assertEqual(['URL_config.ini'], os.listdir(self.dir))



class ReviewRegressionTests(FollowSyncTestCase):
    """Ports of the review repro scripts (xhsfollow-rev-0/h/scen*.py, xhsfollow-rev-1 test_review.py)."""

    def live_lines(self, *needles):
        return [l for l in self.config_lines() if l and not l.startswith('#') and any(n in l for n in needles)]

    # M1 -----------------------------------------------------------------
    def test_M1_empty_complete_snapshot_never_bootstraps(self):
        # scen4: the API answers {"success": true, "data": null} -> ok, complete, zero users
        self.write_config(TEN_CONFIG)
        mock.patch.object(xhs_app, '_make_client', lambda proxy_addr=None: httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(
                200, json={'success': True, 'code': 0, 'data': None})))).start()
        res = xhs_app._fetch_all(SID)
        self.assertTrue(res['ok'] and res['complete'])
        self.assertEqual({}, res['users'])
        summary = xhs_app.sync_follows(res)
        self.assertEqual('empty_snapshot', summary['skipped'])
        self.assertIsNone(summary['bootstrapped'])
        self.assertFalse(os.path.exists(self.exclude))
        # the next good snapshot bootstraps properly and adds nobody
        res = self.sync(ten_follows())
        self.assertEqual(10, res['bootstrapped'])
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertEqual([], self.sync(ten_follows())['added'])

    def test_M1_zero_users_never_adds_or_removes(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW: 'new', ZHOU: 'z'})
        before = self.config_bytes()
        self.write_exclude('new\n')                  # excluded, but the snapshot is empty
        for _ in range(3):
            self.assertEqual('empty_snapshot', self.sync({})['skipped'])
        self.assertEqual(before, self.config_bytes())
        self.assertEqual({NEW: 'new'}, self.load_state()['auto'])

    # M2 -----------------------------------------------------------------
    def flaky_config_read(self, fake, times=1):
        real = xhs_app._read_text
        calls = {'n': 0}

        def flaky(path):
            if path.endswith(xhs_app.URL_CONFIG_NAME) and calls['n'] < times:
                calls['n'] += 1
                return fake(real(path)) if callable(fake) else fake
            return real(path)
        return mock.patch.object(xhs_app, '_read_text', flaky)

    def test_M2_empty_scan_skips_round(self):
        # scen3 / test_B: the scan lands in an in-place writer's truncate-to-write window
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        users = {ZHOU: '周二珂', NAINAI: '奈奈', EVIE: 'Evieee', DOLLY_CC: 'Dolly_吃吃',
                 DOLLY_LAMO: 'Dolly_Lamo拉茉', YEXIAO: '不吃夜宵睡不着'}
        for fake in ('', '﻿', '\n\n'):
            with self.flaky_config_read(fake):
                res = self.sync(users)
            self.assertEqual('config_empty', res['skipped'])
            self.assertEqual([], res['added'])
            self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertEqual(1, sum('空的' in w for w in self.warnings()))     # once per 30 min
        self.assertEqual([], self.sync(users)['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertEqual({}, self.load_state()['auto'])

    def test_M2_partial_scan_skips_round_until_seen_twice(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({ZHOU: 'z'})
        self.assertEqual(len(TEN_LINES), self.load_state()['last_good_line_count'])
        half = lambda text: '\n'.join(text.split('\n')[:2]) + '\n'       # 2 of 8 lines
        with self.flaky_config_read(half):
            res = self.sync({ZHOU: 'z', NAINAI: '奈奈', NEW: 'new'})
        self.assertEqual('config_shrunk', res['skipped'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        # a real big deletion is believed once it is seen on two consecutive syncs
        small = BOM + ('\n'.join(TEN_LINES[:3]) + '\n').encode()
        self.write_config(small)
        self.assertEqual('config_shrunk', self.sync({ZHOU: 'z', NEW: 'new'})['skipped'])
        res = self.sync({ZHOU: 'z', NEW: 'new'})
        self.assertIsNone(res['skipped'])
        self.assertEqual([ZHOU, NEW], sorted(res['added']))
        self.assertEqual(3, self.load_state()['last_good_line_count'])

    def test_M2_append_recheck_knows_short_links(self):
        # the scan misses the short-link line (stale read); the bytes we edit have it
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW2: 'x'})                       # caches the short links
        before = self.config_bytes()
        drop_zhou = lambda text: text.replace('http://xhslink.com/m/3MAakEs7GMX,主播: 周二珂\n', '')
        with self.flaky_config_read(drop_zhou):
            res = self.sync({NEW2: 'x', ZHOU: '周二珂'})
        self.assertEqual([], res['added'])
        self.assertEqual(before, self.config_bytes())
        self.assertNotIn(ZHOU, self.load_state()['auto'])
        self.assertEqual([], [l for l in self.config_lines() if 'user/profile/' + ZHOU in l])

    def test_M2_unknown_short_link_in_fresh_bytes_blocks_appends(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({ZHOU: 'z'})
        self.write_config(TEN_CONFIG + b'http://xhslink.com/m/fresh1,\xe4\xb8\xbb\xe6\x92\xad: f\n')
        self.links.links['/m/fresh1'] = NEW
        strip_fresh = lambda text: text.replace('http://xhslink.com/m/fresh1,主播: f\n', '')
        with self.flaky_config_read(strip_fresh):
            res = self.sync({ZHOU: 'z', NEW: 'new'})
        self.assertEqual([], res['added'])
        self.assertEqual({}, self.load_state()['auto'])
        self.assertEqual([], self.sync({ZHOU: 'z', NEW: 'new'})['added'])   # resolved now: NEW is known
        self.assertEqual(1, len(self.live_lines(NEW, 'fresh1')))

    # M3 -----------------------------------------------------------------
    def test_M3_user_line_for_auto_host_hands_over(self):
        # test_D: the user pastes a share link for a host that was already auto-added
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.links.links['/m/newlink'] = NEW
        self.sync({NEW: 'new', ZHOU: 'z'})
        with open(self.config, 'ab') as f:
            f.write(b'http://xhslink.com/m/newlink,\xe4\xb8\xbb\xe6\x92\xad: new\n')
        self.logger.reset_mock()
        res = self.sync({NEW: 'new', ZHOU: 'z'})
        self.assertEqual([NEW], res['handed_over'])
        for _ in range(3):
            self.sync({NEW: 'new', ZHOU: 'z'})
        self.assertEqual(['http://xhslink.com/m/newlink,主播: new'], self.live_lines('newlink', NEW))
        self.assertIn('#' + profile_line(NEW, 'new'), self.config_lines())
        self.assertEqual({}, self.load_state()['auto'])
        self.assertEqual(['小红书主播new(bb0000000000000000000001)：你已手动配置该主播，已注释掉自动加入的那一行'],
                         self.warnings())
        # unfollow / exclusion never touch the user's line afterwards
        self.write_exclude('new\n')
        for _ in range(3):
            self.sync({ZHOU: 'z'})
        self.assertEqual(['http://xhslink.com/m/newlink,主播: new'], self.live_lines('newlink', NEW))

    def test_M3_other_forms_and_lost_handover_comment(self):
        for user_line in (f'https://www.xiaohongshu.com/livestream/5705?host_id={NEW},主播: new',
                          f'原画,https://www.xiaohongshu.com/user/profile/{NEW}?xsec_token=AB,主播: new'):
            with self.subTest(user_line=user_line):
                self.write_config(TEN_CONFIG)
                self.write_exclude('')
                if os.path.exists(self.state):
                    os.remove(self.state)
                self.sync({NEW: 'new', ZHOU: 'z'})
                with open(self.config, 'ab') as f:
                    f.write((user_line + '\n').encode())
                self.sync({NEW: 'new', ZHOU: 'z'})
                self.assertEqual([user_line], self.live_lines(NEW))
                # a racing in-place write undoes our comment: it is redone
                handed = self.config_bytes()
                self.write_config(handed.replace(('#' + profile_line(NEW, 'new')).encode(),
                                                 profile_line(NEW, 'new').encode()))
                self.sync({NEW: 'new', ZHOU: 'z'})
                self.assertEqual(handed, self.config_bytes())
                # the user deletes their own line again: ours is recorded again
                self.write_config(handed.replace((user_line + '\n').encode(), b''))
                self.assertEqual([NEW], self.sync({NEW: 'new', ZHOU: 'z'})['restored'])
                self.assertEqual([profile_line(NEW, 'new')], self.live_lines(NEW))

    # m4 -----------------------------------------------------------------
    def test_m4_lost_restore_is_redone(self):
        # test_A: the un-comment is clobbered by a writer that read the file earlier
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW: 'new', ZHOU: 'z'})
        self.sync({ZHOU: 'z'})
        self.sync({ZHOU: 'z'})
        commented = self.config_bytes()
        self.assertIn(('#' + profile_line(NEW, 'new')).encode(), commented)
        self.assertEqual([NEW], self.sync({NEW: 'new', ZHOU: 'z'})['restored'])
        self.write_config(commented)
        for _ in range(5):
            self.sync({NEW: 'new', ZHOU: 'z'})
        self.assertEqual([profile_line(NEW, 'new')], self.live_lines(NEW))
        self.assertEqual({NEW: 'new'}, self.load_state()['auto'])
        # after the window a commented line is the user's decision again
        state = self.load_state()
        state['restored'][NEW] = time.time() - xhs_app.FOLLOW_REASSERT_WINDOW - 1
        with open(self.state, 'w', encoding='utf-8') as f:
            json.dump(state, f)
        data = self.config_bytes().replace(profile_line(NEW, 'new').encode(), ('#' + profile_line(NEW, 'new')).encode())
        self.write_config(data)
        for _ in range(3):
            self.sync({NEW: 'new', ZHOU: 'z'})
        self.assertEqual(data, self.config_bytes())
        self.assertEqual({}, self.load_state()['auto'])

    def test_future_timestamp_does_not_open_the_window(self):
        # a restore recorded while the clock was ahead must not keep undoing the user's '#'
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.sync({NEW: 'new', ZHOU: 'z'})
        state = self.load_state()
        state['restored'][NEW] = time.time() + 86400
        with open(self.state, 'w', encoding='utf-8') as f:
            json.dump(state, f)
        data = self.config_bytes().replace(profile_line(NEW, 'new').encode(), ('#' + profile_line(NEW, 'new')).encode())
        self.write_config(data)
        for _ in range(3):
            self.sync({NEW: 'new', ZHOU: 'z'})
        self.assertEqual(data, self.config_bytes())
        self.assertEqual({}, self.load_state()['auto'])

    def test_write_waits_for_a_half_written_file(self):
        # the bytes about to be edited are a prefix of a file main.py is still writing
        self.bootstrap_ten()
        full = self.config_bytes()
        prefix = BOM + ('\n'.join(TEN_LINES[:2]) + '\n').encode('utf-8')
        real, calls = xhs_app._read_bytes, []

        def reads(path):
            calls.append(path)
            return prefix if path == self.config and len(calls) == 1 else real(path)
        with mock.patch.object(xhs_app, '_read_bytes', reads):
            res = self.sync(ten_follows(**{NEW: 'new'}))
        self.assertIn(NEW, res['added'])
        lines = self.config_bytes()
        self.assertTrue(lines.startswith(full))
        self.assertEqual(full + (profile_line(NEW, 'new') + '\n').encode(), lines)
        # a file that stays truncated is never written over
        with mock.patch.object(xhs_app, '_read_bytes', lambda path: prefix if path == self.config else real(path)):
            res = self.sync(ten_follows(**{NEW: 'new', NEW2: 'new2'}))
        self.assertEqual([], res['added'])
        self.assertNotIn(NEW2.encode(), self.config_bytes())

    # m5 -----------------------------------------------------------------
    def test_m5_exclusion_file_read_mid_save(self):
        # test_C: the exclusion list reads as empty while it is being saved in place
        self.bootstrap_ten()
        self.assertEqual(10, self.load_state()['exclude_entries'])
        real = xhs_app._read_text
        flaky = lambda path: '' if path.endswith(xhs_app.EXCLUDE_NAME) else real(path)
        with mock.patch.object(xhs_app, '_read_text', flaky):
            res = self.sync(ten_follows())
        self.assertEqual('exclude_empty', res['skipped'])
        self.assertEqual([], res['added'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        self.assertEqual(1, len(self.warnings()))
        # the next normal read resets the count
        self.assertEqual([], self.sync(ten_follows())['added'])
        self.assertEqual(0, self.load_state()['exclude_empty_seen'])

    def test_m5_missing_exclusion_file_rebootstraps_on_second_sync(self):
        self.bootstrap_ten()
        os.remove(self.exclude)
        res = self.sync(ten_follows(**{NEW: 'new'}))
        self.assertEqual('exclude_missing', res['skipped'])
        self.assertFalse(os.path.exists(self.exclude))
        self.assertEqual(TEN_CONFIG, self.config_bytes())
        res = self.sync(ten_follows(**{NEW: 'new'}))
        self.assertEqual(11, res['bootstrapped'])
        self.assertEqual(TEN_CONFIG, self.config_bytes())

    def test_m5_back_after_one_missing_sync(self):
        self.bootstrap_ten()
        with open(self.exclude, encoding='utf-8') as f:
            text = f.read()
        os.remove(self.exclude)
        self.assertEqual('exclude_missing', self.sync(ten_follows())['skipped'])
        self.write_exclude(text)                      # the editor finished its rename-save
        res = self.sync(ten_follows())
        self.assertIsNone(res['skipped'])
        self.assertIsNone(res['bootstrapped'])
        self.assertEqual([], res['added'])
        self.assertEqual(0, self.load_state()['exclude_missing_seen'])

    # m6 -----------------------------------------------------------------
    def test_m6_only_the_url_field_is_scanned(self):
        # scen1: a nickname that looks like a link
        self.write_config(TEN_CONFIG + f'https://weibo.com/u/1,主播: host_id={NEW2} /user/profile/{NEW2}\n'.encode())
        self.write_exclude('')
        res = self.sync({ZHOU: 'z', NEW: 'xhslink.com/m/abc'})
        self.assertEqual([NEW], res['added'])
        self.assertIn(profile_line(NEW, 'xhslink.com/m/abc'), self.config_lines())
        requests = len(self.links.requests)
        res = self.sync({ZHOU: 'z', NEW: 'xhslink.com/m/abc', NEW2: 'n2'})
        self.assertEqual([], res['unresolved'])
        self.assertEqual([NEW2], res['added'])        # not "known" through the weibo line's nickname
        self.assertEqual(requests, len(self.links.requests))
        self.assertEqual([], [w for w in self.warnings() if '解析失败' in w])

    def test_m6_quality_field_and_name_without_comma(self):
        lines = ['原画,http://xhslink.com/m/5tqRRmITnv4,主播: 奈奈',
                 f'超清，https://www.xiaohongshu.com/user/profile/{NEW}，主播: x',
                 f'https://www.xiaohongshu.com/livestream/1?host_id={NEW2} 主播: y']
        data = BOM + ('\n'.join(lines) + '\n').encode()
        self.write_config(data)
        self.write_exclude('')
        res = self.sync({NAINAI: '奈奈', NEW: 'x', NEW2: 'y'})
        self.assertEqual([], res['added'])
        self.assertEqual(data, self.config_bytes())

    # m7 -----------------------------------------------------------------
    def test_m7_malformed_state_values_are_dropped(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        bad = {'links': {'http://xhslink.com/m/5tqRRmITnv4': 5, 'x': NAINAI},
               'auto': ['nope'], 'missing': {NEW2: 'x'},
               'removed': {NEW2: {'nickname': 3, 'at': 'yesterday'}, 'z': 'bad', MANUAL: {'at': [1]}},
               'restored': {NEW2: 'soon'}, 'last_good_line_count': 'many', 'exclude_entries': -4,
               'exclude_existed': 'yes', 'shrunk_sig': 7}
        with open(self.state, 'w', encoding='utf-8') as f:
            json.dump(bad, f)
        res = self.sync({ZHOU: 'z', NEW: 'new', NEW2: 'n2'})
        self.assertEqual(sorted([NEW, NEW2]), sorted(res['added']))
        self.assertEqual([], [w for w in self.warnings() if '出错' in w])
        state = self.load_state()
        self.assertEqual({'nickname': '', 'reason': '', 'at': 0.0}, state['removed'][MANUAL])
        self.assertNotIn('z', state['removed'])
        self.assertEqual(len(TEN_LINES), state['last_good_line_count'])
        self.assertEqual(NAINAI, state['links']['http://xhslink.com/m/5tqRRmITnv4'])   # int dropped, re-resolved
        # a list where a dict is expected anywhere
        with open(self.state, 'w', encoding='utf-8') as f:
            json.dump([1, 2], f)
        self.assertIsNotNone(self.sync({ZHOU: 'z', NEW: 'new', NEW2: 'n2'}))

    # m8 -----------------------------------------------------------------
    def test_m8_livestream_without_host_id_hint(self):
        self.write_config(TEN_CONFIG + 'https://www.xiaohongshu.com/livestream/570505278677000000,主播: d\n'.encode())
        self.write_exclude('')
        for _ in range(3):
            self.sync({ZHOU: 'z'})
        hints = [w for w in self.warnings() if '不带 host_id' in w]
        self.assertEqual(1, len(hints))
        self.assertIn('livestream/570505278677000000', hints[0])
        self.assertIn('不带 host_id 的直播间链接', xhs_app.EXCLUDE_HEADER)


def page(users):
    return {'success': True, 'code': 0, 'data': {
        'user_list': [{'user_id': uid, 'nickname': name} for uid, name in users.items()],
        'cursor': '', 'has_more': False}}


class SnapshotIntegrationTests(FollowSyncTestCase):
    def use_api(self, users):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json=page(users))

        mock.patch.object(xhs_app, '_make_client',
                          lambda proxy_addr=None: httpx.Client(transport=httpx.MockTransport(handler))).start()
        return requests

    def wait_sync(self):
        thread = xhs_app._sync_thread
        if thread is not None:
            thread.join(10)
            self.assertFalse(thread.is_alive())

    def test_fetch_triggers_sync_in_background(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        requests = self.use_api({ZHOU: '周二珂', NEW: 'new'})
        res = xhs_app.get_following_snapshot(SID, '127.0.0.1:7890')
        self.assertTrue(res['ok'])
        self.wait_sync()
        self.assertIn(profile_line(NEW, 'new'), self.config_lines())
        self.assertEqual(1, len(requests))
        # cache hits do not sync again
        xhs_app._sync_thread = None
        xhs_app.get_following_snapshot(SID)
        self.assertIsNone(xhs_app._sync_thread)

    def test_sync_failure_does_not_break_snapshot(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.use_api({NEW: 'new'})
        with mock.patch.object(xhs_app, '_sync_follows', side_effect=RuntimeError('boom')):
            res = xhs_app.get_following_snapshot(SID)
            self.wait_sync()
        self.assertTrue(res['ok'])
        self.assertIn(NEW, res['users'])
        self.assertFalse(xhs_app._sync_lock.locked())
        with mock.patch.object(xhs_app.threading, 'Thread', side_effect=RuntimeError('no threads')):
            xhs_app._state.snapshot_mono -= xhs_app.CACHE_TTL + 1
            self.assertTrue(xhs_app.get_following_snapshot(SID)['ok'])

    def test_slow_sync_does_not_block_waiters(self):
        self.write_config(TEN_CONFIG)
        self.write_exclude('')
        self.use_api({NEW: 'new'})
        gate = threading.Event()
        with mock.patch.object(xhs_app, '_sync_follows', side_effect=lambda *a: gate.wait(5)):
            started = time.monotonic()
            self.assertTrue(xhs_app.get_following_snapshot(SID)['ok'])
            self.assertTrue(xhs_app.get_following_snapshot(SID)['ok'])
            self.assertLess(time.monotonic() - started, 2)
            gate.set()
            self.wait_sync()

    def test_failed_fetch_does_not_sync(self):
        self.write_config(TEN_CONFIG)
        mock.patch.object(xhs_app, '_make_client', lambda proxy_addr=None: httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(500)))).start()
        self.assertFalse(xhs_app.get_following_snapshot(SID)['ok'])
        self.assertIsNone(xhs_app._sync_thread)
        self.assertEqual(['URL_config.ini'], os.listdir(self.dir))


if __name__ == '__main__':
    unittest.main()
