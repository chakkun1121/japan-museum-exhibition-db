"""国立館以外の館の「開催中・予定の展覧会」一覧を読む（check_missing.py から使う）。

拾うのは展覧会名・会期・URL だけ（解説文は保存しない）。ページの作りが館ごとに違うので、
「会期の直前にある見出し」を展覧会名とする共通の読み方を基本にし、合わない館だけ個別に書く。
"""

from __future__ import annotations

import datetime as dt
import html
import re
import sys
import unicodedata
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common_http  # noqa: E402

_DATE = r"(?:(20\d\d)[年./])?\s*(\d{1,2})[月./]\s*(\d{1,2})日?"
_PERIOD = re.compile(r"(20\d\d)[年./]\s*(\d{1,2})[月./]\s*(\d{1,2})日?\s*[~〜～–—‐ー-]+\s*" + _DATE)
_HEADING = re.compile(r"<h([1-5])\b[^>]*>(.*?)</h\1>", re.S)


def _clean(page: str) -> str:
    page = re.sub(r"<(script|style|svg|head)\b.*?</\1>|<!--.*?-->", " ", page, flags=re.S)
    page = re.sub(r"<(rt|rp)\b[^>]*>.*?</\1>", "", page, flags=re.S)
    return re.sub(r"</?(ruby|rb)\b[^>]*>", "", page)


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _periods(fragment: str) -> list[tuple[str, str]]:
    s = unicodedata.normalize("NFKC", _text(fragment))
    s = re.sub(r"令和\s*(\d+)年", lambda m: f"{2018 + int(m[1])}年", s)
    s = re.sub(r"\([^)]{0,8}\)|\[[^\]]{0,8}\]", " ", s)  # 曜日
    s = re.sub(r"\b(SUN|MON|TUE|WED|THU|FRI|SAT)\b\.?", " ", s, flags=re.I)
    s = re.sub(r"(?<=\d)\s+[月火水木金土日](?=\s|$)", " ", s)  # 曜日だけの要素
    s = re.sub(r"(20\d\d\.\s*\d{1,2}\.\s*\d{1,2})\s+(?=20\d\d\.)", r"\1〜", s)  # 開始と終了が別要素
    out = []
    for y1, m1, d1, y2, m2, d2 in _PERIOD.findall(s):
        year2 = int(y2) if y2 else int(y1) + (int(m2) < int(m1))
        try:
            start, end = dt.date(int(y1), int(m1), int(d1)), dt.date(year2, int(m2), int(d2))
        except ValueError:
            continue
        if start <= end:
            out.append((start.isoformat(), end.isoformat()))
    return out


def _by_heading(url: str, page: str) -> list[dict]:
    """見出しごとに区切り、区切り内の最初の会期をその見出しの展覧会とする。"""
    page = _clean(page)
    heads = list(_HEADING.finditer(page))
    out = []
    pending = ""  # 会期を持たない見出し（下の小見出しが会期のときの展覧会名）
    for i, h in enumerate(heads):
        nxt = heads[i + 1].start() if i + 1 < len(heads) else len(page)
        title = _text(h[2])
        in_head = _periods(h[2])
        if in_head:  # 見出し自体が会期（龍谷など）
            if pending:
                out.append({"title": pending, "start": in_head[0][0], "end": in_head[0][1], "url": url})
            pending = ""
            continue
        body = _periods(page[h.end():min(nxt, h.end() + 2500)])
        if body and title:
            out.append({"title": title, "start": body[0][0], "end": body[0][1], "url": url})
            pending = ""
        else:
            pending = title or pending
    return out


_LABELS = {"開催中", "開催予定", "予告", "特別展", "企画展", "展覧会", "会期"}


