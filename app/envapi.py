# -*- coding: utf-8 -*-
"""
envapi —— ESP32 环境传感器（温湿度）数据接入

职责：
  1. 接收 ESP32 的 HTTP 上报，落 SQLite
  2. 提供「最新值快照」，供 /api/ext/overview 注入 env 字段
  3. 提供历史点，供新标签页的 trend 曲线卡片使用

设计要点：
  * 纯标准库（sqlite3），不引入新依赖
  * 线程安全：所有数据库访问走同一把锁（web.py 是多线程 HTTP 服务）
  * 表结构简单，只追加，定期清理旧数据（保留 retention_days 天）

数据形态（注入 overview 的 env 字段）：

    "env": {
      "online": true,
      "age_s": 3.2,               # 距最后一次上报的秒数
      "device": "esp32-s3",
      "temp": 27.1,               # 最新温度
      "hum": 19.0,                # 最新湿度
      "ts": 1789038338.4,
      "count": 128,               # 累计条数
      "devices": [ {...}, ... ],  # 所有上报过的设备
      "points": [[ts, temp, hum]] # 最近窗口内的点，供曲线卡片
    }
"""
import os
import sqlite3
import threading
import time

_LOCK = threading.RLock()
_DB = None
_RETENTION_DAYS = 30
_HISTORY_MINUTES = 240          # 默认曲线窗口
_HISTORY_MAX_POINTS = 240
_ONLINE_WINDOW_S = 90           # 超过这个时间没上报就算离线

_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL    NOT NULL,
    device TEXT    NOT NULL,
    temp   REAL,
    hum    REAL,
    extra  TEXT
);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);
CREATE INDEX IF NOT EXISTS idx_readings_dev ON readings(device, ts);
"""


def _db_path() -> str:
    """默认与主数据同目录（config.DATA_DIR），源码/打包运行一致。"""
    override = os.environ.get("PROCWATCH_ENV_DB", "")
    if override:
        return override
    try:
        from . import config as _cfg
        return os.path.join(_cfg.DATA_DIR, "env.db")
    except Exception:
        here = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(os.path.dirname(here), "data", "env.db")


def _conn() -> sqlite3.Connection:
    global _DB
    if _DB is not None:
        return _DB
    with _LOCK:
        if _DB is None:
            path = _db_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            c = sqlite3.connect(path, check_same_thread=False, timeout=10)
            c.row_factory = sqlite3.Row
            # WAL 让读写并发更顺，多线程下更稳
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            c.executescript(_SCHEMA)
            c.commit()
            _DB = c
    return _DB


def init():
    """显式初始化（建库建表），启动时调用一次即可。"""
    try:
        _conn()
        return True
    except Exception:
        return False


def _num(v):
    """把上报值转成 float；转不了就返回 None（而不是抛异常）。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


_RECKON = {"n": 0}


def _maybe_cleanup():
    """每 2000 次上报清一次旧数据，避免库无限增长。"""
    _RECKON["n"] += 1
    if _RECKON["n"] % 2000 == 0:
        try:
            cleanup()
        except Exception:
            pass


def report(payload: dict) -> dict:
    """接收一次上报。payload 允许的键：device / temp / hum（或 temperature, humidity）"""
    device = str(payload.get("device") or payload.get("id") or "esp32").strip()[:64]
    temp = _num(payload.get("temp", payload.get("temperature")))
    hum = _num(payload.get("hum", payload.get("humidity")))
    ts = _num(payload.get("ts")) or time.time()

    # 明显越界的值直接丢掉，避免脏数据污染曲线
    if temp is not None and not (-40.0 <= temp <= 125.0):
        temp = None
    if hum is not None and not (0.0 <= hum <= 100.0):
        hum = None
    if temp is None and hum is None:
        return {"ok": False, "error": "no valid temp/hum"}

    extra = None
    for k in ("rssi", "vcc", "seq"):
        if k in payload:
            if extra is None:
                extra = {}
            extra[k] = payload[k]

    with _LOCK:
        c = _conn()
        c.execute(
            "INSERT INTO readings (ts, device, temp, hum, extra) VALUES (?,?,?,?,?)",
            (ts, device, temp, hum,
             None if extra is None else __import__("json").dumps(extra, ensure_ascii=False)),
        )
        c.commit()
    _maybe_cleanup()
    return {"ok": True, "ts": ts, "device": device, "temp": temp, "hum": hum}


