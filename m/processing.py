import json
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional
import os

import requests
from urllib.parse import urlparse


def _clean_text(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _norm_item(row: Dict, source: str) -> Dict:
    title = _clean_text(str(row.get("title") or ""))
    summary = _clean_text(str(row.get("summary") or ""))
    url = _clean_text(str(row.get("url") or ""))
    text = (title + " " + summary).strip()
    return {
        "title": title,
        "summary": summary,
        "url": url,
        "text": text,
        "source": source,
    }


def _hash_key(it: Dict) -> str:
    base = (it.get("url") or "") + "|" + (it.get("text") or "")
    return str(abs(hash(base)))


def load_and_clean(conn, limit: int = 1000) -> List[Dict]:
    cur = conn.cursor()
    cur.execute("SELECT title, summary, url, cover, created_at FROM source_data ORDER BY id DESC LIMIT ?", (limit,))
    source_rows = [dict(r) for r in cur.fetchall()]
    cur.execute("SELECT title, summary, url, cover, created_at FROM fetched_items ORDER BY id DESC LIMIT ?", (limit,))
    fetched_rows = [dict(r) for r in cur.fetchall()]

    combined = []
    for r in source_rows:
        combined.append(_norm_item(r, "source_data"))
    for r in fetched_rows:
        combined.append(_norm_item(r, "fetched_items"))

    dedup: Dict[str, Dict] = {}
    for it in combined:
        if not it["text"]:
            continue
        k = _hash_key(it)
        dedup[k] = it
    return list(dedup.values())


def simple_keywords(items: List[Dict], top_k: int = 20) -> List[str]:
    tokens: List[str] = []
    for it in items:
        t = it.get("text", "")
        toks = re.findall(r"[\u4e00-\u9fa5]{2,}|[A-Za-z]{3,}", t)
        tokens.extend([_clean_text(x) for x in toks if x])
    freq = Counter(tokens)
    return [w for w, _ in freq.most_common(top_k)]


def simple_categories(items: List[Dict]) -> Dict[str, int]:
    cats = {
        "news": 0,
        "gov": 0,
        "video": 0,
        "image": 0,
        "other": 0,
    }
    for it in items:
        u = it.get("url", "")
        host = urlparse(u).netloc
        if re.search(r"news|xinwen|news\.", host):
            cats["news"] += 1
        elif re.search(r"gov|.gov.cn|people|rsj|.org.cn", host):
            cats["gov"] += 1
        elif re.search(r"video|bilibili|youku|iqiyi|v\.", host):
            cats["video"] += 1
        elif re.search(r"image|img|pic|photo|image\.baidu|baiduimage", host):
            cats["image"] += 1
        else:
            cats["other"] += 1
    return cats


def simple_core_info(items: List[Dict], top_n: int = 5) -> List[str]:
    texts = [it.get("text", "") for it in items]
    texts = [t for t in texts if t]
    texts.sort(key=lambda x: len(x), reverse=True)
    return texts[:top_n]


def try_model_analysis(items: List[Dict]) -> Optional[Dict]:
    url = os.environ.get("MODEL_API_URL") or ""
    key = os.environ.get("MODEL_API_KEY") or ""
    model = os.environ.get("MODEL_NAME") or "Qwen/Qwen2.5-7B-Instruct"
    if not url or not key:
        return None
    try:
        texts = "\n".join([it.get("text", "") for it in items[:50]])
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        if "siliconflow.cn" in url:
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": "请输出JSON，包含summary与keywords(数组)。"},
                    {"role": "user", "content": texts},
                ],
                "temperature": 0.2,
            }
            r = requests.post(url.rstrip("/") + "/v1/chat/completions", json=payload, headers=headers, timeout=30)
            r.raise_for_status()
            obj = r.json()
            content = (
                (obj.get("choices") or [{}])[0].get("message", {}).get("content")
                or ""
            )
            try:
                parsed = json.loads(content)
                return {"summary": parsed.get("summary") or "", "keywords": parsed.get("keywords") or []}
            except Exception:
                ks = re.findall(r"[\u4e00-\u9fa5]{2,}|[A-Za-z]{3,}", content)
                return {"summary": content[:500], "keywords": ks[:20]}
        else:
            payload = {"prompt": texts}
            r = requests.post(url, json=payload, headers=headers, timeout=20)
            r.raise_for_status()
            obj = r.json()
            return {"summary": obj.get("summary") or "", "keywords": obj.get("keywords") or []}
    except Exception:
        return None


def run_processing(conn) -> Dict:
    items = load_and_clean(conn)
    kw = simple_keywords(items)
    cats = simple_categories(items)
    info = simple_core_info(items)
    ai = try_model_analysis(items) or {}
    now = datetime.utcnow().isoformat()
    cur = conn.cursor()
    
    # 清理旧的分析报告和处理数据，只保留今天的
    today = datetime.utcnow().date().isoformat()
    cur.execute(
        "DELETE FROM analysis_reports WHERE substr(run_at, 1, 10) < ?",
        (today,)
    )
    cur.execute(
        "DELETE FROM cleaned_data WHERE substr(created_at, 1, 10) < ?",
        (today,)
    )
    
    for it in items[:1000]:
        cur.execute(
            """
            INSERT INTO cleaned_data(title, summary, url, source, text, created_at)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                it.get("title"), it.get("summary"), it.get("url"), it.get("source"), it.get("text"), now,
            ),
        )
    report = {
        "keywords": kw,
        "categories": cats,
        "core_info": info,
        "ai_summary": ai.get("summary", ""),
        "ai_keywords": ai.get("keywords", []),
    }
    cur.execute(
        """
        INSERT INTO analysis_reports(run_at, total, report_json)
        VALUES(?, ?, ?)
        """,
        (now, len(items), json.dumps(report, ensure_ascii=False)),
    )
    conn.commit()
    return {"total": len(items), "report": report}


class ProcScheduler:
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
                cur.execute("SELECT seconds FROM process_config LIMIT 1")
                row = cur.fetchone()
                interval = int(row[0]) if row else 0
                if interval and interval > 0:
                    run_processing(conn)
                conn.close()
            except Exception:
                pass
            time.sleep(max(1, min(3600, interval or 60)))


_ps: Optional[ProcScheduler] = None


def start_proc_scheduler(db_factory: Callable[[], object]):
    global _ps
    if _ps:
        return
    _ps = ProcScheduler(db_factory)
    _ps.start()
