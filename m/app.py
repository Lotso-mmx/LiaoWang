import os
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, session, jsonify

from baidu_spider import search_sogou_items
import fetcher
import processing


BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "data.db"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS source_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keyword TEXT,
            title TEXT,
            summary TEXT,
            url TEXT,
            cover TEXT,
            created_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fetch_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL, -- 'html' | 'api'
            url TEXT NOT NULL,
            frequency_sec INTEGER DEFAULT 0,
            headers_json TEXT,
            enabled INTEGER DEFAULT 1,
            next_run TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fetch_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            run_at TEXT,
            status TEXT,
            count INTEGER,
            message TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fetched_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            title TEXT,
            summary TEXT,
            url TEXT,
            cover TEXT,
            raw_json TEXT,
            created_at TEXT
        )
        """
    )
    try:
        cur.execute("ALTER TABLE fetch_jobs ADD COLUMN max_items INTEGER DEFAULT 200")
    except Exception:
        pass
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cleaned_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            summary TEXT,
            url TEXT,
            source TEXT,
            text TEXT,
            created_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS analysis_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT,
            total INTEGER,
            report_json TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS process_config (
            seconds INTEGER DEFAULT 0
        )
        """
    )
    cur.execute("SELECT COUNT(*) AS c FROM users WHERE username=?", ("admin",))
    r = cur.fetchone()
    if not r or r["c"] == 0:
        cur.execute(
            "INSERT INTO users(username, password) VALUES (?, ?)",
            ("admin", "admin888"),
        )
    conn.commit()
    conn.close()


