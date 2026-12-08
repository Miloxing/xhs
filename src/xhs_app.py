# -*- coding: utf-8 -*-
"""Xiaohongshu iOS-app followings lookup.

Every live gets a new room id, so watching the room page from config misses new
lives.  Instead the burner account follows every configured host and we read
its followings list through the iOS app API, which carries each followed user's
current live block (room id, flv url, title).

* One process-wide snapshot, shared by all recorder threads: at most one fetch
  in flight, successful results are cached for CACHE_TTL seconds.
* Failures pause or back off the API instead of hammering it, and only produce
  rate-limited, process-wide warnings.  The sid value is never logged.
* Nothing here raises: callers always get a result dict.
* 关注即录制: after every successful fetch, sync_follows() appends each followed
  host that is not configured yet to config/URL_config.ini (minus the exclusion
  list config/xhs_follow_exclude.txt) and comments out auto-added hosts that were
  unfollowed or excluded.  It runs in its own short-lived thread, one at a time.
* main.py also calls poll_followings() every loop, so the followings are fetched
  (and synced) even while URL_config.ini has no 小红书 line yet.
"""

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse

import httpx

from .logger import logger
from .utils import handle_proxy_addr

FOLLOWINGS_URL = "https://edith.xiaohongshu.com/api/sns/v2/user/followings/self"

APP_HEADERS = {
    "xy-direction": "94",
    "xy-scene": "point=1185&fs=0",
    "xy-platform-info": "platform=iOS&version=9.46&build=9460832&bundle=com.xingin.discover",
}

# Same template as the iOS app (per xhs-live-recorder: the endpoint only checks sid).
COMMON_PARAMS_TEMPLATE = (
    "SUE=1&active_ctry=CN&app_id=ECFAAF02&auto_trans=0&build=9460832&channel=AppStore&data_ctry=CN"
    "&dlang=zh&fid="
    "&holder_ctry=CN"
    "&identifier_flag=0&is_mac=0&lang=zh-Hans&launch_id=810704618&mlanguage=zh_cn&nqe_score=92"
    "&overseas_channel=0&platform=iOS&project_id=ECFAAF"
    "&sid={sid}"
    "&t={t}&teenager=0&tz=Asia/Shanghai&uis=light&version=9.46"
)

CACHE_TTL = 120              # s; recorder threads drift +-5 s per 300 s loop, so 120 s keeps them on one fetch
WAIT_TIMEOUT = 60            # s a thread waits for another thread's in-flight fetch
FETCH_DEADLINE = 45          # s total budget for one paginated fetch
MAX_PAGES = 10
PAGE_DELAY = 0.15            # s between pages
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 15

FOLLOW_POLL_INTERVAL = 300   # s between main-loop fetches (poll_followings); a new sid fetches at once
AUTH_PAUSE = 30 * 60         # s; sid expired -> stop calling the API (a new sid resumes at once)
RISK_BACKOFF_START = 10 * 60
RISK_BACKOFF_MAX = 2 * 60 * 60
NETWORK_BACKOFF = 2 * 60
WARN_INTERVAL = 30 * 60      # s between repeated warnings of the same kind (process-wide)
NOT_FOLLOWED_WARN_INTERVAL = 6 * 60 * 60

AUTH_CODES = (-100, -101)
CAPTCHA_HINTS = ("验证", "captcha", "verify", "风控", "频繁", "安全", "滑块")

_SID_RE = re.compile(r"(?<![0-9A-Za-z_.])(session\.[0-9A-Za-z_\-]+)")
_FLV_ID_RE = re.compile(r"/live/([^/?#]+?)\.flv")


def parse_sid(value) -> str:
    """Return the 'session.xxxx' sid found in value, or ''.

    Accepts a bare sid, 'sid=session.xxxx', a whole xy-common-params string, a
    request URL or a cookie-like string (also URL-encoded).  Never logs value.
    """
    try:
        if not value or not isinstance(value, str):
            return ''
        text = value.strip()
        candidates = [text]
        for _ in range(2):
            decoded = urllib.parse.unquote(candidates[-1])
            if decoded == candidates[-1]:
                break
            candidates.append(decoded)
        for candidate in candidates:
            match = _SID_RE.search(candidate)
            if match:
                return match.group(1)
    except Exception:
        pass
    return ''


def _flv_from_live_link(live_link) -> str:
    if not live_link or not isinstance(live_link, str) or '?' not in live_link:
        return ''
    values = urllib.parse.parse_qs(live_link.split('?', 1)[1]).get('flvUrl') or []
    return urllib.parse.unquote(values[0]) if values else ''


def _live_title(live: dict) -> str:
    extra = live.get("room_extra_info")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra) if extra else {}
        except Exception:
            return ''
    if not isinstance(extra, dict):
        return ''
    title = extra.get("live_title")
    return str(title) if title else ''


