import asyncio
import json
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import httpx

from src import spider, xhs_app


SID = 'session.1700000000000000000001'
SID2 = 'session.1700000000000000000002'
HOST = '65ef00000000000000000001'
OTHER = '65ef00000000000000000002'

# Verbatim copy of get_xhs_stream_url as deployed on ten before this change
# (the reference for "no sid => old behaviour").
OLD_XHS_SOURCE = r'''
@trace_error_decorator
async def get_xhs_stream_url(url: str, proxy_addr: OptionalStr = None, cookies: OptionalStr = None) -> dict:
    headers = {
        'User-Agent': 'ios/7.830 (ios 17.0; ; iPhone 15 (A2846/A3089/A3090/A3092))',
        'xy-common-params': 'platform=iOS&sid=session.1722166379345546829388',
        'referer': 'https://app.xhs.cn/',
    }
    if cookies:
        headers['Cookie'] = cookies

    if "xhslink.com" in url:
        url = await async_req(url, proxy_addr=proxy_addr, headers=headers, redirect_url=True)

    host_id = get_params(url, "host_id")
    user_id = re.search("/user/profile/(.*?)(?=/|\\?|$)", url)
    user_id = user_id.group(1) if user_id else host_id
    result = {"anchor_name": '', "is_live": False}
    html_str = await async_req(url, proxy_addr=proxy_addr, headers=headers)
    match_data = re.search("<script>window.__INITIAL_STATE__=(.*?)</script>", html_str)

    if match_data:
        json_str = match_data.group(1).replace("undefined", "null")
        json_data = json.loads(json_str)

        if json_data.get("liveStream"):
            stream_data = json_data["liveStream"]
            if stream_data.get("liveStatus") == "success":
                room_info = stream_data["roomData"]["roomInfo"]
                title = room_info.get("roomTitle")
                if title and "回放" not in title:
                    live_link = room_info["deeplink"]
                    anchor_name = get_params(live_link, "host_nickname")
                    flv_url = get_params(live_link, "flvUrl")
                    room_id = flv_url.split('live/')[1].split('.')[0]
                    flv_url = f"http://live-source-play.xhscdn.com/live/{room_id}.flv"
                    m3u8_url = flv_url.replace('.flv', '.m3u8')
                    result |= {
                        "anchor_name": anchor_name,
                        "is_live": True,
                        "title": title,
                        "flv_url": flv_url,
                        "m3u8_url": m3u8_url,
                        'record_url': flv_url
                    }
                    return result

    profile_url = f"https://www.xiaohongshu.com/user/profile/{user_id}"
    html_str = await async_req(profile_url, proxy_addr=proxy_addr, headers=headers)
    anchor_name = re.search("<title>@(.*?) 的个人主页</title>", html_str)
    if anchor_name:
        result["anchor_name"] = anchor_name.group(1)

    return result
'''


def load_old_function(fake_req):
    namespace = dict(vars(spider))
    namespace['async_req'] = fake_req
    exec(OLD_XHS_SOURCE, namespace)
    return namespace['get_xhs_stream_url']


def live_block(room_id='569001', stream_id=None, title='今晚聊天', status=2, with_link=True):
    stream_id = stream_id or room_id
    block = {
        'live_status': status,
        'room_id': room_id,
        'start_time': 1760000000000,
        'room_extra_info': json.dumps({'live_title': title}, ensure_ascii=False),
    }
    if with_link:
        flv = f'http://live-source-play.xhscdn.com/live/{stream_id}.flv?a=1'
        block['live_link'] = 'xhsdiscover://live_room?flvUrl=' + urllib.parse.quote(flv, safe='')
    return block


def user(user_id, nickname, live=None):
    item = {'user_id': user_id, 'nickname': nickname}
    if live is not None:
        item['live'] = live
    return item


def page(users, cursor='', has_more=False):
    return {'success': True, 'code': 0, 'data': {'user_list': users, 'cursor': cursor, 'has_more': has_more}}


