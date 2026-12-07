import asyncio
import json
import unittest
from unittest import mock

import httpx

from src import spider
from src.weibo_session import WeiboSession, parse_cookie_header, parse_json_object


PROFILE_URL = 'https://weibo.com/ajax/statuses/mymblog?uid=7755809622&page=1&feature=0'
REFERER = 'https://weibo.com/u/7755809622'


def json_response(data: dict, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        content=json.dumps(data).encode(),
        headers={'Content-Type': 'application/json', **(headers or {})},
    )


class WeiboSessionTests(unittest.TestCase):
    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    def test_parse_cookie_header_preserves_special_characters(self):
        cookies = parse_cookie_header('SUB=a=b%2Fc; XSRF-TOKEN=x%20y; empty=')

        self.assertEqual('a=b%2Fc', cookies['SUB'])
        self.assertEqual('x%20y', cookies['XSRF-TOKEN'])
        self.assertEqual('', cookies['empty'])

    def test_parse_json_object_accepts_anti_xssi_prefix(self):
        self.assertEqual(
            {'data': {'list': []}},
            parse_json_object('for (;;); {"data":{"list":[]}}'),
        )

    def test_valid_json_request_keeps_unchanged_cookies(self):
        async def scenario():
            async def handler(request):
                self.assertIn('SUB=long-token', request.headers['cookie'])
                return json_response({'data': {'list': []}})

            transport = httpx.MockTransport(handler)
            async with WeiboSession(
                    'SUB=long-token; WBPSESS=current-session', transport=transport
            ) as session:
                data = await session.get_json(PROFILE_URL, REFERER)
                self.assertEqual({'data': {'list': []}}, data)
                self.assertIsNone(session.changed_cookie_header())

        self.run_async(scenario())

    def test_natural_set_cookie_is_merged(self):
        async def scenario():
            async def handler(request):
                return json_response(
                    {'data': {'list': []}},
                    {'Set-Cookie': 'XSRF-TOKEN=new%20token; Path=/; Domain=weibo.com; Secure'}
                )

            transport = httpx.MockTransport(handler)
            async with WeiboSession(
                    'SUB=long-token; XSRF-TOKEN=old-token', transport=transport
            ) as session:
                self.assertIsNotNone(await session.get_json(PROFILE_URL, REFERER))
                updated = parse_cookie_header(session.changed_cookie_header())
                self.assertEqual('long-token', updated['SUB'])
                self.assertEqual('new%20token', updated['XSRF-TOKEN'])

        self.run_async(scenario())

    def test_refresh_replaces_session_and_validates_json(self):
        async def scenario():
            requests = []

            async def handler(request):
                requests.append((str(request.url), request.headers.get('cookie', '')))
                if request.url == httpx.URL('https://weibo.com/'):
                    self.assertNotIn('WBPSESS=', request.headers.get('cookie', ''))
                    return httpx.Response(
                        200,
                        headers={
                            'Set-Cookie': (
                                'WBPSESS=refreshed-session; Path=/; Domain=weibo.com; '
                                'Secure; HttpOnly'
                            )
                        },
                    )
                return json_response({'data': {'list': []}})

            transport = httpx.MockTransport(handler)
            async with WeiboSession(
                    'SUB=long-token; WBPSESS=expired-session', transport=transport
            ) as session:
                self.assertTrue(await session.refresh(PROFILE_URL, REFERER))
                updated = parse_cookie_header(session.changed_cookie_header())
                self.assertEqual('refreshed-session', updated['WBPSESS'])
                self.assertEqual(2, len(requests))
                self.assertIn('WBPSESS=refreshed-session', requests[1][1])

        self.run_async(scenario())

    def test_refresh_without_sub_does_not_send_request(self):
        async def scenario():
            request_count = 0

            async def handler(request):
                nonlocal request_count
                request_count += 1
                return httpx.Response(500)

            async with WeiboSession(
                    'WBPSESS=expired-session', transport=httpx.MockTransport(handler)
            ) as session:
                self.assertFalse(await session.refresh(PROFILE_URL, REFERER))
                self.assertEqual(0, request_count)

        self.run_async(scenario())

    def test_refresh_requires_new_session_cookie(self):
        async def scenario():
            async def handler(request):
                return httpx.Response(200)

            async with WeiboSession(
                    'SUB=long-token; WBPSESS=expired-session',
                    transport=httpx.MockTransport(handler)
            ) as session:
                self.assertFalse(await session.refresh(PROFILE_URL, REFERER))

        self.run_async(scenario())

    def test_refresh_rejects_non_json_validation(self):
        async def scenario():
            async def handler(request):
                if request.url == httpx.URL('https://weibo.com/'):
                    return httpx.Response(
                        200,
                        headers={
                            'Set-Cookie': 'WBPSESS=refreshed-session; Path=/; Domain=weibo.com'
                        },
                    )
                return httpx.Response(200, text='<html>login required</html>')

            async with WeiboSession(
                    'SUB=long-token; WBPSESS=expired-session',
                    transport=httpx.MockTransport(handler)
            ) as session:
                self.assertFalse(await session.refresh(PROFILE_URL, REFERER))

        self.run_async(scenario())

    def test_server_error_is_not_refreshable(self):
        async def scenario():
            async def handler(request):
                return httpx.Response(500, text='temporary failure')

            async with WeiboSession(
                    'SUB=long-token; WBPSESS=current-session',
                    transport=httpx.MockTransport(handler)
            ) as session:
                self.assertIsNone(await session.get_json(PROFILE_URL, REFERER))
                self.assertFalse(session.refreshable_failure)
                self.assertEqual('http_500', session.failure_reason)

        self.run_async(scenario())

    def test_login_json_is_refreshable(self):
        async def scenario():
            async def handler(request):
                return json_response({
                    'ok': -100,
                    'url': 'https://weibo.com/login.php?url=https%3A%2F%2Fweibo.com%2Fu%2F1',
                })

            async with WeiboSession(
                    'SUB=long-token; WBPSESS=expired-session',
                    transport=httpx.MockTransport(handler)
            ) as session:
                self.assertIsNone(await session.get_json(PROFILE_URL, REFERER))
                self.assertTrue(session.refreshable_failure)
                self.assertEqual('login_json', session.failure_reason)

        self.run_async(scenario())

    def test_spider_refreshes_once_and_retries_live_check(self):
        async def scenario():
            profile_count = 0
            homepage_count = 0
            live_count = 0

            async def handler(request):
                nonlocal profile_count, homepage_count, live_count
                if request.url == httpx.URL('https://weibo.com/'):
                    homepage_count += 1
                    self.assertIn('SUB=long-token', request.headers.get('cookie', ''))
                    self.assertNotIn('WBPSESS=', request.headers.get('cookie', ''))
                    return httpx.Response(
                        200,
                        headers={
                            'Set-Cookie': (
                                'WBPSESS=refreshed-session; Path=/; '
                                'Domain=weibo.com; Secure; HttpOnly'
                            )
                        },
                    )
                if request.url.path == '/ajax/statuses/mymblog':
                    profile_count += 1
                    if profile_count == 1:
                        return json_response({
                            'ok': -100,
                            'url': 'https://weibo.com/login.php?url=https%3A%2F%2Fweibo.com%2Fu%2F1',
                        })
                    self.assertIn('WBPSESS=refreshed-session', request.headers['cookie'])
                    return json_response({
                        'data': {
                            'list': [{
                                'page_info': {
                                    'object_type': 'live',
                                    'object_id': 'live-room-id',
                                }
                            }]
                        }
                    })
                if request.url.path == '/l/pc/anchor/live':
                    live_count += 1
                    return json_response({
                        'data': {
                            'user_info': {'name': 'test-anchor'},
                            'item': {
                                'status': 1,
                                'desc': 'test-live',
                                'stream_info': {
                                    'pull': {
                                        'live_origin_hls_url': 'https://cdn/live_hd.m3u8',
                                        'live_origin_flv_url': 'https://cdn/live_hd.flv',
                                    }
                                },
                            },
                        }
                    })
                return httpx.Response(404)

            transport = httpx.MockTransport(handler)

            def session_factory(cookies, proxy_addr=None):
                return WeiboSession(cookies, proxy_addr=proxy_addr, transport=transport)

            with mock.patch.object(spider, 'WeiboSession', side_effect=session_factory):
                result = await spider.get_weibo_stream_data(
                    REFERER,
                    cookies='SUB=long-token; WBPSESS=expired-session; stable=value=a%2Fb',
                )

            updated = parse_cookie_header(result['new_cookies'])
            self.assertTrue(result['is_live'])
            self.assertEqual('test-anchor', result['anchor_name'])
            self.assertEqual('refreshed-session', updated['WBPSESS'])
            self.assertEqual('value=a%2Fb', updated['stable'])
            self.assertEqual(1, homepage_count)
            self.assertEqual(3, profile_count)
            self.assertEqual(1, live_count)

        self.run_async(scenario())


if __name__ == '__main__':
    unittest.main()