def parse_user(user: dict) -> dict:
    """One followings item -> {nickname, is_live, room_id, stream_id, flv_url, title, start_time}."""
    info = {
        "nickname": str(user.get("nickname") or ''),
        "is_live": False,
        "room_id": '',
        "stream_id": '',
        "flv_url": '',
        "title": '',
        "start_time": '',
    }
    live = user.get("live")
    if not isinstance(live, dict) or not live:
        return info
    try:
        status = int(live.get("live_status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status != 2:
        return info
    flv_url = ''
    try:
        flv_url = _flv_from_live_link(live.get("live_link"))
    except Exception:
        flv_url = ''
    match = _FLV_ID_RE.search(flv_url) if flv_url else None
    flv_id = match.group(1) if match else ''
    room_id = str(live.get("room_id") or '') or flv_id
    if not room_id:
        # live, but the record can't be built: the caller falls back instead of saying "not live"
        info["live_unparsed"] = True
        return info
    info.update({
        "is_live": True,
        "room_id": room_id,
        "stream_id": flv_id or room_id,
        "flv_url": flv_url,
        "title": _live_title(live),
        "start_time": live.get("start_time") or '',
    })
    return info


class _FetchFailure(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind
        self.msg = msg


def _make_client(proxy_addr=None) -> httpx.Client:
    return httpx.Client(
        proxy=handle_proxy_addr(proxy_addr),
        timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
    )


def _build_headers(sid: str) -> dict:
    headers = dict(APP_HEADERS)
    headers["xy-common-params"] = COMMON_PARAMS_TEMPLATE.format(sid=sid, t=int(time.time()))
    return headers


def _looks_like_captcha(text: str) -> bool:
    lowered = (text or '').lower()
    return any(hint in lowered for hint in CAPTCHA_HINTS)


def _fetch_all(sid: str, proxy_addr=None) -> dict:
    """Paginate the followings list. Returns an ok result or raises _FetchFailure."""
    users = {}
    cursor = ''
    complete = False
    started = time.monotonic()
    with _make_client(proxy_addr) as client:
        for page_no in range(MAX_PAGES):
            if page_no:
                if time.monotonic() - started > FETCH_DEADLINE:
                    raise _FetchFailure('error', '翻页超时')
                time.sleep(PAGE_DELAY)
            try:
                response = client.get(FOLLOWINGS_URL, headers=_build_headers(sid),
                                      params={"cursor": cursor, "order": "2"})
            except httpx.HTTPError as exc:
                raise _FetchFailure('error', f'网络错误 {type(exc).__name__}')
            if response.status_code != 200:
                raise _FetchFailure('http', f'HTTP {response.status_code}')
            try:
                data = response.json()
            except Exception:
                hint = '疑似验证码页' if _looks_like_captcha(response.text) else '返回内容不是 JSON'
                raise _FetchFailure('http', hint)
            if not isinstance(data, dict):
                raise _FetchFailure('http', '返回内容格式异常')
            if data.get("success") is False or "data" not in data:
                msg = str(data.get("msg") or '未知错误')
                code = data.get("code")
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = None
                if '登录' in msg or code in AUTH_CODES:
                    raise _FetchFailure('auth', msg)
                raise _FetchFailure('http', f'接口错误 code={code} {msg}'[:120])
            page = data.get("data") or {}
            if not isinstance(page, dict):
                raise _FetchFailure('http', '返回内容格式异常')
            for user in page.get("user_list") or []:
                if not isinstance(user, dict):
                    continue
                user_id = str(user.get("user_id") or '')
                if not user_id or user_id in users:
                    continue
                users[user_id] = parse_user(user)
            next_cursor = str(page.get("cursor") or '')
            if not (page.get("has_more") and next_cursor) or next_cursor == cursor:
                complete = True
                break
            cursor = next_cursor
    return _result(True, 'ok', '', users=users, complete=complete, fetched_at=time.time())


def _result(ok, kind, msg, users=None, complete=False, fetched_at=None) -> dict:
    return {"ok": ok, "kind": kind, "msg": msg, "users": users if users is not None else {},
            "complete": complete, "fetched_at": fetched_at}


class _State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.sid = ''
        self.snapshot = None
        self.snapshot_mono = 0.0
        self.in_flight = False
        self.auth_pause_until = 0.0
        self.backoff_until = 0.0
        self.risk_level = 0
        self.last_msg = ''
        self.failing = False
        self.warned_at = {}          # kind -> monotonic time of last warning


_cv = threading.Condition()
_state = _State()
_not_followed_lock = threading.Lock()
_not_followed_warned = {}


def reset_state():
    """Forget everything (tests / config reload)."""
    global _sync_thread, _poll_thread, _poll_last, _poll_sid
    _sync_thread = None
    with _poll_lock:
        _poll_thread = None
        _poll_last = None
        _poll_sid = ''
    with _cv:
        _state.reset()
        _cv.notify_all()
    with _not_followed_lock:
        _not_followed_warned.clear()
    with _follow_warn_lock:
        _follow_warned.clear()


def _warn(kind: str, message: str, now: float):
    last = _state.warned_at.get(kind)
    if last is not None and now - last < WARN_INTERVAL:
        return
    _state.warned_at[kind] = now
    logger.warning(message)


def _apply(sid: str, res: dict, now: float) -> bool:
    """Record a fetch outcome (caller holds _cv). True when a new ok snapshot was stored."""
    if _state.sid != sid:
        return False  # sid changed while fetching: the result belongs to the old sid
    kind = res["kind"]
    if kind == 'ok':
        if _state.failing:
            logger.info("小红书App关注列表已恢复正常，按主播查找新直播间已恢复")
        _state.snapshot = res
        _state.snapshot_mono = now
        _state.risk_level = 0
        _state.backoff_until = 0.0
        _state.auth_pause_until = 0.0
        _state.failing = False
        return True
    _state.failing = True
    _state.last_msg = res["msg"]
    if kind == 'auth':
        _state.auth_pause_until = now + AUTH_PAUSE
        _warn('auth', f"小红书App登录态(sid)已失效（{res['msg']}），按主播查找新直播间已暂停，回退为旧的直播间检测方式；"
                      f"请重新抓取 xy-common-params 里的 sid 更新到 config.ini 的 小红书cookie", now)
    elif kind == 'http':
        _state.risk_level += 1
        delay = min(RISK_BACKOFF_START * 2 ** (_state.risk_level - 1), RISK_BACKOFF_MAX)
        _state.backoff_until = now + delay
        _warn('http', f"小红书App关注列表请求被拒绝或疑似风控（{res['msg']}），{int(delay // 60)} 分钟内不再请求，"
                      f"期间回退为旧的直播间检测方式", now)
    else:
        _state.backoff_until = now + NETWORK_BACKOFF
        _warn('error', f"小红书App关注列表请求失败（{res['msg']}），{NETWORK_BACKOFF // 60} 分钟后重试，"
                       f"期间回退为旧的直播间检测方式", now)
    return False


def _get_snapshot(sid_value, proxy_addr=None) -> dict:
    sid = parse_sid(sid_value)
    if not sid:
        return _result(False, 'error', '未配置 sid')
    deadline = time.monotonic() + WAIT_TIMEOUT
    with _cv:
        while True:
            now = time.monotonic()
            if _state.sid != sid:
                # New sid: drop the old snapshot and the auth pause right away.
                # Risk/network backoff is about this host/IP and stays in force.
                _state.sid = sid
                _state.snapshot = None
                _state.auth_pause_until = 0.0
                _state.warned_at.pop('auth', None)
            if _state.snapshot is not None and now - _state.snapshot_mono < CACHE_TTL:
                return copy.deepcopy(_state.snapshot)
            if now < _state.auth_pause_until:
                return _result(False, 'paused', f'登录态失效，暂停中：{_state.last_msg}')
            if now < _state.backoff_until:
                return _result(False, 'paused', f'退避中：{_state.last_msg}')
            if not _state.in_flight:
                _state.in_flight = True
                break
            remaining = deadline - now
            if remaining <= 0:
                return _result(False, 'error', '等待其他线程的请求超时')
            _cv.wait(remaining)

    res = None
    stored = False
    try:
        res = _fetch_all(sid, proxy_addr)
    except _FetchFailure as exc:
        res = _result(False, exc.kind, exc.msg)
    except Exception as exc:
        res = _result(False, 'error', f'{type(exc).__name__}')
    finally:
        if res is None:
            res = _result(False, 'error', '中断')
        with _cv:
            _state.in_flight = False
            try:
                stored = _apply(sid, res, time.monotonic())
            finally:
                _cv.notify_all()
    if stored:
        # outside _cv: the waiting recorder threads already have their snapshot
        _start_follow_sync(res, proxy_addr)
    return copy.deepcopy(res)


def get_following_snapshot(sid, proxy_addr=None) -> dict:
    """Process-wide followings snapshot.

    -> {ok, kind: 'ok'|'auth'|'http'|'error'|'paused', msg,
        users: {user_id: {nickname, is_live, room_id, stream_id, flv_url, title, start_time}},
        complete, fetched_at}
    """
    try:
        return _get_snapshot(sid, proxy_addr)
    except Exception as exc:
        return _result(False, 'error', f'{type(exc).__name__}')


_poll_lock = threading.Lock()
_poll_thread = None
_poll_last = None            # monotonic time of the last poll started
_poll_sid = ''


def poll_followings(sid_value, proxy_addr=None) -> bool:
    """Fetch the followings from main.py's loop, so 关注即录制 works with no 小红书 line configured.

    Recorder threads only fetch while URL_config.ini has a 小红书 line; this keeps the
    followings (and so sync_follows) going without one.  With a sid configured it starts
    get_following_snapshot() in a daemon thread at most once per FOLLOW_POLL_INTERVAL
    (at once for a new sid), never two at a time.  The shared snapshot cache and the
    auth/risk/network pauses still apply.  -> True when a poll was started.  Never raises.
    """
    global _poll_thread, _poll_last, _poll_sid
    try:
        if not FOLLOW_SYNC_ENABLED:
            return False
        sid = parse_sid(sid_value)
        if not sid:
            return False
        now = time.monotonic()
        with _poll_lock:
            if _poll_thread is not None and _poll_thread.is_alive():
                return False
            if sid == _poll_sid and _poll_last is not None and now - _poll_last < FOLLOW_POLL_INTERVAL:
                return False
            thread = threading.Thread(target=get_following_snapshot, args=(sid, proxy_addr),
                                      name='xhs-follow-poll', daemon=True)
            thread.start()
            _poll_thread, _poll_last, _poll_sid = thread, now, sid
        return True
    except Exception:
        return False


def _warn_host(host_id: str, kind: str, message: str) -> bool:
    """Log message at most once per (host, kind) per 6 h."""
    try:
        now = time.monotonic()
        with _not_followed_lock:
            last = _not_followed_warned.get((kind, host_id))
            if last is not None and now - last < NOT_FOLLOWED_WARN_INTERVAL:
                return False
            _not_followed_warned[(kind, host_id)] = now
        logger.warning(message)
        return True
    except Exception:
        return False


def warn_not_followed(host_id: str) -> bool:
    """Warn (once per host per 6 h) that the burner does not follow host_id."""
    return _warn_host(host_id, "not_followed", f"小号未关注该主播，请在App里关注：{host_id}")


def warn_live_unparsed(host_id: str) -> bool:
    """Warn (once per host per 6 h) that the API says live but gave no usable room/stream id."""
    return _warn_host(host_id, "live_unparsed",
                      f"小红书关注列表显示主播{host_id}正在直播，但取不到直播间号，本次回退为旧的直播间检测方式")


# ---------------------------------------------------------------------------
# 关注即录制: the burner's followings drive config/URL_config.ini
# ---------------------------------------------------------------------------

FOLLOW_SYNC_ENABLED = True
# <repo>/config, the same directory main.py uses (tests patch this)
FOLLOW_CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config')
URL_CONFIG_NAME = 'URL_config.ini'
EXCLUDE_NAME = 'xhs_follow_exclude.txt'
FOLLOW_STATE_NAME = 'xhs_follow_state.json'

FOLLOW_ADD_CAP = 20                 # more new hosts than this in one sync -> add none (broken answer?)
FOLLOW_MISSING_LIMIT = 2            # consecutive complete snapshots without the host -> unfollowed
FOLLOW_REASSERT_WINDOW = 30 * 60    # s; redo a comment / un-comment that a racing in-place write undid
FOLLOW_CONFIRM_SYNCS = 2            # consecutive syncs a suspicious file state must be seen before it is believed
FOLLOW_SHRINK_RATIO = 0.5           # URL_config.ini with fewer non-empty lines than this x last good scan -> skip
FOLLOW_WRITE_ATTEMPTS = 3
LINK_TIMEOUT = 10
LINK_MAX_HOPS = 3
PROFILE_URL_PREFIX = 'https://www.xiaohongshu.com/user/profile/'
LINK_HEADERS = {
    'User-Agent': 'ios/7.830 (ios 17.0; ; iPhone 15 (A2846/A3089/A3090/A3092))',
    'referer': 'https://app.xhs.cn/',
}

_BOM = b'\xef\xbb\xbf'
_LINE_ID_RE = re.compile(r'(?:/user/profile/|host_id=)([0-9A-Za-z]+)')
_SHORT_LINK_RE = re.compile(r'(?:https?://)?xhslink\.com/[0-9A-Za-z_\-/]+')
_LIVESTREAM_RE = re.compile(r'xiaohongshu\.com/livestream/', re.I)
_HEX_ID_RE = re.compile(r'^[0-9a-fA-F]{24}$')
_FIELD_SPLIT_RE = re.compile(r'[,，]')
_NAME_MARK_RE = re.compile(r'主播\s*[:：]')
# main.py's contains_url(): decides whether the first field is the url or a quality
_URLISH_RE = re.compile(r"(https?://)?(www\.)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?")
_REDIRECT_CODES = (301, 302, 303, 307, 308)

_sync_lock = threading.Lock()
_sync_thread = None
_follow_warn_lock = threading.Lock()
_follow_warned = {}

EXCLUDE_HEADER = """\
# 小红书「关注即录制」排除名单
#
# 小号（config.ini 里 小红书cookie 对应的账号）在 App 里关注的主播，会被自动加进 URL_config.ini 录制，
# 每行形如：https://www.xiaohongshu.com/user/profile/<用户ID>,主播: <昵称>
#
# 写在本文件里的账号不会被自动加入；已经自动加入的账号写进来后，它那一行会在 URL_config.ini 里被注释掉（停止录制）。
#
# 格式：一行一个，写用户ID（24 位，主页链接 /user/profile/ 后面那一串）或完整昵称（必须一字不差）；
#       「#」后面的内容是注释，空行忽略。
#
# 说明：
# - 程序只会改动它自己加入的行；你自己写的行（包括短链接、直播间链接）它不会动。
# - 小号取关后（连续两次完整拉取关注列表都没有这个主播），自动加入的行会被注释掉；重新关注会自动恢复。
# - 不想录某个仍在关注的主播：写进本文件，或者在 URL_config.ini 里那一行前面加「#」（加了「#」的行程序不会再改；
#   只有刚恢复录制的 30 分钟内，那一行被注释会当成写文件冲突，再去掉一次「#」）。
#   直接删掉自动加入的那一行没用：只要还关注着，下次同步会重新加上。
# - 自动加入的主播，如果你又自己写了一行（短链接、直播间链接或别的写法），程序会注释掉它自动加入的那一行，交给你管理。
# - 不带 host_id 的直播间链接（https://www.xiaohongshu.com/livestream/<房间号>）认不出是哪个主播，
#   小号关注这个主播后会被重复加入；请把这种行换成主页链接（/user/profile/<用户ID>）或分享短链接（xhslink.com）。
# - 本文件第一次生成时，下面列出了当时已关注、但没有配置录制的账号；删掉某一行，下次同步就会开始录制它。
"""


def _follow_warn(kind: str, message: str, interval: float = WARN_INTERVAL) -> bool:
    try:
        now = time.monotonic()
        with _follow_warn_lock:
            last = _follow_warned.get(kind)
            if last is not None and now - last < interval:
                return False
            _follow_warned[kind] = now
        logger.warning(message)
        return True
    except Exception:
        return False


def _start_follow_sync(snapshot: dict, proxy_addr=None) -> None:
    """Run sync_follows in a short-lived daemon thread (never more than one)."""
    global _sync_thread
    try:
        if not FOLLOW_SYNC_ENABLED or _sync_lock.locked():
            return
        thread = threading.Thread(target=sync_follows, args=(copy.deepcopy(snapshot), proxy_addr),
                                  name='xhs-follow-sync', daemon=True)
        _sync_thread = thread
        thread.start()
    except Exception:
        pass


def _follow_paths() -> dict:
    base = FOLLOW_CONFIG_DIR
    return {
        'config': os.path.join(base, URL_CONFIG_NAME),
        'exclude': os.path.join(base, EXCLUDE_NAME),
        'state': os.path.join(base, FOLLOW_STATE_NAME),
    }


def clean_nickname(nickname, user_id: str) -> str:
    """Nickname safe for a 'url,主播: name' line of URL_config.ini."""
    text = str(nickname or '')
    text = re.sub(r'[\ud800-\udfff]', '', text)
    text = re.sub(r'[\x00-\x1f\x7f\x85  ]', ' ', text)
    for _ in range(3):
        text = re.sub(r'[,，#|]', '', text).replace('主播:', '').replace('主播：', '')
    text = re.sub(r'\s+', ' ', text).strip()
    return text or f'小红书主播_{user_id}'


def _own_line_match(line: str, user_id: str) -> bool:
    """line (without '#') is exactly a line this module writes for user_id."""
    line = line.rstrip('\r')
    prefix = PROFILE_URL_PREFIX + user_id
    if not line.startswith(prefix):
        return False
    rest = line[len(prefix):]
    return rest == '' or rest[0] in ',，' or rest[0].isspace()


def _norm_link(link: str) -> str:
    return link if '://' in link else 'http://' + link


def _url_field(line: str) -> str:
    """The url field of a URL_config.ini line, split the way main.py does it.

    'url,主播: name' / 'quality,url,主播: name' / 'url' -> 'url'; the nickname part is
    never looked at, so a nickname like 'xhslink.com/m/x' is not taken for a link.
    """
    body = line.strip().lstrip('﻿').lstrip('#').strip()
    fields = _FIELD_SPLIT_RE.split(body)
    field = fields[0]
    if len(fields) >= 2 and not _URLISH_RE.search(fields[0]):
        field = fields[1]            # leading quality field
    field = _NAME_MARK_RE.split(field, 1)[0]
    parts = field.split()
    return parts[0] if parts else ''


def _scan_config(text: str) -> list:
    """URL_config.ini text -> [{raw, commented, ids, links, no_host}] for every non-blank line."""
    entries = []
    for raw in text.split('\n'):
        line = raw.strip().lstrip('﻿')
        if not line:
            continue
        url = _url_field(line)
        ids = {m.group(1).lower() for m in _LINE_ID_RE.finditer(url)}
        entries.append({
            'raw': raw.rstrip('\r'),
            'commented': line.startswith('#'),
            'ids': ids,
            'links': [_norm_link(m.group(0).rstrip('/')) for m in _SHORT_LINK_RE.finditer(url)],
            'no_host': bool(_LIVESTREAM_RE.search(url)) and not ids,
        })
    return entries


def _entry_ids(entry: dict, links: dict) -> set:
    """Every host id a scanned line stands for: profile ids, host_id params, resolved short links."""
    ids = set(entry['ids'])
    ids.update(links[link].lower() for link in entry['links'] if links.get(link))
    return ids


def _make_link_client(proxy_addr=None) -> httpx.Client:
    return httpx.Client(proxy=handle_proxy_addr(proxy_addr), timeout=LINK_TIMEOUT, follow_redirects=False)


def _id_from_url(url: str) -> str:
    match = _LINE_ID_RE.search(url or '')
    return match.group(1).lower() if match else ''


def _resolve_short_link(client: httpx.Client, url: str) -> str:
    """xhslink short link -> host user id ('' when it can't be resolved). No cookie is sent."""
    current = url
    for _ in range(LINK_MAX_HOPS):
        response = client.get(current, headers=LINK_HEADERS)
        if response.status_code not in _REDIRECT_CODES:
            return ''
        location = urllib.parse.urljoin(current, response.headers.get('location') or '')
        user_id = _id_from_url(location)
        if user_id:
            return user_id
        if 'xhslink.com' not in urllib.parse.urlsplit(location).netloc:
            return ''
        current = location
    return ''


def _as_int(value, default=0) -> int:
    try:
        if isinstance(value, bool):
            return default
        number = int(value)
        return number if number >= 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _as_time(value) -> float:
    try:
        if isinstance(value, bool):
            return 0.0
        number = float(value)
        return number if number == number and abs(number) != float('inf') else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _clean_state(state) -> dict:
    """Any parsed state -> the exact shape _sync_follows uses; malformed values are dropped/defaulted."""
    if not isinstance(state, dict):
        state = {}

    def as_dict(key):
        value = state.get(key)
        return dict(value) if isinstance(value, dict) else {}

    clean = {
        'links': {k: v for k, v in as_dict('links').items() if isinstance(k, str) and isinstance(v, str) and v},
        'auto': {k: (v if isinstance(v, str) else '') for k, v in as_dict('auto').items() if isinstance(k, str) and k},
        'missing': {},
        'removed': {},
        'restored': {},
        'last_good_line_count': _as_int(state.get('last_good_line_count')),
        'shrunk_sig': state.get('shrunk_sig') if isinstance(state.get('shrunk_sig'), str) else '',
        'exclude_existed': state.get('exclude_existed') is True,
        'exclude_entries': _as_int(state.get('exclude_entries')),
        'exclude_empty_seen': _as_int(state.get('exclude_empty_seen')),
        'exclude_missing_seen': _as_int(state.get('exclude_missing_seen')),
    }
    for key, value in as_dict('missing').items():
        if isinstance(key, str) and key in clean['auto']:
            clean['missing'][key] = _as_int(value)
    for key, value in as_dict('removed').items():
        if not isinstance(key, str) or not key or not isinstance(value, dict):
            continue
        record = {
            'nickname': value.get('nickname') if isinstance(value.get('nickname'), str) else '',
            'reason': value.get('reason') if isinstance(value.get('reason'), str) else '',
            'at': _as_time(value.get('at')),
        }
        if isinstance(value.get('kind'), str):
            record['kind'] = value['kind']
        clean['removed'][key] = record
    for key, value in as_dict('restored').items():
        if isinstance(key, str) and key in clean['auto']:
            clean['restored'][key] = _as_time(value)
    return clean


def _load_state(path: str) -> dict:
    state = {}
    try:
        with open(path, 'r', encoding='utf-8') as file:
            state = json.load(file)
    except FileNotFoundError:
        state = {}
    except Exception as exc:
        _follow_warn('state_broken', f"小红书关注同步状态文件读取失败（{type(exc).__name__}），按空状态继续：{path}")
        state = {}
    return _clean_state(state)


def _atomic_write(path: str, data: bytes, expect: bytes = None) -> bool:
    """Write data to path via temp file + os.replace (same dir, same mode).

    With expect, the replace only happens if the file still holds exactly expect.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        try:
            st = os.stat(path)
            os.chmod(tmp, st.st_mode & 0o7777)
            if hasattr(os, 'chown'):
                try:
                    os.chown(tmp, st.st_uid, st.st_gid)
                except OSError:
                    pass
        except FileNotFoundError:
            os.chmod(tmp, 0o644)
        if expect is not None and _read_bytes(path) != expect:
            return False
        os.replace(tmp, path)
        tmp = None
        return True
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _save_state(path: str, state: dict) -> None:
    data = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
    _atomic_write(path, data + b'\n')


def _read_bytes(path: str) -> bytes:
    with open(path, 'rb') as file:
        return file.read()


def _read_text(path: str) -> str:
    with open(path, 'r', encoding='utf-8-sig', errors='ignore') as file:
        return file.read()


def _load_exclusions(path: str):
    """-> (ids, nicknames) or None when the file does not exist."""
    try:
        text = _read_text(path)
    except FileNotFoundError:
        return None
    ids, names = set(), set()
    for raw in text.splitlines():
        entry = raw.split('#', 1)[0].strip().lstrip('﻿').strip()
        if not entry:
            continue
        if _HEX_ID_RE.match(entry):
            ids.add(entry.lower())
        else:
            names.add(entry)
    return ids, names


def _edit_lines(text: str, comment_ids, uncomment_ids, appends, links=None):
    """Pure edit of URL_config.ini text: only our own lines change; appends are idempotent.

    -> (new_text, done) with done = {'commented', 'uncommented', 'appended'}: the ids whose
    change is really in new_text.  An append is skipped when any line of text already
    stands for that host (profile id, host_id, or a short link resolved in links); all
    appends are skipped when text holds a short link that links does not know.
    """
    links = links or {}
    done = {'commented': set(), 'uncommented': set(), 'appended': []}
    lines = text.split('\n')
    for index, raw in enumerate(lines):
        if raw.startswith('#'):
            body = raw[1:]
            if not body.startswith('#'):
                for user_id in uncomment_ids:
                    if _own_line_match(body, user_id):
                        lines[index] = body
                        done['uncommented'].add(user_id)
                        break
        else:
            for user_id in comment_ids:
                if _own_line_match(raw, user_id):
                    lines[index] = '#' + raw
                    done['commented'].add(user_id)
                    break
    new_text = '\n'.join(lines)
    present, unknown_link = set(), False
    for entry in _scan_config(text):
        present.update(_entry_ids(entry, links))
        unknown_link = unknown_link or any(not links.get(link) for link in entry['links'])
    todo = []
    if not unknown_link:
        for user_id, line in appends:
            if user_id.lower() not in present:
                present.add(user_id.lower())
                todo.append(line)
                done['appended'].append(user_id)
    if todo:
        first_eol = text.find('\n')
        eol = '\r\n' if first_eol > 0 and text[first_eol - 1] == '\r' else '\n'
        if new_text and not new_text.endswith('\n'):
            new_text += eol
        new_text += ''.join(line + eol for line in todo)
    return new_text, done


def _in_window(now: float, ts: float) -> bool:
    """ts lies within the last FOLLOW_REASSERT_WINDOW seconds (a future ts, e.g. after a clock step, does not)."""
    return 0 <= now - ts <= FOLLOW_REASSERT_WINDOW


def _edit_url_config(path: str, edit, min_lines: int = 0) -> bool:
    """Read-modify-write URL_config.ini without losing what main.py writes meanwhile.

    -> True (written), False (nothing to change); raises OSError/RuntimeError when it
    could not be done safely (caller retries on the next sync).
    """
    for attempt in range(FOLLOW_WRITE_ATTEMPTS):
        if attempt:
            time.sleep(0.2)
        before = _read_bytes(path)
        if not before.replace(_BOM, b'').strip():
            continue  # empty or caught mid-write by main.py: never write over it
        bom = before.startswith(_BOM)
        text = before[len(_BOM) if bom else 0:].decode('utf-8', 'surrogateescape')
        if min_lines and len(_scan_config(text)) < min_lines * FOLLOW_SHRINK_RATIO:
            continue  # far shorter than the scan we planned from: a write still in progress
        new_text = edit(text)
        if new_text == text:
            return False
        data = (_BOM if bom else b'') + new_text.encode('utf-8', 'surrogateescape')
        if new_text.count('\n') < text.count('\n') or not new_text.strip():
            raise RuntimeError('edit would drop lines of URL_config.ini')
        if _atomic_write(path, data, expect=before):
            return True
    raise RuntimeError('URL_config.ini kept changing or was empty')


def sync_follows(snapshot, proxy_addr=None):
    """Make URL_config.ini follow the burner's followings. Never raises.

    -> summary dict, or None when nothing was attempted (disabled, busy, bad snapshot, error).
    """
    if not FOLLOW_SYNC_ENABLED:
        return None
    if not _sync_lock.acquire(blocking=False):
        return None
    try:
        return _sync_follows(snapshot, proxy_addr)
    except Exception as exc:
        _follow_warn('sync_error', f"小红书关注自动录制同步出错（{type(exc).__name__}: {str(exc)[:80]}），"
                                   f"本轮跳过，下次拉取关注列表后重试")
        return None
    finally:
        _sync_lock.release()


def _sync_follows(snapshot, proxy_addr=None):
    if not isinstance(snapshot, dict) or snapshot.get('ok') is not True:
        return None
    users = snapshot.get('users')
    if not isinstance(users, dict):
        return None
    users = {str(uid): (info if isinstance(info, dict) else {}) for uid, info in users.items() if uid}
    complete = bool(snapshot.get('complete'))
    paths = _follow_paths()
    if not os.path.isfile(paths['config']):
        return None

    summary = {'bootstrapped': None, 'added': [], 'restored': [], 'removed': [], 'unresolved': [],
               'skipped_cap': 0, 'skipped': None}
    if not users:
        # an empty list is far more likely a broken answer than "unfollowed everybody":
        # it is never grounds for creating the exclusion list, adding or removing anything
        summary['skipped'] = 'empty_snapshot'
        return summary

    state = _clean_state(_load_state(paths['state']))
    original_state = json.dumps(state, sort_keys=True)

    def finish():
        if json.dumps(state, sort_keys=True) != original_state:
            _save_state(paths['state'], state)
        return summary

    def skip(reason, message):
        summary['skipped'] = reason
        _follow_warn('skip_' + reason, message)
        return finish()

    # 1. which hosts URL_config.ini already knows (commented lines too)
    text = _read_text(paths['config'])
    entries = _scan_config(text)
    if not text.replace('﻿', '').strip():
        return skip('config_empty', "读到的 URL_config.ini 是空的（可能正被改写），本轮小红书关注同步跳过")
    last_good = state['last_good_line_count']
    if last_good and len(entries) < last_good * FOLLOW_SHRINK_RATIO:
        signature = hashlib.sha1(text.encode('utf-8', 'surrogateescape')).hexdigest()
        if state['shrunk_sig'] != signature:
            # a read caught mid-write looks like this; a real big deletion is believed when seen twice
            state['shrunk_sig'] = signature
            return skip('config_shrunk', f"读到的 URL_config.ini 只有 {len(entries)} 行，上次有 {last_good} 行"
                                         f"（可能正被改写），本轮小红书关注同步跳过")
    state['shrunk_sig'] = ''
    state['last_good_line_count'] = len(entries)

    needed = sorted({link for entry in entries for link in entry['links'] if not state['links'].get(link)})
    unresolved = []
    if needed:
        client = _make_link_client(proxy_addr)
        try:
            for link in needed:
                try:
                    user_id = _resolve_short_link(client, link)
                except Exception:
                    user_id = ''
                if user_id:
                    state['links'][link] = user_id
                else:
                    unresolved.append(link)
        finally:
            client.close()
    summary['unresolved'] = unresolved
    if unresolved:
        _follow_warn('unresolved', f"URL_config.ini 里有小红书短链接解析失败（{', '.join(unresolved[:5])}），"
                                   f"为避免重复，本轮不自动加入新关注的主播；若链接已失效，请换成主页链接 "
                                   f"{PROFILE_URL_PREFIX}<用户ID> 或删掉")
    no_host = [e['raw'] for e in entries if e['no_host'] and not e['commented']]
    if no_host:
        _follow_warn('no_host', f"URL_config.ini 里有不带 host_id 的小红书直播间链接（{no_host[0][:120]}），"
                                f"认不出是哪个主播，小号关注该主播后会被重复加入录制；请换成主页链接 "
                                f"{PROFILE_URL_PREFIX}<用户ID> 或分享短链接", NOT_FOLLOWED_WARN_INTERVAL)

    refs = {}
    for entry in entries:
        for user_id in _entry_ids(entry, state['links']):
            refs.setdefault(user_id, []).append(entry)

    def own_live(user_id):
        return [e for e in refs.get(user_id.lower(), []) if not e['commented'] and _own_line_match(e['raw'], user_id)]

    def other_live(user_id):
        return [e for e in refs.get(user_id.lower(), [])
                if not e['commented'] and not _own_line_match(e['raw'], user_id)]

    def own_commented(entry, user_id):
        raw = entry['raw']
        return raw.startswith('#') and not raw.startswith('##') and _own_line_match(raw[1:], user_id)

    # 2. exclusion list (created on the first good snapshot, then nobody is added that round)
    exclusions = _load_exclusions(paths['exclude'])
    if exclusions is None:
        if state['exclude_existed']:
            # gone after having existed: an editor's rename-save looks like this for a moment
            state['exclude_missing_seen'] += 1
            if state['exclude_missing_seen'] < FOLLOW_CONFIRM_SYNCS:
                return skip('exclude_missing', f"小红书关注排除名单 {paths['exclude']} 不见了（可能正被保存），"
                                               f"本轮关注同步跳过；下次仍不存在会重新生成")
        if complete and not unresolved:
            listed = [(uid, info.get('nickname') or '') for uid, info in users.items() if uid.lower() not in refs]
            body = ''.join(f"{uid}  # {clean_nickname(nick, uid)}\n" for uid, nick in listed)
            _atomic_write(paths['exclude'], (EXCLUDE_HEADER + '\n' + body).encode('utf-8'))
            state['exclude_existed'] = True
            state['exclude_entries'] = len(listed)
            state['exclude_missing_seen'] = 0
            state['exclude_empty_seen'] = 0
            summary['bootstrapped'] = len(listed)
            logger.warning(f"已创建小红书关注排除名单 {paths['exclude']}，列入 {len(listed)} 个当前已关注但未配置录制的账号；"
                           f"之后小号新关注的主播会自动加入录制")
            return finish()
        exclusions = (set(), set())
        allow_add = False
    else:
        state['exclude_existed'] = True
        state['exclude_missing_seen'] = 0
        count = len(exclusions[0]) + len(exclusions[1])
        if count == 0 and state['exclude_entries'] > 0:
            # an in-place save reads as empty for a moment; a really emptied list is believed when seen twice
            state['exclude_empty_seen'] += 1
            if state['exclude_empty_seen'] < FOLLOW_CONFIRM_SYNCS:
                return skip('exclude_empty', f"小红书关注排除名单 {paths['exclude']} 读出来是空的（上次有 "
                                             f"{state['exclude_entries']} 条，可能正被保存），本轮关注同步跳过")
        state['exclude_empty_seen'] = 0
        state['exclude_entries'] = count
        allow_add = not unresolved
    excluded_ids, excluded_names = exclusions

    def is_excluded(user_id, *names):
        if user_id.lower() in excluded_ids:
            return True
        return any(name and str(name).strip() in excluded_names for name in names)

    # 3. auto-added hosts: unfollowed, excluded, handed over to a user line, or a lost restore
    now = time.time()
    to_comment, handover, reuncomment = {}, {}, set()
    countable = complete        # users is never empty here
    for user_id, stored_name in list(state['auto'].items()):
        lines = refs.get(user_id.lower(), [])
        info = users.get(user_id)
        current_name = (info or {}).get('nickname') or ''
        if own_live(user_id) and other_live(user_id):
            # the user configured this host themselves as well: one live line per host, theirs wins
            handover[user_id] = stored_name or clean_nickname(current_name, user_id)
            continue
        relost = False
        if lines and not own_live(user_id):
            in_window = _in_window(now, state['restored'].get(user_id, 0.0))
            if in_window and all(own_commented(e, user_id) for e in lines):
                relost = True       # our un-comment was undone by a racing in-place write
            else:
                # the user commented our line (or replaced it): it's theirs now
                state['auto'].pop(user_id, None)
                state['missing'].pop(user_id, None)
                state['restored'].pop(user_id, None)
                logger.info(f"小红书主播{stored_name}({user_id})的录制行已被手动修改，之后不再自动管理")
                continue
        if info is not None:
            state['missing'][user_id] = 0
        elif countable:
            state['missing'][user_id] = state['missing'].get(user_id, 0) + 1
        excluded = is_excluded(user_id, current_name, stored_name)
        if excluded:
            to_comment[user_id] = (stored_name or current_name, '已加入排除名单', 'excluded')
        elif state['missing'].get(user_id, 0) >= FOLLOW_MISSING_LIMIT:
            to_comment[user_id] = (stored_name or current_name, '已被小号取关', 'unfollowed')
        elif relost and info is not None:
            reuncomment.add(user_id)
    for key in ('missing', 'restored'):
        for user_id in list(state[key]):
            if user_id not in state['auto']:
                state[key].pop(user_id, None)
    for user_id, restored_at in list(state['restored'].items()):
        if not _in_window(now, restored_at):
            state['restored'].pop(user_id, None)

    # a removal / hand-over that a racing in-place write undid is redone for a while
    reassert = set()
    for user_id, record in state['removed'].items():
        if user_id in to_comment or user_id in handover or not _in_window(now, record['at']):
            continue
        if not own_live(user_id):
            continue
        if record.get('kind') == 'handover':
            still = bool(other_live(user_id))
        else:
            info = users.get(user_id)
            excluded = is_excluded(user_id, (info or {}).get('nickname'), record.get('nickname'))
            still = excluded or (info is None and countable)
        if still:
            reassert.add(user_id)

    # 4. newly followed hosts
    appends, restore = [], {}
    if allow_add:
        for user_id, info in users.items():
            nickname = info.get('nickname') or ''
            if user_id in to_comment or user_id in handover or is_excluded(user_id, nickname):
                continue
            lines = refs.get(user_id.lower(), [])
            if lines:
                if user_id in state['removed'] and all(own_commented(e, user_id) for e in lines):
                    restore[user_id] = state['removed'][user_id].get('nickname') or clean_nickname(nickname, user_id)
                continue
            name = clean_nickname(nickname, user_id)
            appends.append((user_id, f"{PROFILE_URL_PREFIX}{user_id},主播: {name}", name))
        if len(appends) + len(restore) > FOLLOW_ADD_CAP:
            summary['skipped_cap'] = len(appends) + len(restore)
            _follow_warn('cap', f"小号关注列表里有 {summary['skipped_cap']} 个未配置的主播，超过单次上限 {FOLLOW_ADD_CAP}，"
                                f"本轮一个都不自动加入；请检查关注列表，或把不想录的写进 {paths['exclude']}")
            appends, restore = [], {}

    # 5. one atomic edit of URL_config.ini
    comment_ids = set(to_comment) | set(handover) | reassert
    uncomment_ids = set(restore) | reuncomment
    done = {'commented': set(), 'uncommented': set(), 'appended': []}
    if comment_ids or uncomment_ids or appends:
        def edit(current):
            new_text, result = _edit_lines(current, comment_ids, uncomment_ids,
                                           [(uid, line) for uid, line, _ in appends], state['links'])
            done.clear()
            done.update(result)
            return new_text
        try:
            written = _edit_url_config(paths['config'], edit, min_lines=len(entries))
        except Exception as exc:
            _follow_warn('write_failed', f"写入 URL_config.ini 失败（{type(exc).__name__}: {str(exc)[:80]}），"
                                         f"关注同步的改动下次重试")
            return finish()
        if not written:
            done = {'commented': set(), 'uncommented': set(), 'appended': []}

    for user_id, (name, reason, kind) in to_comment.items():
        state['auto'].pop(user_id, None)
        state['missing'].pop(user_id, None)
        state['restored'].pop(user_id, None)
        state['removed'][user_id] = {'nickname': name, 'reason': reason, 'kind': kind, 'at': now}
        summary['removed'].append(user_id)
        logger.warning(f"小红书主播{reason}，已从录制中注释掉：{name}({user_id})")
    for user_id, name in handover.items():
        state['auto'].pop(user_id, None)
        state['missing'].pop(user_id, None)
        state['restored'].pop(user_id, None)
        state['removed'][user_id] = {'nickname': name, 'reason': '已手动配置', 'kind': 'handover', 'at': now}
        summary.setdefault('handed_over', []).append(user_id)
        logger.warning(f"小红书主播{name}({user_id})：你已手动配置该主播，已注释掉自动加入的那一行")
    for user_id in reassert:
        logger.info(f"小红书主播{user_id}的录制行被改回，已重新注释")
    for user_id in reuncomment & done['uncommented']:
        logger.info(f"小红书主播{user_id}恢复录制的改动被覆盖，已重新去掉注释")
    for user_id, name in restore.items():
        if user_id not in done['uncommented']:
            continue        # our commented line was gone from the bytes we wrote: retried next sync
        state['removed'].pop(user_id, None)
        state['auto'][user_id] = name
        state['missing'][user_id] = 0
        state['restored'][user_id] = now
        summary['restored'].append(user_id)
        logger.warning(f"小号重新关注的主播已恢复录制：{name}({user_id})")
    appended = set(done['appended'])
    for user_id, _, name in appends:
        if user_id not in appended:
            continue        # the host showed up in the latest file content: it is not ours
        state['removed'].pop(user_id, None)
        state['auto'][user_id] = name
        state['missing'][user_id] = 0
        summary['added'].append(user_id)
        logger.warning(f"小号关注的主播已自动加入录制：{name}({user_id})")
    return finish()
