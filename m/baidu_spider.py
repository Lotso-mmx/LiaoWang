import argparse
import re
import sys
from html.parser import HTMLParser
from typing import List

import requests
import time
from urllib.parse import quote
from bs4 import BeautifulSoup, UnicodeDammit


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._texts: List[str] = []
        self._skip_stack: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip_stack.append(tag)

    def handle_endtag(self, tag):
        if self._skip_stack and self._skip_stack[-1] == tag:
            self._skip_stack.pop()

    def handle_data(self, data):
        if self._skip_stack:
            return
        s = data.strip()
        if s:
            self._texts.append(s)

    def get_text(self) -> str:
        text = " ".join(self._texts)
        text = re.sub(r"\s+", " ", text)
        return text.strip()


def build_headers(mobile: bool = False) -> dict:
    ua_pc = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    )
    ua_mobile = (
        "Mozilla/5.0 (Linux; Android 10; SM-G973F) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Mobile Safari/537.36"
    )
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "max-age=0",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": ua_mobile if mobile else ua_pc,
        "Referer": "https://www.baidu.com/",
        "Accept-Encoding": "gzip, deflate, br",
    }


def get_session(mobile: bool = False) -> requests.Session:
    sess = requests.Session()
    sess.headers.update(build_headers(mobile))
    try:
        import os
        ck = os.environ.get("SEARCH_COOKIE")
        if ck:
            sess.headers.update({"Cookie": ck})
    except Exception:
        pass
    return sess


def _decode_html(content: bytes) -> str:
    dammit = UnicodeDammit(content, ["utf-8", "gb18030", "gbk", "big5", "iso-8859-1"]) 
    if dammit.unicode_markup:
        return dammit.unicode_markup
    try:
        return content.decode("utf-8", errors="ignore")
    except Exception:
        try:
            return content.decode("gb18030", errors="ignore")
        except Exception:
            return content.decode("latin-1", errors="ignore")


