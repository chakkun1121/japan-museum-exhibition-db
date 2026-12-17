"""scripts/ 共通の HTTP 取得ヘルパ（標準ライブラリのみ）。

    import common_http
    res = common_http.get(url, referer=None)   # Response を返す（requests.Response と同じ属性名の一部）
    res.raise_for_status(); res.text; res.content; res.status_code

方針（AGENT.md 2章）:
- User-Agent は通常の Chrome。Accept / Accept-Language はブラウザ並み。
- 取得前に robots.txt を確認し、禁止された URL は取得しない（RobotsDisallowed）。
- リクエスト間隔は MIN_INTERVAL_SEC（5秒。3〜5秒の範囲）。robots.txt の取得も含める。
- 403 などが返っても UA や Referer を変えて回避しない。認証・ログインは行わない。
  エラーは Response に載せて返すので、呼び出し側が raise_for_status() で判断する。
"""

from __future__ import annotations

import gzip
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from urllib.robotparser import RobotFileParser

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/158.0.0.0 Safari/537.36")
ACCEPT = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
          "image/avif,image/webp,*/*;q=0.8")
ACCEPT_LANGUAGE = "ja,en-US;q=0.9,en;q=0.8"
MIN_INTERVAL_SEC = 5.0
TIMEOUT_SEC = 60

_last_request = 0.0
_robots: dict[str, RobotFileParser] = {}


class HTTPStatusError(Exception):
    """4xx/5xx を raise_for_status() で投げる例外。"""


class RobotsDisallowed(Exception):
    """robots.txt で取得が禁止されている URL。"""


class Response:
    """requests.Response の主要な属性（status_code, headers, content, text, url, raise_for_status）だけを持つ。"""

    def __init__(self, url: str, status_code: int, headers: dict[str, str], content: bytes):
        self.url = url
        self.status_code = status_code
        self.headers = headers
        self.content = content

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    @property
    def text(self) -> str:
        charset = "utf-8"
        ctype = self.headers.get("Content-Type", "")
        if "charset=" in ctype.lower():
            charset = ctype.lower().split("charset=", 1)[1].split(";")[0].strip().strip('"')
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPStatusError(f"HTTP {self.status_code}: {self.url}")


def _wait() -> None:
    global _last_request
    wait = MIN_INTERVAL_SEC - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)


def _decode_body(raw: bytes, encoding: str) -> bytes:
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _request(url: str, referer: str | None) -> Response:
    global _last_request
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": ACCEPT,
        "Accept-Language": ACCEPT_LANGUAGE,
        "Accept-Encoding": "gzip, deflate",
    }
    if referer:
        headers["Referer"] = referer
    _wait()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            status, resp_headers, raw = res.status, dict(res.headers.items()), res.read()
    except urllib.error.HTTPError as e:  # 403 等も Response として返す（requests と同じ）
        status, resp_headers, raw = e.code, dict(e.headers.items()), e.read()
    finally:
        _last_request = time.time()
    encoding = resp_headers.get("Content-Encoding", "").lower()
    return Response(url, status, resp_headers, _decode_body(raw, encoding))


def _robots_for(url: str) -> RobotFileParser:
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin not in _robots:
        rp = RobotFileParser()
        res = _request(origin + "/robots.txt", referer=None)
        if res.status_code in (404, 410):
            rp.parse([])  # robots.txt なし: 全て許可
        elif res.status_code < 400:
            # 空行を除く: 空行で区切られた連続する User-agent 行を1グループにまとめる
            # （標準の RobotFileParser は空行を挟むと先頭の空グループで許可を返してしまうため）
            rp.parse([line for line in res.text.splitlines() if line.strip()])
        else:  # 401/403/5xx は読めなかったものとして全て禁止（安全側）
            rp.disallow_all = True
            rp.last_checked = time.time()
        _robots[origin] = rp
    return _robots[origin]


def allowed_by_robots(url: str) -> bool:
    return _robots_for(url).can_fetch("*", url)


def get(url: str, *, referer: str | None = None) -> Response:
    """robots.txt を確認してから URL を取得する。禁止なら RobotsDisallowed。"""
    if not allowed_by_robots(url):
        raise RobotsDisallowed(url)
    return _request(url, referer)