def create_app():
    app = Flask(__name__)
    app.secret_key = os.environ.get("APP_SECRET", "dev-secret")
    app.permanent_session_lifetime = timedelta(minutes=30)
    init_db()

    @app.before_request
    def _session_guard():
        path = request.path or "/"
        if path.startswith("/static/"):
            return None
        user = session.get("user")
        if not user:
            if path.startswith("/api/") and path != "/api/search":
                return jsonify({"error": "unauthorized"}), 401
            if path not in ("/login", "/"):
                return redirect(url_for("login"))
            return None
        now = datetime.utcnow()
        last = session.get("last_active")
        expired = False
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
                expired = (now - last_dt) > app.permanent_session_lifetime
            except Exception:
                expired = False
        if expired:
            session.pop("user", None)
            session.pop("last_active", None)
            if path.startswith("/api/"):
                return jsonify({"error": "session_expired"}), 401
            return redirect(url_for("login"))
        session["last_active"] = now.isoformat()
        session.permanent = True

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "").strip()
            conn = get_db()
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM users WHERE username=? AND password=?",
                (username, password),
            )
            row = cur.fetchone()
            conn.close()
            if row:
                session["user"] = username
                session["last_active"] = datetime.utcnow().isoformat()
                session.permanent = True
                return redirect(url_for("dashboard"))
            return render_template("login.html", error="用户名或密码错误")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.pop("user", None)
        return redirect(url_for("login"))

    def require_login():
        return "user" in session

    @app.route("/")
    def index():
        return redirect(url_for("dashboard"))

    @app.route("/dashboard")
    def dashboard():
        if not require_login():
            return redirect(url_for("login"))
        return render_template("dashboard.html")

    @app.get("/api/search")
    def api_search():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        wd = request.args.get("wd", "").strip()
        try:
            limit = int(request.args.get("limit", 50) or 50)
        except Exception:
            limit = 50
        limit = max(1, min(500, limit))
        if not wd:
            return jsonify({"error": "缺少关键词"}), 400
        try:
            items = search_sogou_items(wd, limit)
            session["last_items"] = items
            session["last_keyword"] = wd
            return jsonify({"items": items, "total": len(items)})
        except Exception as e:
            return jsonify({"error": f"搜索失败: {str(e)}", "items": [], "total": 0}), 200

    @app.post("/api/save")
    def api_save():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        items = payload.get("items")
        keyword = payload.get("keyword") or session.get("last_keyword") or ""
        if not isinstance(items, list):
            items = session.get("last_items") or []
        # dedup by url within this batch
        uniq = []
        seen = set()
        for it in items:
            url = str(it.get("url", ""))
            key = url or (str(it.get("title", "")) + str(it.get("summary", "")))
            if key and key not in seen:
                seen.add(key)
                uniq.append(it)
        now = datetime.utcnow().isoformat()
        conn = get_db()
        cur = conn.cursor()
        # skip those already in DB by URL
        urls = [str(it.get("url", "")) for it in uniq if it.get("url")]
        existing = set()
        if urls:
            placeholders = ",".join(["?"] * len(urls))
            cur.execute(f"SELECT url FROM source_data WHERE url IN ({placeholders})", urls)
            existing = {r[0] for r in cur.fetchall()}
        to_insert = []
        for it in uniq:
            u = str(it.get("url", ""))
            if u and u in existing:
                continue
            to_insert.append((
                keyword,
                str(it.get("title", "")),
                str(it.get("summary", "")),
                u,
                str(it.get("cover", "")),
                now,
            ))
        if to_insert:
            cur.executemany(
                """
                INSERT INTO source_data(keyword, title, summary, url, cover, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )
        conn.commit()
        conn.close()
        return jsonify({"saved": len(to_insert), "skipped": len(uniq) - len(to_insert)})

    @app.post("/api/warehouse/delete")
    def api_warehouse_delete():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            return jsonify({"error": "缺少要删除的ID列表"}), 400
        try:
            ids = [int(x) for x in ids]
        except Exception:
            return jsonify({"error": "ID格式错误"}), 400
        placeholders = ",".join(["?"] * len(ids))
        sql = f"DELETE FROM source_data WHERE id IN ({placeholders})"
        conn = get_db()
        cur = conn.cursor()
        cur.execute(sql, ids)
        deleted = cur.rowcount if cur.rowcount is not None else 0
        conn.commit()
        conn.close()
        return jsonify({"deleted": deleted})

    @app.get("/warehouse")
    def warehouse():
        if not require_login():
            return redirect(url_for("login"))
        q = request.args.get("q", "").strip()
        date = request.args.get("date", "").strip()
        sql = "SELECT * FROM source_data WHERE 1=1"
        params = []
        if q:
            sql += " AND (keyword LIKE ? OR title LIKE ? OR summary LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like])
        if date:
            sql += " AND substr(created_at, 1, 10) = ?"
            params.append(date)
        sql += " ORDER BY created_at DESC LIMIT 200"
        conn = get_db()
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        conn.close()
        dates = sorted({(r["created_at"] or "")[:10] for r in rows}, reverse=True)
        return render_template("warehouse.html", rows=rows, q=q, date=date, dates=dates)

    @app.route("/fetcher")
    def fetcher_page():
        if not require_login():
            return redirect(url_for("login"))
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM fetch_jobs ORDER BY id DESC")
        jobs = cur.fetchall()
        cur.execute("SELECT * FROM fetch_logs ORDER BY id DESC LIMIT 50")
        logs = cur.fetchall()
        conn.close()
        return render_template("fetcher.html", jobs=jobs, logs=logs)

    @app.post("/api/jobs")
    def api_jobs_add():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        jtype = (payload.get("type") or "html").strip()
        url = (payload.get("url") or "").strip()
        freq = int(payload.get("frequency_sec") or 0)
        headers_json = payload.get("headers_json") or ""
        try:
            max_items = int(payload.get("max_items") or 200)
        except Exception:
            max_items = 200
        max_items = max(1, min(1000, max_items))
        if not url or jtype not in ("html", "api"):
            return jsonify({"error": "参数错误"}), 400
        now = datetime.utcnow().isoformat()
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO fetch_jobs(type, url, frequency_sec, headers_json, enabled, next_run, max_items)
            VALUES(?, ?, ?, ?, 1, ?, ?)
            """,
            (jtype, url, freq, headers_json, now if freq > 0 else None, max_items),
        )
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    @app.post("/api/jobs/toggle")
    def api_jobs_toggle():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        enable = 1 if payload.get("enable") else 0
        conn = get_db()
        cur = conn.cursor()
        cur.execute("UPDATE fetch_jobs SET enabled=? WHERE id=?", (enable, job_id))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    @app.post("/api/jobs/run")
    def api_jobs_run():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM fetch_jobs WHERE id=?", (job_id,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "job_not_found"}), 404
        result = fetcher.run_job(conn, row)
        conn.close()
        return jsonify(result)

    @app.post("/api/jobs/delete")
    def api_jobs_delete():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        conn = get_db()
        cur = conn.cursor()
        cur.execute("DELETE FROM fetch_jobs WHERE id=?", (job_id,))
        cur.execute("DELETE FROM fetch_logs WHERE job_id=?", (job_id,))
        cur.execute("DELETE FROM fetched_items WHERE job_id=?", (job_id,))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    @app.route("/processing")
    def processing_page():
        if not require_login():
            return redirect(url_for("login"))
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT id, run_at, total FROM analysis_reports ORDER BY id DESC LIMIT 20")
        reports = cur.fetchall()
        cur.execute("SELECT seconds FROM process_config LIMIT 1")
        row = cur.fetchone()
        interval = row[0] if row else 0
        conn.close()
        return render_template("processing.html", reports=reports, interval=interval)

    @app.post("/api/process/run")
    def api_process_run():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        conn = get_db()
        result = processing.run_processing(conn)
        conn.close()
        return jsonify(result)

    @app.post("/api/process/config")
    def api_process_config():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        seconds = int(payload.get("seconds") or 0)
        conn = get_db()
        cur = conn.cursor()
        cur.execute("DELETE FROM process_config")
        cur.execute("INSERT INTO process_config(seconds) VALUES(?)", (seconds,))
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "seconds": seconds})

    @app.get("/api/report/<int:rid>")
    def api_report_get(rid: int):
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT report_json FROM analysis_reports WHERE id= ?", (rid,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return jsonify({"error": "not_found"}), 404
        try:
            return jsonify(json.loads(row[0]))
        except Exception:
            return jsonify({"error": "invalid_json"}), 500

    @app.post("/api/fetch-content")
    def api_fetch_content():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        url = (payload.get("url") or "").strip()
        if not url:
            return jsonify({"error": "缺少URL"}), 400
        try:
            import requests
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            resp = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
            resp.raise_for_status()
            if not resp.encoding:
                resp.encoding = resp.apparent_encoding or "utf-8"
            
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(resp.text, "html.parser")
            
            # 移除script和style标签
            for script in soup(["script", "style", "iframe", "noscript"]):
                script.decompose()
            
            # 提取标题
            title = ""
            if soup.title:
                title = soup.title.string or ""
            if not title:
                h1 = soup.find("h1")
                if h1:
                    title = h1.get_text(strip=True)
            
            # 提取正文
            content = ""
            # 常见正文容器
            main_selectors = [
                "article", ".article", "#article",
                ".content", "#content", ".post-content",
                ".entry-content", "main", ".main-content"
            ]
            main_elem = None
            for sel in main_selectors:
                main_elem = soup.select_one(sel)
                if main_elem:
                    break
            
            if main_elem:
                content = main_elem.get_text("\n", strip=True)
            else:
                content = soup.get_text("\n", strip=True)
            
            # 清理多余空行
            import re
            content = re.sub(r"\n{3,}", "\n\n", content)
            content = content.strip()
            
            return jsonify({
                "title": title[:500],
                "content": content[:50000],
                "url": url
            })
        except Exception as e:
            return jsonify({"error": f"获取失败: {str(e)}"}), 500

    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        fetcher.start_scheduler(get_db)
        processing.start_proc_scheduler(get_db)
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
    @app.route("/fetcher")
    def fetcher_page():
        if not require_login():
            return redirect(url_for("login"))
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM fetch_jobs ORDER BY id DESC")
        jobs = cur.fetchall()
        cur.execute("SELECT * FROM fetch_logs ORDER BY id DESC LIMIT 50")
        logs = cur.fetchall()
        conn.close()
        return render_template("fetcher.html", jobs=jobs, logs=logs)

    @app.post("/api/jobs")
    def api_jobs_add():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        jtype = (payload.get("type") or "html").strip()
        url = (payload.get("url") or "").strip()
        freq = int(payload.get("frequency_sec") or 0)
        headers_json = payload.get("headers_json") or ""
        if not url or jtype not in ("html", "api"):
            return jsonify({"error": "参数错误"}), 400
        now = datetime.utcnow().isoformat()
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO fetch_jobs(type, url, frequency_sec, headers_json, enabled, next_run)
            VALUES(?, ?, ?, ?, 1, ?)
            """,
            (jtype, url, freq, headers_json, now if freq > 0 else None),
        )
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    @app.post("/api/jobs/toggle")
    def api_jobs_toggle():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        enable = 1 if payload.get("enable") else 0
        conn = get_db()
        cur = conn.cursor()
        cur.execute("UPDATE fetch_jobs SET enabled=? WHERE id=?", (enable, job_id))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    @app.post("/api/jobs/run")
    def api_jobs_run():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM fetch_jobs WHERE id=?", (job_id,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "job_not_found"}), 404
        result = fetcher.run_job(conn, row)
        conn.close()
        return jsonify(result)

    @app.post("/api/jobs/delete")
    def api_jobs_delete():
        if not require_login():
            return jsonify({"error": "unauthorized"}), 401
        payload = request.get_json(silent=True) or {}
        job_id = int(payload.get("id") or 0)
        conn = get_db()
        cur = conn.cursor()
        cur.execute("DELETE FROM fetch_jobs WHERE id=?", (job_id,))
        cur.execute("DELETE FROM fetch_logs WHERE job_id=?", (job_id,))
        cur.execute("DELETE FROM fetched_items WHERE job_id=?", (job_id,))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})