def _by_card(url: str, page: str) -> list[dict]:
    """展覧会ごとのリンク（<a>）の中で、会期の直前にある文字列を展覧会名とする。"""
    out = []
    for a in re.finditer(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', _clean(page), re.S):
        chunks = [c for c in (_text(x) for x in re.split(r"<[^>]+>", a[2])) if c]
        for i, chunk in enumerate(chunks):
            found = _periods(" ".join(chunks[i:i + 6]))
            if found and re.match(r"20\d\d", chunk):
                titles = [c for c in chunks[:i] if c not in _LABELS]
                if titles:
                    out.append({"title": titles[-1], "start": found[0][0], "end": found[0][1],
                                "url": urllib.parse.urljoin(url, html.unescape(a[1]))})
                break
    return out


def _eisei(url: str, page: str) -> list[dict]:
    """永青文庫は <a href="#2026aki">展覧会名<br>会期</a> の並び。"""
    out = []
    for a in re.finditer(r'<a href="(#20\d\d[a-z]+)">(.*?)</a>', _clean(page), re.S):
        found = _periods(a[2])
        title = re.split(r"20\d\d年\s*\d{1,2}月", _text(a[2]))[0].strip()
        if found and title:
            out.append({"title": title, "start": found[0][0], "end": found[0][1], "url": url + a[1]})
    return out


def _okura(url: str, page: str) -> list[dict]:
    """大倉集古館は会期に年が無いことがあるので、作品リスト等のパス（history/年/）から補う。"""
    page = _clean(page)
    heads = list(re.finditer(r"<h2\b[^>]*>(.*?)</h2>", page, re.S))
    out = []
    for i, h in enumerate(heads):
        block = page[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(page)]
        found = _periods(block[:2500])
        if not found:
            year = re.search(r"history/(20\d\d)/", block)
            span = re.search(r"\d{1,2}月\s*\d{1,2}日[^<]{0,12}[~〜～][^<]{0,12}\d{1,2}日", block)
            if year and span:
                found = _periods(f"{year[1]}年{span[0]}")
        if found:
            out.append({"title": _text(h[1]), "start": found[0][0], "end": found[0][1], "url": url})
    return out


def _fetch(url: str) -> str:
    res = common_http.get(url)  # gzip で返すサイトがあるので get を使う
    res.raise_for_status()
    return res.text


def pages(*urls: str, reader=_by_heading, first_only: bool = False):
    def lister() -> list[dict]:
        out = []
        for url in urls:
            found = reader(url, _fetch(url))
            out.extend(found[:1] if first_only else found)
        return list({(e["start"], e["end"], e["title"]): e for e in out}.values())
    return lister


# 五島美術館は展覧会名と会期がページの本文に文字で載っていないため、ここでは扱わない。
MUSEUMS = {
    "nezu": ("根津美術館", pages("https://www.nezu-muse.or.jp/jp/exhibitions/current/",
                             "https://www.nezu-muse.or.jp/jp/exhibitions/upcoming/", first_only=True)),
    "tokugawa": ("徳川美術館", pages("https://www.tokugawa-art-museum.jp/exhibitions/")),
    "seikado": ("静嘉堂文庫美術館", pages("https://www.seikado.or.jp/current_exhibition",
                                  "https://www.seikado.or.jp/exhibition/next_exhibition/", first_only=True)),
    "eisei": ("永青文庫", pages("https://www.eiseibunko.com/exhibition.html", reader=_eisei)),
    "yamato": ("大和文華館", pages("https://www.kintetsu-g-hd.co.jp/culture/yamato/exhibition/")),
    "senoku": ("泉屋博古館", pages("https://sen-oku.or.jp/program/")),
    "moa": ("MOA美術館", pages("https://www.moaart.or.jp/exhibitions/current/",
                            "https://www.moaart.or.jp/exhibitions/upcoming/", reader=_by_card)),
    "okura": ("大倉集古館", pages("https://www.shukokan.org/exhibition/",
                            "https://www.shukokan.org/exhibition/future.html", reader=_okura)),
    "bunpaku": ("京都文化博物館", pages("https://www.bunpaku.or.jp/exhi_sogo/",
                                 "https://www.bunpaku.or.jp/exhi_special/", reader=_by_card)),
    "hosomi": ("細見美術館", pages("https://www.emuseum.or.jp/exhibition/index.html",
                               "https://www.emuseum.or.jp/exhibition/next_exhi.html")),
    "ryukoku": ("龍谷ミュージアム", pages("https://museum.ryukoku.ac.jp/exhibition/")),
    "osakashibi": ("大阪市立美術館", pages("https://www.osaka-art-museum.jp/special_exhibition", reader=_by_card)),
    "ishikawa": ("石川県立美術館", pages("https://www.ishibi.pref.ishikawa.jp/exhibition/")),
}
