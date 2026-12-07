# -*- coding: utf-8 -*-

from collections import OrderedDict
import json
from typing import Any

import httpx

from . import utils


WEIBO_HOME_URL = "https://weibo.com/"
WEIBO_COOKIE_DOMAIN = ".weibo.com"


def parse_cookie_header(cookie_header: str | None) -> OrderedDict[str, str]:
    cookies: OrderedDict[str, str] = OrderedDict()
    if not cookie_header:
        return cookies

    for item in cookie_header.split(';'):
        name, separator, value = item.strip().partition('=')
        if separator and name:
            cookies[name] = value
    return cookies


def parse_json_object(raw_text: str) -> dict | None:
    cleaned = raw_text.strip()
    for prefix in ("for (;;);", ")]}',"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):].lstrip()
            break
    if cleaned and cleaned[0] not in '{[':
        start = cleaned.find('{')
        end = cleaned.rfind('}')
        if start != -1 and end > start:
            cleaned = cleaned[start:end + 1]
    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


class WeiboSession:
    """A short-lived Weibo client that keeps cookies across one live check."""

    def __init__(
            self,
            cookie_header: str | None,
            proxy_addr: str | None = None,
            timeout: int = 20,
            transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._initial_cookie_header = self._normalize_cookie_header(cookie_header)
        self.refreshable_failure = False
        self.failure_reason = ''
        cookie_jar = httpx.Cookies()
        for name, value in parse_cookie_header(cookie_header).items():
            cookie_jar.set(name, value, domain=WEIBO_COOKIE_DOMAIN, path='/')

        client_options: dict[str, Any] = {
            'cookies': cookie_jar,
            'headers': {
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'User-Agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) '
                    'Gecko/20100101 Firefox/124.0'
                ),
            },
            'follow_redirects': True,
            'http2': True,
            'timeout': timeout,
            'verify': False,
        }
        proxy = utils.handle_proxy_addr(proxy_addr)
        if proxy:
            client_options['proxy'] = proxy
        if transport is not None:
            client_options['transport'] = transport

        self._client = httpx.AsyncClient(**client_options)

    async def __aenter__(self) -> 'WeiboSession':
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self._client.aclose()

    @staticmethod
    def _normalize_cookie_header(cookie_header: str | None) -> str:
        return '; '.join(
            f'{name}={value}' for name, value in parse_cookie_header(cookie_header).items()
        )

    def _cookie_values(self) -> OrderedDict[str, str]:
        values: OrderedDict[str, str] = OrderedDict()
        for cookie in self._client.cookies.jar:
            if cookie.domain.lstrip('.') == 'weibo.com':
                values[cookie.name] = cookie.value
        return values

    def _get_cookie(self, name: str) -> str | None:
        return self._cookie_values().get(name)

    def _remove_cookie(self, name: str) -> None:
        targets = [
            (cookie.domain, cookie.path)
            for cookie in self._client.cookies.jar
            if cookie.name == name
        ]
        for domain, path in targets:
            self._client.cookies.delete(name, domain=domain, path=path)

    def cookie_header(self) -> str:
        return '; '.join(f'{name}={value}' for name, value in self._cookie_values().items())

    def changed_cookie_header(self) -> str | None:
        current = self.cookie_header()
        if current and current != self._initial_cookie_header:
            return current
        return None

    async def get_json(self, url: str, referer: str) -> dict | None:
        self.refreshable_failure = False
        self.failure_reason = ''
        headers = {'Referer': referer}
        xsrf_token = self._get_cookie('XSRF-TOKEN')
        if xsrf_token:
            headers['X-XSRF-TOKEN'] = xsrf_token

        try:
            response = await self._client.get(url, headers=headers)
        except httpx.HTTPError:
            self.failure_reason = 'network'
            return None

        if response.url.host == 'login.sina.com.cn' or any(
                item.url.host == 'login.sina.com.cn' for item in response.history
        ):
            self.refreshable_failure = True
            self.failure_reason = 'login_redirect'
            return None
        if response.status_code != httpx.codes.OK:
            self.refreshable_failure = response.status_code in (
                httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN
            )
            self.failure_reason = f'http_{response.status_code}'
            return None

        data = parse_json_object(response.text)
        if data is None:
            self.refreshable_failure = True
            self.failure_reason = 'non_json'
            return None
        login_url = data.get('url')
        if data.get('ok') == -100 or (
                isinstance(login_url, str) and '/login' in login_url
        ):
            self.refreshable_failure = True
            self.failure_reason = 'login_json'
            return None
        return data

    async def refresh(self, validation_url: str, referer: str) -> bool:
        if not self._get_cookie('SUB'):
            return False

        self._remove_cookie('WBPSESS')
        try:
            response = await self._client.get(WEIBO_HOME_URL, headers={'Referer': WEIBO_HOME_URL})
        except httpx.HTTPError:
            return False

        issued_session_cookie = any(
            cookie.name == 'WBPSESS' for cookie in response.cookies.jar
        )
        if response.status_code != httpx.codes.OK or not issued_session_cookie:
            return False

        return await self.get_json(validation_url, referer) is not None