class MockApi:
    """httpx.MockTransport backend for the followings API."""

    def __init__(self, responder):
        self.responder = responder
        self.requests = []
        self.lock = threading.Lock()

    def handler(self, request):
        with self.lock:
            self.requests.append(request)
        return self.responder(request)

    def client(self, proxy_addr=None):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def json_response(data, status=200):
    return httpx.Response(status, content=json.dumps(data, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json'})


class AppTestCase(unittest.TestCase):
    def setUp(self):
        xhs_app.reset_state()
        spider._xhs_link_cache.clear()
        self.logger = mock.patch.object(xhs_app, 'logger').start()
        mock.patch.object(xhs_app, 'PAGE_DELAY', 0).start()
        # 关注即录制 has its own tests (test_xhs_follow_sync); never touch the repo's config here
        mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', False).start()
        mock.patch.object(xhs_app, 'FOLLOW_CONFIG_DIR', '/nonexistent/xhs-test-config').start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(xhs_app.reset_state)

    def use_api(self, responder):
        api = MockApi(responder)
        mock.patch.object(xhs_app, '_make_client', api.client).start()
        return api

    def warnings(self):
        return [call.args[0] for call in self.logger.warning.call_args_list]


class ParseSidTests(unittest.TestCase):
    def test_variants(self):
        template = xhs_app.COMMON_PARAMS_TEMPLATE.format(sid=SID, t=1760000000)
        cases = [
            SID,
            f'  {SID}\n',
            f'sid={SID}',
            template,
            f'xy-common-params: {template}',
            f'https://edith.xiaohongshu.com/api/sns/v2/user/followings/self?cursor=&order=2&sid={SID}&t=1',
            'https://example.com/x?xy-common-params=' + urllib.parse.quote(template, safe=''),
            urllib.parse.quote(urllib.parse.quote(f'sid={SID}', safe=''), safe=''),
            f'a1=xyz; sid={SID}; webId=abc',
            f'{{"xy-common-params": "{template}"}}',
        ]
        for value in cases:
            with self.subTest(value=value[:40]):
                self.assertEqual(SID, xhs_app.parse_sid(value))

    def test_no_sid(self):
        for value in (None, '', '   ', 'session', 'session.', 'web_session=040069b5f3a1; a1=x',
                      'sid=abc', 'mysession.123', 12345, b'session.1'):
            with self.subTest(value=value):
                self.assertEqual('', xhs_app.parse_sid(value))


class ParseUserTests(unittest.TestCase):
    def test_live_with_room_and_title(self):
        info = xhs_app.parse_user(user(HOST, '奈奈', live_block('569001', stream_id='569001_x')))
        self.assertEqual({
            'nickname': '奈奈', 'is_live': True, 'room_id': '569001', 'stream_id': '569001_x',
            'flv_url': 'http://live-source-play.xhscdn.com/live/569001_x.flv?a=1',
            'title': '今晚聊天', 'start_time': 1760000000000,
        }, info)

    def test_string_status_and_flv_only_room_id(self):
        block = live_block('', stream_id='777888', status='2')
        info = xhs_app.parse_user(user(HOST, 'a', block))
        self.assertTrue(info['is_live'])
        self.assertEqual('777888', info['room_id'])
        self.assertEqual('777888', info['stream_id'])

    def test_not_live(self):
        cases = [
            None, {}, live_block(status=1), live_block(status='x'), live_block(status=None),
            live_block('', with_link=False),
        ]
        for block in cases:
            with self.subTest(block=block):
                item = user(HOST, '奈奈', block) if block is not None else user(HOST, '奈奈')
                info = xhs_app.parse_user(item)
                self.assertFalse(info['is_live'])
                self.assertEqual('奈奈', info['nickname'])
                self.assertEqual('', info['room_id'])

    def test_live_without_room_is_flagged(self):
        info = xhs_app.parse_user(user(HOST, '奈奈', live_block('', with_link=False)))
        self.assertFalse(info['is_live'])
        self.assertTrue(info.get('live_unparsed'))
        self.assertNotIn('live_unparsed', xhs_app.parse_user(user(HOST, '奈奈', live_block(status=1))))

    def test_title_missing_or_broken(self):
        for extra in (None, '', '{broken', json.dumps({'live_title': ''}), json.dumps([1]), {'live_title': 'd'}):
            block = live_block()
            block['room_extra_info'] = extra
            info = xhs_app.parse_user(user(HOST, 'a', block))
            self.assertTrue(info['is_live'])
            self.assertEqual('d' if isinstance(extra, dict) else '', info['title'])


class SnapshotTests(AppTestCase):
    def test_pagination_dedupe_and_headers(self):
        def responder(request):
            cursor = request.url.params.get('cursor')
            if cursor == '':
                return json_response(page([user('A', 'a'), user('B', 'b1', live_block('1'))], 'c1', True))
            if cursor == 'c1':
                return json_response(page([user('B', 'b2'), user('C', 'c'), user(None, 'x')], 'c2', False))
            return json_response({}, 500)

        api = self.use_api(responder)
        snap = xhs_app.get_following_snapshot(SID)
        self.assertTrue(snap['ok'])
        self.assertEqual('ok', snap['kind'])
        self.assertTrue(snap['complete'])
        self.assertEqual({'A', 'B', 'C'}, set(snap['users']))
        self.assertEqual('b1', snap['users']['B']['nickname'])
        self.assertTrue(snap['users']['B']['is_live'])
        self.assertIsInstance(snap['fetched_at'], float)
        self.assertEqual(2, len(api.requests))
        req = api.requests[0]
        self.assertEqual('edith.xiaohongshu.com', req.url.host)
        self.assertEqual('/api/sns/v2/user/followings/self', req.url.path)
        self.assertEqual('2', req.url.params['order'])
        self.assertEqual('94', req.headers['xy-direction'])
        self.assertEqual('point=1185&fs=0', req.headers['xy-scene'])
        self.assertIn('platform=iOS&version=9.46', req.headers['xy-platform-info'])
        params = urllib.parse.parse_qs(req.headers['xy-common-params'])
        self.assertEqual([SID], params['sid'])
        self.assertLess(abs(int(params['t'][0]) - time.time()), 5)
        self.assertNotIn('cookie', req.headers)

    def test_max_pages(self):
        counter = iter(range(100))
        api = self.use_api(lambda r: json_response(page([user(f'U{next(counter)}', 'x')], f'c{len(api.requests)}', True)))
        snap = xhs_app.get_following_snapshot(SID)
        self.assertTrue(snap['ok'])
        self.assertFalse(snap['complete'])
        self.assertEqual(xhs_app.MAX_PAGES, len(api.requests))

    def test_six_threads_share_one_fetch(self):
        def responder(request):
            time.sleep(0.3)
            return json_response(page([user(HOST, '奈奈', live_block())]))

        api = self.use_api(responder)
        results = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(xhs_app.get_following_snapshot(SID))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(6, len(results))
        self.assertTrue(all(r['ok'] for r in results))
        self.assertEqual(1, len(api.requests))
        # still cached within the TTL
        xhs_app.get_following_snapshot(SID)
        self.assertEqual(1, len(api.requests))
        # callers get copies
        results[0]['users'].clear()
        self.assertIn(HOST, xhs_app.get_following_snapshot(SID)['users'])
        # expired -> one new fetch
        xhs_app._state.snapshot_mono -= xhs_app.CACHE_TTL + 1
        xhs_app.get_following_snapshot(SID)
        self.assertEqual(2, len(api.requests))

    def test_auth_pauses_warns_once_and_new_sid_resumes(self):
        mode = {'expired': True}

        def responder(request):
            if mode['expired']:
                return json_response({'success': False, 'code': -100, 'msg': '登录已过期'})
            return json_response(page([user(HOST, '奈奈')]))

        api = self.use_api(responder)
        first = xhs_app.get_following_snapshot(SID)
        self.assertFalse(first['ok'])
        self.assertEqual('auth', first['kind'])
        self.assertEqual(1, len(api.requests))
        for _ in range(5):
            again = xhs_app.get_following_snapshot(SID)
            self.assertEqual('paused', again['kind'])
            self.assertFalse(again['ok'])
        self.assertEqual(1, len(api.requests))
        warnings = self.warnings()
        self.assertEqual(1, len(warnings))
        self.assertIn('登录已过期', warnings[0])
        self.assertIn('小红书cookie', warnings[0])
        self.assertNotIn(SID, warnings[0])
        # pause expired, still expired: retried but no second warning within 30 min
        xhs_app._state.auth_pause_until = 0
        self.assertEqual('auth', xhs_app.get_following_snapshot(SID)['kind'])
        self.assertEqual(2, len(api.requests))
        self.assertEqual(1, len(self.warnings()))
        # new sid: immediate retry
        mode['expired'] = False
        resumed = xhs_app.get_following_snapshot(SID2)
        self.assertTrue(resumed['ok'])
        self.assertEqual(3, len(api.requests))
        self.assertIn(SID2, api.requests[-1].headers['xy-common-params'])

    def test_auth_by_code_only(self):
        self.use_api(lambda r: json_response({'success': False, 'code': -101, 'msg': 'x'}))
        self.assertEqual('auth', xhs_app.get_following_snapshot(SID)['kind'])

    def test_risk_backoff(self):
        status = {'code': 461}

        def responder(request):
            if status['code'] != 200:
                return httpx.Response(status['code'], text='')
            return json_response(page([]))

        api = self.use_api(responder)
        first = xhs_app.get_following_snapshot(SID)
        self.assertEqual('http', first['kind'])
        self.assertIn('461', first['msg'])
        delay = xhs_app._state.backoff_until - time.monotonic()
        self.assertAlmostEqual(600, delay, delta=5)
        self.assertEqual('paused', xhs_app.get_following_snapshot(SID)['kind'])
        self.assertEqual(1, len(api.requests))
        expected = [1200, 2400, 4800, 7200, 7200]
        status['code'] = 471
        for want in expected:
            xhs_app._state.backoff_until = 0
            self.assertEqual('http', xhs_app.get_following_snapshot(SID)['kind'])
            self.assertAlmostEqual(want, xhs_app._state.backoff_until - time.monotonic(), delta=5)
        self.assertEqual(1, len(self.warnings()))
        self.assertNotIn(SID, self.warnings()[0])
        # a new sid does not lift a risk backoff
        self.assertEqual('paused', xhs_app.get_following_snapshot(SID2)['kind'])
        # success resets the backoff
        status['code'] = 200
        xhs_app._state.backoff_until = 0
        self.assertTrue(xhs_app.get_following_snapshot(SID2)['ok'])
        self.assertEqual(0, xhs_app._state.risk_level)
        self.assertEqual(0, xhs_app._state.backoff_until)

    def test_non_200_and_captcha_bodies(self):
        bodies = [
            httpx.Response(500, text='oops'),
            httpx.Response(200, text='<html>请完成安全验证 captcha</html>'),
            httpx.Response(200, text='not json'),
            json_response({'success': False, 'code': 300011, 'msg': '当前账号存在异常'}),
            json_response(['x']),
        ]
        for body in bodies:
            with self.subTest(body=body.text[:20]):
                xhs_app.reset_state()
                self.use_api(lambda r, b=body: b)
                res = xhs_app.get_following_snapshot(SID)
                self.assertFalse(res['ok'])
                self.assertEqual('http', res['kind'])
                self.assertGreater(xhs_app._state.backoff_until, time.monotonic() + 500)

    def test_network_error(self):
        def responder(request):
            raise httpx.ConnectError('boom', request=request)

        api = self.use_api(responder)
        res = xhs_app.get_following_snapshot(SID)
        self.assertEqual('error', res['kind'])
        self.assertAlmostEqual(120, xhs_app._state.backoff_until - time.monotonic(), delta=5)
        self.assertEqual('paused', xhs_app.get_following_snapshot(SID)['kind'])
        xhs_app._state.backoff_until = 0
        self.assertEqual('error', xhs_app.get_following_snapshot(SID)['kind'])
        self.assertEqual(2, len(api.requests))
        self.assertEqual(1, len(self.warnings()))

    def test_never_raises(self):
        mock.patch.object(xhs_app, '_make_client', side_effect=RuntimeError('x')).start()
        self.assertEqual('error', xhs_app.get_following_snapshot(SID)['kind'])
        self.assertFalse(xhs_app._state.in_flight)
        mock.patch.object(xhs_app, '_get_snapshot', side_effect=ValueError('y')).start()
        self.assertEqual('error', xhs_app.get_following_snapshot(SID)['kind'])
        self.assertEqual('error', xhs_app.get_following_snapshot('')['kind'])

    def test_no_sid_no_request(self):
        api = self.use_api(lambda r: json_response(page([])))
        res = xhs_app.get_following_snapshot('web_session=abc')
        self.assertFalse(res['ok'])
        self.assertEqual(0, len(api.requests))

    def test_not_followed_warning_rate_limited(self):
        self.assertTrue(xhs_app.warn_not_followed(HOST))
        self.assertFalse(xhs_app.warn_not_followed(HOST))
        self.assertTrue(xhs_app.warn_not_followed(OTHER))
        self.assertEqual(2, len(self.warnings()))
        self.assertIn(HOST, self.warnings()[0])
        xhs_app._not_followed_warned[('not_followed', HOST)] -= xhs_app.NOT_FOLLOWED_WARN_INTERVAL + 1
        self.assertTrue(xhs_app.warn_not_followed(HOST))


class PollTests(AppTestCase):
    """poll_followings: main.py's loop keeps 关注即录制 going with no 小红书 line configured."""

    def setUp(self):
        super().setUp()
        mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', True).start()
        self.calls = []
        self.release = threading.Event()
        self.release.set()

        def fake_snapshot(sid, proxy_addr=None):
            self.calls.append((sid, proxy_addr))
            self.release.wait(5)
            return {'ok': True}

        mock.patch.object(xhs_app, 'get_following_snapshot', fake_snapshot).start()

    def join(self):
        xhs_app._poll_thread.join(5)
        self.assertFalse(xhs_app._poll_thread.is_alive())

    def test_needs_sid_and_follow_sync(self):
        self.assertFalse(xhs_app.poll_followings(''))
        self.assertFalse(xhs_app.poll_followings('web_session=abc'))
        with mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', False):
            self.assertFalse(xhs_app.poll_followings(SID))
        self.assertEqual([], self.calls)

    def test_once_per_interval_new_sid_at_once(self):
        self.assertTrue(xhs_app.poll_followings(f'sid={SID}&t=1', 'http://proxy:1'))
        self.join()
        self.assertEqual([(SID, 'http://proxy:1')], self.calls)
        self.assertFalse(xhs_app.poll_followings(SID))      # within FOLLOW_POLL_INTERVAL
        self.assertTrue(xhs_app.poll_followings(SID2))      # a new sid does not wait
        self.join()
        self.assertFalse(xhs_app.poll_followings(SID2))
        xhs_app._poll_last -= xhs_app.FOLLOW_POLL_INTERVAL + 1
        self.assertTrue(xhs_app.poll_followings(SID2))
        self.join()
        self.assertEqual([SID, SID2, SID2], [sid for sid, _ in self.calls])

    def test_never_two_at_once(self):
        self.release.clear()
        self.assertTrue(xhs_app.poll_followings(SID))
        self.assertFalse(xhs_app.poll_followings(SID2))     # even a new sid waits for the running poll
        self.release.set()
        self.join()
        self.assertTrue(xhs_app.poll_followings(SID2))
        self.join()
        self.assertEqual([SID, SID2], [sid for sid, _ in self.calls])

    def test_never_raises(self):
        with mock.patch.object(xhs_app.threading, 'Thread', side_effect=RuntimeError('x')):
            self.assertFalse(xhs_app.poll_followings(SID))
        self.assertTrue(xhs_app.poll_followings(SID))       # a failed start does not count as a poll
        self.join()

    def test_shares_snapshot_cache_with_recorder_threads(self):
        mock.patch.stopall()
        AppTestCase.setUp(self)
        mock.patch.object(xhs_app, 'FOLLOW_SYNC_ENABLED', True).start()
        sync = mock.patch.object(xhs_app, '_start_follow_sync').start()
        api = self.use_api(lambda r: json_response(page([user(HOST, '奈奈')])))
        self.assertTrue(xhs_app.poll_followings(SID))
        self.join()
        self.assertEqual(1, len(api.requests))
        sync.assert_called_once()                            # a stored snapshot starts the follow sync
        self.assertIn(HOST, xhs_app.get_following_snapshot(SID)['users'])
        self.assertEqual(1, len(api.requests))               # served from the shared cache


ROOM_URL = f'https://www.xiaohongshu.com/livestream/569000?host_id={HOST}'
PROFILE_URL = f'https://www.xiaohongshu.com/user/profile/{HOST}'
SHORT_URL = 'http://xhslink.com/m/AbCdEf'
SHORT_PROFILE = 'http://xhslink.com/o/XyZ'


def room_page(live=True, nickname='奈奈', stream='569999', title='直播中'):
    deeplink = ('xhsdiscover://live?host_nickname=' + urllib.parse.quote(nickname) + '&flvUrl='
                + urllib.parse.quote(f'http://live-source-play.xhscdn.com/live/{stream}.flv', safe=''))
    state = {'liveStream': {
        'liveStatus': 'success' if live else 'fail',
        'roomData': {'hostInfo': {'nickName': nickname},
                     'roomInfo': {'roomTitle': title, 'deeplink': deeplink, 'roomId': 1}},
    }}
    return f'<html><script>window.__INITIAL_STATE__={json.dumps(state, ensure_ascii=False)}</script></html>'


class FakeWeb:
    def __init__(self, pages, redirects=None):
        self.pages = pages
        self.redirects = redirects or {}
        self.calls = []

    async def __call__(self, url, proxy_addr=None, headers=None, redirect_url=False, **kwargs):
        self.calls.append((url, proxy_addr, dict(headers or {}), redirect_url))
        if redirect_url:
            return self.redirects.get(url, 'ConnectError: failed')
        return self.pages.get(url, '<html></html>')


def snapshot(users, ok=True, complete=True, kind='ok'):
    return {'ok': ok, 'kind': kind, 'msg': '', 'users': users, 'complete': complete, 'fetched_at': 1.0}


def snap_user(nickname='奈奈', live=True, stream='S1', title='标题'):
    return {'nickname': nickname, 'is_live': live, 'room_id': stream if live else '',
            'stream_id': stream if live else '', 'flv_url': '', 'title': title if live else '', 'start_time': ''}


class SpiderTests(AppTestCase):
    def run_new(self, web, url, cookies, proxy='127.0.0.1:7890'):
        with mock.patch.object(spider, 'async_req', web):
            return asyncio.run(spider.get_xhs_stream_url(url, proxy_addr=proxy, cookies=cookies))

    def run_old(self, web, url, cookies, proxy='127.0.0.1:7890'):
        return asyncio.run(load_old_function(web)(url, proxy_addr=proxy, cookies=cookies))

    def patch_snapshot(self, snap):
        return mock.patch.object(xhs_app, 'get_following_snapshot', return_value=snap).start()

    def default_web(self):
        return FakeWeb({ROOM_URL: room_page(live=False),
                        PROFILE_URL: '<title>@奈奈 的个人主页</title>'},
                       {SHORT_URL: ROOM_URL, SHORT_PROFILE: PROFILE_URL})

    def test_live_from_snapshot(self):
        get = self.patch_snapshot(snapshot({HOST: snap_user()}))
        web = self.default_web()
        res = self.run_new(web, SHORT_URL, SID)
        self.assertEqual({
            'anchor_name': '奈奈', 'is_live': True, 'title': '标题',
            'flv_url': 'http://live-source-play.xhscdn.com/live/S1.flv',
            'm3u8_url': 'http://live-source-play.xhscdn.com/live/S1.m3u8',
            'record_url': 'http://live-source-play.xhscdn.com/live/S1.flv',
        }, res)
        get.assert_called_once_with(SID, '127.0.0.1:7890')
        self.assertEqual([SHORT_URL], [c[0] for c in web.calls])  # only the short-link resolution
        self.assertNotIn('Cookie', web.calls[0][2])

    def test_live_from_snapshot_without_nickname(self):
        self.patch_snapshot(snapshot({HOST: snap_user(nickname='', title='')}))
        res = self.run_new(self.default_web(), PROFILE_URL, f'sid={SID}')
        self.assertTrue(res['is_live'])
        self.assertTrue(res['anchor_name'])
        self.assertEqual('', res['title'])

    def test_not_live_from_snapshot(self):
        self.patch_snapshot(snapshot({HOST: snap_user(live=False)}))
        web = self.default_web()
        res = self.run_new(web, ROOM_URL, SID)
        self.assertEqual({'anchor_name': '奈奈', 'is_live': False}, res)
        self.assertEqual([], web.calls)

    def test_live_but_unparsed_falls_back_and_warns_once(self):
        unparsed = dict(snap_user(live=False), live_unparsed=True)
        self.patch_snapshot(snapshot({HOST: unparsed}))
        for _ in range(3):
            web = self.default_web()
            res = self.run_new(web, ROOM_URL, SID)
            self.assertEqual(self.run_old(self.default_web(), ROOM_URL, ''), res)
            self.assertTrue(web.calls)
        warned = [w for w in self.warnings() if HOST in w]
        self.assertEqual(1, len(warned))
        self.assertIn('取不到直播间号', warned[0])
        self.assertFalse([w for w in self.warnings() if '未关注' in w])

    def test_end_to_end_with_mock_api(self):
        api = self.use_api(lambda r: json_response(page([user(HOST, '奈奈', live_block('569001', title='hi'))])))
        web = self.default_web()
        res = self.run_new(web, PROFILE_URL, SID)
        self.assertEqual('http://live-source-play.xhscdn.com/live/569001.flv', res['record_url'])
        self.assertEqual(('奈奈', 'hi'), (res['anchor_name'], res['title']))
        self.assertEqual([], web.calls)
        self.assertEqual(1, len(api.requests))

    def test_host_not_followed_falls_back_and_warns_once(self):
        self.patch_snapshot(snapshot({OTHER: snap_user()}))
        for _ in range(3):
            web = self.default_web()
            spider._xhs_link_cache.clear()
            res = self.run_new(web, SHORT_URL, SID)
            old_web = self.default_web()
            self.assertEqual(self.run_old(old_web, SHORT_URL, ''), res)
            self.assertEqual(old_web.calls, web.calls)
        self.assertEqual({'anchor_name': '奈奈', 'is_live': False}, res)
        warnings = self.warnings()
        self.assertEqual(1, len(warnings))
        self.assertIn(HOST, warnings[0])

    def test_incomplete_snapshot_does_not_warn(self):
        self.patch_snapshot(snapshot({OTHER: snap_user()}, complete=False))
        self.run_new(self.default_web(), ROOM_URL, SID)
        self.assertEqual([], self.warnings())

    def scenarios(self):
        live_web = lambda: FakeWeb({ROOM_URL: room_page(live=True)}, {SHORT_URL: ROOM_URL})
        replay_web = lambda: FakeWeb({ROOM_URL: room_page(live=True, title='直播回放'),
                                      PROFILE_URL: '<title>@奈奈 的个人主页</title>'}, {SHORT_URL: ROOM_URL})
        dead_web = lambda: FakeWeb({}, {})
        return [
            ('room live', ROOM_URL, live_web),
            ('short live', SHORT_URL, live_web),
            ('short not live', SHORT_URL, self.default_web),
            ('short profile', SHORT_PROFILE, self.default_web),
            ('profile', PROFILE_URL, self.default_web),
            ('replay', ROOM_URL, replay_web),
            ('resolution failed', SHORT_URL, dead_web),
        ]

    def test_no_sid_identical_to_old(self):
        api = self.use_api(lambda r: json_response(page([])))
        for cookies in ('', None, 'web_session=040069abc; a1=xyz'):
            for name, url, make_web in self.scenarios():
                with self.subTest(cookies=cookies, scenario=name):
                    spider._xhs_link_cache.clear()
                    new_web, old_web = make_web(), make_web()
                    self.assertEqual(self.run_old(old_web, url, cookies), self.run_new(new_web, url, cookies))
                    self.assertEqual(old_web.calls, new_web.calls)
        self.assertEqual(0, len(api.requests))

    def test_snapshot_not_ok_old_behaviour_without_sid(self):
        for kind in ('auth', 'paused', 'http', 'error'):
            self.patch_snapshot(snapshot({HOST: snap_user()}, ok=False, kind=kind))
            for name, url, make_web in self.scenarios():
                with self.subTest(kind=kind, scenario=name):
                    spider._xhs_link_cache.clear()
                    new_web, old_web = make_web(), make_web()
                    res = self.run_new(new_web, url, f'a=b; sid={SID}')
                    self.assertEqual(self.run_old(old_web, url, ''), res)
                    self.assertEqual(old_web.calls, new_web.calls)
                    for call in new_web.calls:
                        self.assertNotIn('Cookie', call[2])
                        self.assertNotIn(SID, json.dumps(call, ensure_ascii=False))

    def test_old_path_live_without_host_nickname_keeps_anchor(self):
        page_html = room_page(live=True).replace('host_nickname=', 'x=')
        web = FakeWeb({ROOM_URL: page_html})
        res = self.run_new(web, ROOM_URL, '')
        self.assertTrue(res['is_live'])
        self.assertEqual('奈奈', res['anchor_name'])

    def test_xhslink_resolution_cache(self):
        self.patch_snapshot(snapshot({}, ok=False, kind='paused'))
        web = self.default_web()
        for _ in range(3):
            self.assertEqual({'anchor_name': '奈奈', 'is_live': False}, self.run_new(web, SHORT_URL, SID))
        self.assertEqual(1, sum(1 for c in web.calls if c[3]))
        # expires after the TTL
        resolved, host_id, ts = spider._xhs_link_cache[SHORT_URL]
        self.assertEqual((ROOM_URL, HOST), (resolved, host_id))
        spider._xhs_link_cache[SHORT_URL] = (resolved, host_id, ts - spider.XHS_LINK_CACHE_TTL - 1)
        self.run_new(web, SHORT_URL, SID)
        self.assertEqual(2, sum(1 for c in web.calls if c[3]))

    def test_xhslink_failures_not_cached_and_stale_entry_dropped(self):
        web = FakeWeb({}, {})
        self.run_new(web, SHORT_URL, '')
        self.run_new(web, SHORT_URL, '')
        self.assertEqual(2, sum(1 for c in web.calls if c[3]))
        self.assertNotIn(SHORT_URL, spider._xhs_link_cache)
        # cached resolution whose pages no longer yield a name is dropped
        spider._xhs_link_cache[SHORT_URL] = (ROOM_URL, HOST, time.monotonic())
        self.run_new(FakeWeb({}, {}), SHORT_URL, '')
        self.assertNotIn(SHORT_URL, spider._xhs_link_cache)


if __name__ == '__main__':
    unittest.main()
