# -*- coding: utf-8 -*-
"""SQLite 持久化：时段桶(buckets)、事件日志(events)、待发邮件(outbox)。"""
import json, os, sqlite3, threading, time
from . import config

_lock = threading.RLock()
_db_path = os.path.join(config.DATA_DIR, "procwatch.sqlite3")
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS buckets(
  ts INTEGER PRIMARY KEY,
  period_s INTEGER NOT NULL,
  data_json TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  subject TEXT,
  detail TEXT,
  state TEXT,
  at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at REAL NOT NULL,
  sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_buckets_ts ON buckets(ts);
CREATE INDEX IF NOT EXISTS idx_events_at ON events(at);
"""

def _conn_get():
    global _conn
    if _conn is None:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        _conn = sqlite3.connect(_db_path, check_same_thread=False, timeout=10)
        _conn.row_factory = sqlite3.Row
        with _lock:
            _conn.executescript(SCHEMA)
            # WAL + NORMAL：写盘次数少一大截（每次 flush 都要写桶），崩溃最多丢最后一个桶。
            # busy_timeout 避免与 /api/buckets 这类读请求抢锁时直接抛 database is locked。
            try:
                _conn.execute("PRAGMA journal_mode=WAL")
                _conn.execute("PRAGMA synchronous=NORMAL")
                _conn.execute("PRAGMA busy_timeout=5000")
            except Exception:
                pass
            _conn.commit()
    return _conn

# ---------- buckets ----------
def put_bucket(ts: int, period_s: int, data: dict):
    try:
        with _lock:
            c = _conn_get()
            c.execute("INSERT OR REPLACE INTO buckets(ts, period_s, data_json, created_at) VALUES(?,?,?,?)",
                      (ts, period_s, json.dumps(data, ensure_ascii=False), int(time.time())))
            c.commit()
    except Exception as e:
        print("put_bucket error:", e)

def get_bucket(ts: int):
    try:
        with _lock:
            c = _conn_get()
            r = c.execute("SELECT * FROM buckets WHERE ts=?", (ts,)).fetchone()
        if r:
            d = json.loads(r["data_json"])
            d["_ts"] = r["ts"]; d["_period_s"] = r["period_s"]
            return d
    except Exception as e:
        print("get_bucket error:", e)
    return None

def list_buckets(limit: int = 500):
    try:
        with _lock:
            c = _conn_get()
            rows = c.execute(
                "SELECT ts, period_s, data_json FROM buckets ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["data_json"])
            out.append({"ts": r["ts"], "period_s": r["period_s"],
                        "cpu_sec": round(d.get("total_cpu_sec", 0), 1),
                        "mem_kb": int(d.get("mem_kb", 0)),
                        "n_procs": len(d.get("procs", {}))})
        return out
    except Exception as e:
        print("list_buckets error:", e)
        return []

def prune_buckets(keep: int):
    """只保留最新 keep 个桶。

    注意边界：旧实现用 `LIMIT keep OFFSET keep` 取"第 keep+1 个最新"的 ts 作删除线，
    当总行数介于 keep 和 2*keep 之间时，取到的其实是全表最老的一行，
    于是 `ts < 它` 一行都删不掉——**裁剪静默失效**，库就这么涨到 250 MB。
    正确做法是取"第 keep 个最新"的 ts 作边界（它本身要保留）。
    """
    try:
        with _lock:
            c = _conn_get()
            row = c.execute("SELECT ts FROM buckets ORDER BY ts DESC LIMIT 1 OFFSET ?",
                            (max(1, int(keep)) - 1,)).fetchone()
            if row:
                c.execute("DELETE FROM buckets WHERE ts < ?", (row["ts"],))
                c.commit()
    except Exception as e:
        print("prune error:", e)

# ---------- events ----------
def add_event(kind: str, subject: str = "", detail: str = "", state: str = ""):
    try:
        with _lock:
            c = _conn_get()
            c.execute("INSERT INTO events(kind, subject, detail, state, at) VALUES(?,?,?,?,?)",
                      (kind, subject[:400], detail[:4000], state, time.time()))
            c.commit()
        with _lock:
            c = _conn_get()
            c.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 2000)")
            c.commit()
    except Exception as e:
        print("add_event error:", e)

def recent_events(limit: int = 60):
    try:
        with _lock:
            c = _conn_get()
            rows = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print("recent_events error:", e)
        return []

# ---------- outbox ----------
def enqueue_mail(subject: str, body: str) -> int:
    try:
        with _lock:
            c = _conn_get()
            cur = c.execute("INSERT INTO outbox(subject, body, status, created_at) VALUES(?,?,?,?)",
                            (subject, body, "pending", time.time()))
            c.commit()
            return int(cur.lastrowid)
    except Exception as e:
        print("enqueue_mail error:", e)
        return -1

def pending_mails():
    try:
        with _lock:
            c = _conn_get()
            rows = c.execute("SELECT * FROM outbox WHERE status='pending' ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print("pending_mails error:", e)
        return []

def recent_mails(limit: int = 30):
    try:
        with _lock:
            c = _conn_get()
            rows = c.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print("recent_mails error:", e)
        return []

def mark_mail(id_: int, status: str, error: str = ""):
    try:
        with _lock:
            c = _conn_get()
            c.execute("UPDATE outbox SET status=?, attempts=attempts+1, last_error=?, "
                      "sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END WHERE id=?",
                      (status, error[:500], status, time.time(), id_))
            c.commit()
    except Exception as e:
        print("mark_mail error:", e)

# ---------- 体积维护 ----------
def prune_events(days: int = 14) -> int:
    """events 已有"只留最近 2000 条"的硬上限，这里再按天数兜一层。"""
    try:
        cutoff = time.time() - max(1, int(days)) * 86400
        with _lock:
            c = _conn_get()
            cur = c.execute("DELETE FROM events WHERE at < ?", (cutoff,))
            c.commit()
            return cur.rowcount or 0
    except Exception as e:
        print("prune_events error:", e)
        return 0


def prune_mails(days: int = 30) -> int:
    try:
        cutoff = time.time() - max(1, int(days)) * 86400
        with _lock:
            c = _conn_get()
            cur = c.execute("DELETE FROM outbox WHERE created_at < ? AND status != 'pending'", (cutoff,))
            c.commit()
            return cur.rowcount or 0
    except Exception as e:
        print("prune_mails error:", e)
        return 0


def stats() -> dict:
    """库体积 / 页 / 空闲页 / 各表行数，供诊断接口与维护决策用。"""
    try:
        with _lock:
            c = _conn_get()
            page_count = c.execute("PRAGMA page_count").fetchone()[0]
            page_size = c.execute("PRAGMA page_size").fetchone()[0]
            freelist = c.execute("PRAGMA freelist_count").fetchone()[0]
            out = {"path": _db_path, "size_mb": round(os.path.getsize(_db_path) / 1048576.0, 2),
                   "page_count": page_count, "page_size": page_size,
                   "free_pages": freelist,
                   "free_ratio": round(freelist / page_count, 3) if page_count else 0.0}
            for t in ("buckets", "events", "outbox"):
                try:
                    out[t] = c.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
                except Exception:
                    out[t] = None
            return out
    except Exception as e:
        return {"error": repr(e)}


def vacuum() -> bool:
    """整库重写（回收被删行占的页）。要求：别在请求线程里做，250 MB 库约 1~3 s。"""
    try:
        with _lock:
            c = _conn_get()
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            c.execute("VACUUM")
            c.commit()
        return True
    except Exception as e:
        print("vacuum error:", e)
        return False


_MAINTAIN_LOCK = threading.Lock()
_last_maintain = 0.0


def maintain(buckets_keep=None, events_days=14, mails_days=30,
             min_interval_s=1800.0, auto_vacuum_ratio=0.2) -> dict:
    """定期维护：裁剪 + 空闲页比例过高时 VACUUM。

    sampler 每 5 分钟 flush 一次时会调它，但内部有 min_interval_s 节流，
    不会每次都扫表。VACUUM 只在 free_ratio > 0.2 时触发（说明删过大量数据）。
    """
    global _last_maintain
    now = time.time()
    with _MAINTAIN_LOCK:
        if now - _last_maintain < float(min_interval_s):
            return {"skipped": True, "reason": "节流中", "last": _last_maintain}
        _last_maintain = now
    out = {"at": now}
    if buckets_keep:
        prune_buckets(int(buckets_keep))
    out["events_deleted"] = prune_events(events_days)
    out["mails_deleted"] = prune_mails(mails_days)
    st = stats()
    out["before"] = st
    if st.get("free_ratio", 0) and st["free_ratio"] > auto_vacuum_ratio:
        out["vacuum"] = vacuum()
        out["after"] = stats()
    return out
