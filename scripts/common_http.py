"""スクレイパー共通の HTTP 取得ヘルパ（標準ライブラリのみ）。

- User-Agent と Accept/Accept-Language を通常の Chrome に近い値でそろえる（一部の館は
  Bot 風の UA や欠けたヘッダを 403 で拒否するため）。
- 対象サイトの robots.txt を確認し、Disallow された URL は取得しない（robots.txt が 404 の
  場合は制限なしとみなす）。
- リクエスト間隔は REQUEST_INTERVAL_SEC（5秒）以上あける（AGENT.md 2.3）。
- 403 などで拒否された場合はリトライや回避を行わず、例外で止める。認証・ログインは行わない。
- 403 / 429 / 503 が1回でも返ったホストには、そのプロセスでは以後の取得（robots.txt 含む）をしない。
  以後の呼び出しは HTTP を送らずに Blocked（Forbidden の子クラス）を投げる。ほかのホストは取得できる。
"""

from __future__ import annotations

import gzip
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}
PDF_ACCEPT = "application/pdf,*/*;q=0.8"
REQUEST_INTERVAL_SEC = 5.0
TIMEOUT_SEC = 60

_last_request = 0.0
_robots: dict[str, _Robots | None] = {}


BLOCK_STATUSES = frozenset({403, 429, 503})

class Forbidden(RuntimeError):
    """サイトが 403 などで拒否した。リトライせず呼び出し側で止める。"""


class Blocked(Forbidden):
    """403 / 429 / 503 を受けた後の取得要求。HTTP は送らず即座に投げる（以後1回もリクエストしない）。"""


_blocked: dict[str, int] = {}  # 拒否されたホスト -> 最初の HTTP ステータス


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower()


def _check_not_blocked(url: str) -> None:
    status = _blocked.get(_host(url))
    if status is not None:
        raise Blocked(f"HTTP {status} で拒否済みのホストなので取得しません: {url}")


def _note_status(url: str, status: int) -> None:
    """拒否ステータスなら、そのホストの以後の取得を止める（最初の1回だけ記録する）。"""
    if status in BLOCK_STATUSES:
        _blocked.setdefault(_host(url), status)


def _throttle() -> None:
    global _last_request
    wait = REQUEST_INTERVAL_SEC - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()


class _Robots:
    """robots.txt の "*" グループを読む。標準の RobotFileParser は先に書かれた Allow: / で
    Disallow を打ち消してしまうため、RFC 9309 どおり「最も長く一致した規則」で判定する。"""

    def __init__(self, text: str):
        self.rules: list[tuple[bool, str]] = []  # (allow?, path prefix)
        applies = False
        in_rules = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if in_rules:  # 規則の後に現れた User-agent は新しいグループ
                    applies, in_rules = False, False
                applies = applies or value == "*"
            elif applies and key in ("allow", "disallow"):
                in_rules = True
                if value:
                    self.rules.append((key == "allow", value))

    def can_fetch(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        best: tuple[int, bool] | None = None
        for allow, prefix in self.rules:
            if path.startswith(prefix) and (best is None or len(prefix) > best[0]
                                            or (len(prefix) == best[0] and allow)):
                best = (len(prefix), allow)
        return True if best is None else best[1]


def _robots_for(url: str) -> _Robots | None:
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin not in _robots:
        _check_not_blocked(origin + "/robots.txt")
        try:
            _throttle()
            req = urllib.request.Request(origin + "/robots.txt", headers=BROWSER_HEADERS)
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
                _robots[origin] = _Robots(res.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            _note_status(origin, e.code)
            _check_not_blocked(origin + "/robots.txt")
            # 404 は「robots.txt 無し」＝制限なし。それ以外は確認できなかったことを警告して進める。
            if e.code != 404:
                print(f"warn: robots.txt を取得できませんでした（HTTP {e.code}）: {origin}")
            _robots[origin] = None
        except (urllib.error.URLError, TimeoutError):
            print(f"warn: robots.txt を取得できませんでした: {origin}")
            _robots[origin] = None
    return _robots[origin]


def allowed_by_robots(url: str, agent: str = "*") -> bool:
    rp = _robots_for(url)
    return True if rp is None else rp.can_fetch(url)


def fetch_bytes(url: str, accept: str | None = None) -> bytes:
    """URL を取得してバイト列を返す。robots.txt で禁止された URL は Forbidden。"""
    _check_not_blocked(url)
    if not allowed_by_robots(url):
        raise Forbidden(f"robots.txt で禁止されています: {url}")
    headers = dict(BROWSER_HEADERS)
    if accept:
        headers["Accept"] = accept
    _throttle()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            return res.read()
    except urllib.error.HTTPError as e:
        _note_status(url, e.code)
        if e.code == 403:
            raise Forbidden(f"403 で拒否されました: {url}") from e
        if e.code in BLOCK_STATUSES:
            raise Blocked(f"HTTP {e.code} で拒否されました: {url}") from e
        raise


def fetch_text(url: str) -> str:
    return fetch_bytes(url).decode("utf-8", errors="replace")


def _header(headers: dict[str, str], name: str) -> str:
    """ヘッダ名の大文字・小文字を区別せずに値を引く（サーバーが小文字で返すことがある）。"""
    return next((v for k, v in headers.items() if k.lower() == name.lower()), "")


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
        ctype = _header(self.headers, "Content-Type")
        if "charset=" in ctype.lower():
            charset = ctype.lower().split("charset=", 1)[1].split(";")[0].strip().strip('"')
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self) -> None:
        if self.status_code == 403:
            raise Forbidden(f"403 で拒否されました: {self.url}")
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.url}")


def _decode_body(raw: bytes, encoding: str) -> bytes:
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def get(url: str, *, referer: str | None = None) -> Response:
    """URL を取得して Response を返す（requests.get 相当の最小版）。

    robots.txt で禁止された URL は Forbidden。403 などは例外にせず status_code で返すので、
    呼び出し側が raise_for_status() で判断する。リトライや UA の変更による回避はしない。
    """
    _check_not_blocked(url)
    if not allowed_by_robots(url):
        raise Forbidden(f"robots.txt で禁止されています: {url}")
    headers = dict(BROWSER_HEADERS)
    headers["Accept-Encoding"] = "gzip, deflate"
    if referer:
        headers["Referer"] = referer
    _throttle()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            status, resp_headers, raw = res.status, dict(res.headers.items()), res.read()
    except urllib.error.HTTPError as e:
        status, resp_headers, raw = e.code, dict(e.headers.items()), e.read()
    _note_status(url, status)  # 403/429/503 を返したホストは以後の取得を止める（呼び出し側の raise_for_status で判断）
    encoding = _header(resp_headers, "Content-Encoding").lower()
    return Response(url, status, resp_headers, _decode_body(raw, encoding))
