import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, List, Optional

import requests
from bs4 import BeautifulSoup


def default_headers() -> dict:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Safari/537.36 Edg/14"
        ),
    }


def parse_html_items(html: str) -> List[dict]:
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    containers = soup.select("article, li, div.c-container, div.result, div.card")
    items: List[dict] = []
    for c in containers[:200]:
        a = c.find("a", href=True)
        title = ""
        url = ""
        if a:
            title = a.get_text(strip=True)
            url = a.get("href")
        summary = c.get_text(" ", strip=True)
        if title or summary:
            items.append({"title": title, "summary": summary, "url": url, "cover": ""})
    return items


def parse_api_items(obj) -> List[dict]:
    items: List[dict] = []
    if isinstance(obj, list):
        for o in obj:
            title = str(o.get("title") or o.get("name") or "")
            summary = str(o.get("summary") or o.get("desc") or "")
            url = str(o.get("url") or o.get("link") or "")
            cover = str(o.get("cover") or o.get("image") or "")
            items.append({"title": title, "summary": summary, "url": url, "cover": cover})
    elif isinstance(obj, dict):
        for k in ("items", "data", "list", "results"):
            v = obj.get(k)
            if isinstance(v, list):
                return parse_api_items(v)
    return items


def run_job(conn, job_row) -> dict:
    job_id = job_row["id"]
    jtype = job_row["type"]  # 'html' or 'api'
    url = job_row["url"]
    freq = int(job_row["frequency_sec"] or 0)
    max_items = int(job_row["max_items"] or 200) if "max_items" in job_row.keys() else 200
    headers = default_headers()
    try:
        if job_row["headers_json"]:
            custom = json.loads(job_row["headers_json"]) or {}
            if isinstance(custom, dict):
                headers.update(custom)
    except Exception:
        pass

    time.sleep(0.8)
    started = datetime.utcnow()
    status = "success"
    count = 0
    message = ""
    items: List[dict] = []
    try:
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        if jtype == "api":
            obj = r.json()
            items = parse_api_items(obj)
        else:
            if not r.encoding:
                r.encoding = r.apparent_encoding or "utf-8"
            items = parse_html_items(r.text)
        items = items[:max_items]
        count = len(items)
    except Exception as e:
        status = "fail"
        message = str(e)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO fetch_logs(job_id, run_at, status, count, message)
        VALUES(?, ?, ?, ?, ?)
        """,
        (job_id, started.isoformat(), status, count, message[:500]),
    )
    if items:
        now = datetime.utcnow().isoformat()
        for it in items:
            cur.execute(
                """
                INSERT INTO fetched_items(job_id, title, summary, url, cover, raw_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(it.get("title", "")),
                    str(it.get("summary", "")),
                    str(it.get("url", "")),
                    str(it.get("cover", "")),
                    json.dumps(it, ensure_ascii=False),
                    now,
                ),
            )
    conn.commit()

    next_run = (started + timedelta(seconds=freq)).isoformat() if freq > 0 else None
    if next_run:
        cur.execute("UPDATE fetch_jobs SET next_run=? WHERE id=?", (next_run, job_id))
        conn.commit()
    return {"status": status, "count": count, "message": message}


class Scheduler:
    def __init__(self, db_factory: Callable[[], object]):
        self.db_factory = db_factory
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                conn = self.db_factory()
                cur = conn.cursor()
                now = datetime.utcnow().isoformat()
                cur.execute(
                    "SELECT * FROM fetch_jobs WHERE enabled=1 AND next_run IS NOT NULL AND next_run<=?",
                    (now,),
                )
                jobs = cur.fetchall()
                for job in jobs:
                    try:
                        run_job(conn, job)
                    except Exception:
                        pass
                conn.close()
            except Exception:
                pass
            time.sleep(1.0)


_scheduler: Optional[Scheduler] = None


def start_scheduler(db_factory: Callable[[], object]):
    global _scheduler
    if _scheduler:
        return
    _scheduler = Scheduler(db_factory)
    _scheduler.start()
