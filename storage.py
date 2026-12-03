"""SQLite storage: conversation history, notes and scheduled jobs."""
import json
import sqlite3
import threading
from datetime import datetime

from config import DB_PATH, TIMEZONE

_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.executescript("""
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER, role TEXT, content TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER, text TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    kind TEXT,          -- 'reminder' (once) or 'daily' (recurring task)
    spec TEXT,          -- JSON: {"when": iso} or {"time": "HH:MM", "days": [0..6]}
    text TEXT,          -- reminder text or task prompt
    active INTEGER DEFAULT 1,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    kind TEXT,          -- linkedin_post | linkedin_comment | job_application
    payload TEXT,       -- JSON
    status TEXT DEFAULT 'pending',   -- pending | running | done | failed | cancelled
    result TEXT,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER, query TEXT, every_hours REAL, label TEXT,
    active INTEGER DEFAULT 1, ts TEXT
);
CREATE TABLE IF NOT EXISTS alert_seen (
    alert_id INTEGER, url TEXT, PRIMARY KEY (alert_id, url)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
""")
_conn.commit()


def _now() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="seconds")


def _exec(sql, params=()):
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur


# ---------- history ----------
def add_message(chat_id: int, role: str, content: str):
    _exec("INSERT INTO messages(chat_id, role, content, ts) VALUES (?,?,?,?)",
          (chat_id, role, content, _now()))


def get_history(chat_id: int, limit: int):
    rows = _exec("SELECT role, content FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                 (chat_id, limit)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def clear_history(chat_id: int):
    _exec("DELETE FROM messages WHERE chat_id=?", (chat_id,))


# ---------- notes ----------
def add_note(chat_id: int, text: str) -> int:
    return _exec("INSERT INTO notes(chat_id, text, ts) VALUES (?,?,?)",
                 (chat_id, text, _now())).lastrowid


def search_notes(chat_id: int, query: str = ""):
    if query:
        words = [w for w in query.split() if w]
        cond = " OR ".join(["text LIKE ?"] * len(words))
        rows = _exec(f"SELECT id, text, ts FROM notes WHERE chat_id=? AND ({cond}) ORDER BY id DESC LIMIT 50",
                     (chat_id, *[f"%{w}%" for w in words])).fetchall()
    else:
        rows = _exec("SELECT id, text, ts FROM notes WHERE chat_id=? ORDER BY id DESC LIMIT 50",
                     (chat_id,)).fetchall()
    return [dict(r) for r in rows]


def delete_note(chat_id: int, note_id: int) -> bool:
    return _exec("DELETE FROM notes WHERE chat_id=? AND id=?", (chat_id, note_id)).rowcount > 0


def all_notes_brief(chat_id: int, limit: int = 15) -> str:
    notes = search_notes(chat_id)[:limit]
    return "\n".join(f"- [{n['id']}] {n['text']}" for n in notes)


# ---------- jobs ----------
def add_job(chat_id: int, kind: str, spec: dict, text: str) -> int:
    return _exec("INSERT INTO jobs(chat_id, kind, spec, text, ts) VALUES (?,?,?,?,?)",
                 (chat_id, kind, json.dumps(spec), text, _now())).lastrowid


def list_jobs(chat_id: int | None = None):
    if chat_id is None:
        rows = _exec("SELECT * FROM jobs WHERE active=1").fetchall()
    else:
        rows = _exec("SELECT * FROM jobs WHERE active=1 AND chat_id=? ORDER BY id", (chat_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["spec"] = json.loads(d["spec"])
        out.append(d)
    return out


def deactivate_job(job_id: int, chat_id: int | None = None) -> bool:
    if chat_id is None:
        return _exec("UPDATE jobs SET active=0 WHERE id=?", (job_id,)).rowcount > 0
    return _exec("UPDATE jobs SET active=0 WHERE id=? AND chat_id=?", (job_id, chat_id)).rowcount > 0


# ---------- pending actions (need the user's approval) ----------
def add_action(chat_id: int, kind: str, payload: dict) -> int:
    return _exec("INSERT INTO actions(chat_id, kind, payload, ts) VALUES (?,?,?,?)",
                 (chat_id, kind, json.dumps(payload, ensure_ascii=False), _now())).lastrowid


def get_action(action_id: int):
    r = _exec("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["payload"] = json.loads(d["payload"])
    return d


def update_action_payload(action_id: int, payload: dict):
    _exec("UPDATE actions SET payload=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), action_id))


def claim_action(action_id: int) -> bool:
    """Atomically move pending -> running so a double tap can't run it twice."""
    return _exec("UPDATE actions SET status='running' WHERE id=? AND status='pending'", (action_id,)).rowcount > 0


def finish_action(action_id: int, status: str, result: str = ""):
    _exec("UPDATE actions SET status=?, result=? WHERE id=?", (status, result, action_id))


def list_actions(chat_id: int, kind: str | None = None, status: str | None = None, limit: int = 30):
    sql, params = "SELECT * FROM actions WHERE chat_id=?", [chat_id]
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if status:
        sql += " AND status=?"
        params.append(status)
    rows = _exec(sql + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        out.append(d)
    return out


# ---------- search alerts ----------
def add_alert(chat_id: int, query: str, every_hours: float, label: str) -> int:
    return _exec("INSERT INTO alerts(chat_id, query, every_hours, label, ts) VALUES (?,?,?,?,?)",
                 (chat_id, query, every_hours, label, _now())).lastrowid


def list_alerts(chat_id: int | None = None):
    if chat_id is None:
        return [dict(r) for r in _exec("SELECT * FROM alerts WHERE active=1").fetchall()]
    return [dict(r) for r in _exec("SELECT * FROM alerts WHERE active=1 AND chat_id=? ORDER BY id",
                                   (chat_id,)).fetchall()]


def deactivate_alert(alert_id: int, chat_id: int) -> bool:
    return _exec("UPDATE alerts SET active=0 WHERE id=? AND chat_id=?", (alert_id, chat_id)).rowcount > 0


def alert_has_seen(alert_id: int) -> bool:
    return _exec("SELECT 1 FROM alert_seen WHERE alert_id=? LIMIT 1", (alert_id,)).fetchone() is not None


def filter_unseen(alert_id: int, urls: list[str]) -> set[str]:
    seen = {r["url"] for r in _exec("SELECT url FROM alert_seen WHERE alert_id=?", (alert_id,)).fetchall()}
    return {u for u in urls if u not in seen}


def mark_seen(alert_id: int, urls):
    with _lock:
        _conn.executemany("INSERT OR IGNORE INTO alert_seen(alert_id, url) VALUES (?,?)",
                          [(alert_id, u) for u in urls])
        _conn.commit()


# ---------- settings ----------
def get_setting(key: str, default=None):
    r = _exec("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key: str, value: str):
    _exec("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
          (key, value))
