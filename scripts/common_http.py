"""スクレイパー共通の HTTP 取得ヘルパ（標準ライブラリのみ）。

- User-Agent と Accept/Accept-Language を通常の Chrome に近い値でそろえる（一部の館は
  Bot 風の UA や欠けたヘッダを 403 で拒否するため）。
- 対象サイトの robots.txt を確認し、Disallow された URL は取得しない（robots.txt が 404 の
  場合は制限なしとみなす）。
- リクエスト間隔は REQUEST_INTERVAL_SEC（5秒）以上あける（AGENT.md 2.3）。
- 403 などで拒否された場合はリトライや回避を行わず、例外で止める。認証・ログインは行わない。
"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser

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
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


class Forbidden(RuntimeError):
    """サイトが 403 などで拒否した。リトライせず呼び出し側で止める。"""


def _throttle() -> None:
    global _last_request
    wait = REQUEST_INTERVAL_SEC - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()


def _robots_for(url: str) -> urllib.robotparser.RobotFileParser | None:
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            _throttle()
            req = urllib.request.Request(origin + "/robots.txt", headers=BROWSER_HEADERS)
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
                rp.parse(res.read().decode("utf-8", errors="replace").splitlines())
            _robots[origin] = rp
        except urllib.error.HTTPError as e:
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
    return True if rp is None else rp.can_fetch(agent, url)


def fetch_bytes(url: str, accept: str | None = None) -> bytes:
    """URL を取得してバイト列を返す。robots.txt で禁止された URL は Forbidden。"""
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
        if e.code == 403:
            raise Forbidden(f"403 で拒否されました: {url}") from e
        raise


def fetch_text(url: str) -> str:
    return fetch_bytes(url).decode("utf-8", errors="replace")