def _rows(sql, args=()):
    with _LOCK:
        c = _conn()
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def cleanup():
    """清掉超过保留期的数据，顺带把 WAL 收敛一下。"""
    cutoff = time.time() - _RETENTION_DAYS * 86400
    with _LOCK:
        c = _conn()
        c.execute("DELETE FROM readings WHERE ts < ?", (cutoff,))
        n = c.total_changes
        c.commit()
    return n


def devices():
    """所有上报过的设备 + 各自最新一条。"""
    rows = _rows("""
        SELECT r.device, r.ts, r.temp, r.hum
        FROM readings r
        JOIN (SELECT device, MAX(ts) AS mts FROM readings GROUP BY device) m
          ON r.device = m.device AND r.ts = m.mts
        ORDER BY r.ts DESC
    """)
    now = time.time()
    out = []
    for r in rows:
        age = max(0.0, now - (r["ts"] or now))
        out.append({
            "device": r["device"],
            "ts": r["ts"],
            "temp": r["temp"],
            "hum": r["hum"],
            "age_s": round(age, 1),
            "online": age <= _ONLINE_WINDOW_S,
        })
    return out


def points(minutes=None, max_points=None):
    """历史点 [[ts, temp, hum], ...]，超过 max_points 就等间隔抽稀。"""
    minutes = int(minutes or _HISTORY_MINUTES)
    max_points = int(max_points or _HISTORY_MAX_POINTS)
    since = time.time() - minutes * 60
    rows = _rows(
        "SELECT ts, temp, hum FROM readings WHERE ts >= ? ORDER BY ts ASC", (since,))
    if not rows:
        # 窗口内没数据就退而取最近的一批，避免曲线空白
        rows = _rows("SELECT ts, temp, hum FROM readings ORDER BY ts DESC LIMIT 500")
        rows.reverse()
    if len(rows) > max_points > 0:
        step = len(rows) / float(max_points)
        picked = []
        i = 0.0
        while int(i) < len(rows):
            picked.append(rows[int(i)])
            i += step
        rows = picked
    return [[round(r["ts"], 1), r["temp"], r["hum"]] for r in rows]


def snapshot(minutes=None, max_points=None) -> dict:
    """给 overview 用的完整快照。任何异常都降级成空数据，绝不让桥挂掉。"""
    try:
        devs = devices()
        pts = points(minutes, max_points)
        with _LOCK:
            c = _conn()
            total = c.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
        latest = devs[0] if devs else None
        snap = {
            "online": bool(latest and latest["online"]),
            "device": latest["device"] if latest else None,
            "temp": latest["temp"] if latest else None,
            "hum": latest["hum"] if latest else None,
            "ts": latest["ts"] if latest else None,
            "age_s": latest["age_s"] if latest else None,
            "count": int(total or 0),
            "devices": devs,
            "points": pts,
            "history_minutes": int(minutes or _HISTORY_MINUTES),
        }
        # 温度/湿度是否越界，交给卡片做配色判断
        if latest:
            t = latest.get("temp")
            snap["temp_level"] = (
                "none" if t is None else
                "cold" if t < 18 else
                "comfort" if t <= 26 else
                "warm" if t <= 30 else "hot")
        return snap
    except Exception as e:
        return {"online": False, "error": repr(e), "devices": [], "points": [],
                "count": 0, "temp": None, "hum": None}