def fetch_baidu(query: str, timeout: int = 10) -> str:
    encoded = quote(query, safe="")
    url = f"https://www.baidu.com/s?wd={encoded}&ie=utf-8&rn=50"
    sess = get_session(False)
    resp = sess.get(url, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return _decode_html(resp.content)


def fetch_baidu_page(query: str, offset: int = 0, timeout: int = 10) -> str:
    encoded = quote(query, safe="")
    url = f"https://www.baidu.com/s?wd={encoded}&pn={offset}&ie=utf-8&rn=50"
    sess = get_session(False)
    resp = sess.get(url, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return _decode_html(resp.content)


def fetch_baidu_mobile_page(query: str, offset: int = 0, timeout: int = 10) -> str:
    encoded = quote(query, safe="")
    url = f"https://m.baidu.com/s?wd={encoded}&pn={offset}&ie=utf-8&rn=50"
    sess = get_session(True)
    resp = sess.get(url, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return _decode_html(resp.content)


def html_to_plain_text(html: str) -> str:
    parser = TextExtractor()
    parser.feed(html)
    return parser.get_text()


def parse_results(html: str) -> List[dict]:
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    containers = soup.select("div.result, div.c-container, div.c-container-new, div.c-result, #results .result, div.ec_tuiguang_container")
    if not containers:
        containers = soup.find_all("div")

    items: List[dict] = []
    for c in containers:
        h3 = c.find("h3")
        if not h3:
            h3 = c.find("h3", class_="c-title") or c.find("div", class_="c-title")
        a = None
        if h3:
            a = h3.find("a", href=True) or h3.find("a")
        if not a:
            # mobile result title
            a = c.find("a", class_="c-title", href=True) or c.find("a", href=True) or c.find("a")

        title = a.get_text(strip=True) if a else ""
        url = a.get("href") if a and a.has_attr("href") else ""

        summary = ""
        cand = None
        for sel in [
            ".c-abstract",
            ".c-line-clamp",
            ".content",
            ".result-op .op_info",
            ".c-gap-top-small",
            "div.c-span18",
        ]:
            cand = c.select_one(sel)
            if cand:
                break
        if not cand:
            for tag in c.find_all(["div", "p", "span"], limit=20):
                t = tag.get_text(" ", strip=True)
                if t and t != title and len(t) >= 20:
                    cand = tag
                    break
        if cand:
            summary = cand.get_text(" ", strip=True)

        cover = ""
        img = c.find("img")
        if img:
            cover = (
                img.get("src")
                or img.get("data-src")
                or img.get("data-original")
                or ""
            )

        if title or summary or url or cover:
            items.append({
                "title": title,
                "summary": summary,
                "url": url,
                "cover": cover,
            })

    return items


def is_verification_page(html: str) -> bool:
    s = html.lower()
    if ("安全验证" in html) or ("drag" in s and "slider" in s) or ("正在验证" in html):
        return True
    return False


def format_items(items: List[dict]) -> str:
    lines: List[str] = []
    for it in items:
        lines.append(f"标题: {it.get('title','')}")
        lines.append(f"概要: {it.get('summary','')}")
        lines.append(f"URL: {it.get('url','')}")
        lines.append(f"封面URL: {it.get('cover','')}")
        lines.append("")
    return "\n".join(lines).strip()


def search_baidu_items(query: str, limit: int = 50, timeout: int = 10) -> List[dict]:
    limit = max(1, min(500, int(limit or 50)))
    out: List[dict] = []
    seen = set()
    step = 10
    pages = (limit + step - 1) // step
    pages = min(pages, 20)
    desktop_blocked = False
    for i in range(pages):
        html = fetch_baidu_page(query, offset=i * step, timeout=timeout)
        if is_verification_page(html):
            desktop_blocked = True
            break
        items = parse_results(html)
        for it in items:
            k = (it.get("url") or "") + "|" + (it.get("title") or "")
            if k in seen:
                continue
            seen.add(k)
            out.append(it)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
        time.sleep(0.6)
    if len(out) < limit:
        for i in range(pages):
            html = fetch_baidu_mobile_page(query, offset=i * step, timeout=timeout)
            if is_verification_page(html):
                break
            items = parse_results(html)
            for it in items:
                k = (it.get("url") or "") + "|" + (it.get("title") or "")
                if k in seen:
                    continue
                seen.add(k)
                out.append(it)
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
            time.sleep(0.6)
    # resolve baidu redirect links for better readability (best-effort)
    sess = requests.Session()
    sess.headers.update(build_headers())
    for it in out[:min(len(out), 60)]:
        u = it.get("url") or ""
        if u.startswith("http") and "//www.baidu.com/link?" in u:
            try:
                resp = sess.head(u, allow_redirects=True, timeout=5)
                final = resp.url or u
                if final:
                    it["url"] = final
            except Exception:
                pass
    return out


# ------------------- Sogou Search -------------------

import random

def build_sogou_headers() -> dict:
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36 Edg/119.0.0.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    ]
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "max-age=0",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": random.choice(user_agents),
        "Referer": "https://www.sogou.com/",
        "Accept-Encoding": "gzip, deflate, br",
    }


def get_sogou_session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update(build_sogou_headers())
    try:
        import os
        ck = os.environ.get("SEARCH_COOKIE_SOGOU") or os.environ.get("SEARCH_COOKIE")
        if ck:
            sess.headers.update({"Cookie": ck})
    except Exception:
        pass
    return sess


def fetch_sogou_page(query: str, page: int = 1, timeout: int = 10) -> str:
    encoded = quote(query, safe="")
    url = (
        f"https://www.sogou.com/web?query={encoded}&ie=utf8&from=index-nologin"
        f"&sourceid=9_01_03&page={page}"
    )
    sess = get_sogou_session()
    resp = sess.get(url, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return _decode_html(resp.content)


def parse_sogou_results(html: str) -> List[dict]:
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    containers = soup.select("div.vrwrap, div.results, div.rb, div.vrResult")
    if not containers:
        containers = soup.find_all("div")

    items: List[dict] = []
    for c in containers:
        h3 = c.find("h3") or c.find("h4")
        a = None
        if h3:
            a = h3.find("a", href=True) or h3.find("a")
        if not a:
            a = c.find("a", href=True) or c.find("a")

        title = a.get_text(strip=True) if a else ""
        url = a.get("href") if a and a.has_attr("href") else ""

        summary = ""
        cand = None
        for sel in [
            ".ft", ".strBox", ".rw-content", ".vr-about", ".brief", ".content"
        ]:
            cand = c.select_one(sel)
            if cand:
                break
        if not cand:
            for tag in c.find_all(["div", "p", "span"], limit=20):
                t = tag.get_text(" ", strip=True)
                if t and t != title and len(t) >= 20:
                    cand = tag
                    break
        if cand:
            summary = cand.get_text(" ", strip=True)

        cover = ""
        img = c.find("img")
        if img:
            cover = (
                img.get("src")
                or img.get("data-src")
                or img.get("data-original")
                or ""
            )

        if title or summary or url or cover:
            items.append({
                "title": title,
                "summary": summary,
                "url": url,
                "cover": cover,
            })

    return items


def search_sogou_items(query: str, limit: int = 50, timeout: int = 10) -> List[dict]:
    limit = max(1, min(500, int(limit or 50)))
    out: List[dict] = []
    seen = set()
    step = 10
    pages = (limit + step - 1) // step
    pages = min(pages, 20)
    for i in range(pages):
        try:
            html = fetch_sogou_page(query, page=i + 1, timeout=timeout)
            items = parse_sogou_results(html)
            for it in items:
                k = (it.get("url") or "") + "|" + (it.get("title") or "")
                if k in seen:
                    continue
                seen.add(k)
                out.append(it)
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
            time.sleep(random.uniform(1.0, 2.5))
        except Exception as e:
            if "403" in str(e) or "Forbidden" in str(e):
                if i == 0:
                    raise
                break
            raise
    return out


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Baidu search spider that outputs plain text"
    )
    parser.add_argument("--wd", "-w", required=True, help="Search keyword (dynamic)")
    parser.add_argument("--timeout", type=int, default=10, help="Request timeout seconds")
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Output raw HTML instead of plain text",
    )
    args = parser.parse_args(argv)

    html = fetch_baidu(args.wd, timeout=args.timeout)
    if args.raw:
        print(html)
    else:
        items = parse_results(html)
        print(format_items(items))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main(sys.argv[1:]))

