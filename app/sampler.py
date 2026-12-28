# -*- coding: utf-8 -*-
"""进程采样引擎：
- 每 sample_interval_s 全进程快照一次 CPU/内存；
- 按 bucket_period_s 切“时段桶”，桶内累计各进程 CPU 秒与平均内存，落盘 SQLite；
- 维持实时快照供 /api/ext/overview 的 history / system 使用；
- 可选高 CPU/内存告警（默认关闭，需在设置中打开）。
"""
import collections, threading, time, queue
import psutil
from . import config, store

class Sampler(threading.Thread):
    def __init__(self, out_q: queue.Queue, cfg_provider, interval: float = 2.0):
        super().__init__(name="sampler", daemon=True)
        self.out_q = out_q
        self.cfg = cfg_provider
        self.interval = interval
        self._stop = threading.Event()

        self._lock = threading.RLock()
        self._buckets = {}            # ts -> bucket
        self._cur_ts = 0
        self._prev = {}               # pid -> [cpu_total_sec, rss]
        self._live_cpu_pct = 0.0
        self._live_mem_pct = 0.0
        self._live_proc_count = 0     # 上一拍扫到的进程数（overview 直接读，别再 pids()）
        self._live_net = (0.0, 0.0)
        self._mem_high_streak = 0
        self._mem_alerted = False
        self.start_time = time.time()
        self.tick_count = 0
        # 内存环形缓冲：供新标签页 CPU/内存 时间轴曲线使用（(ts, cpu_pct, mem_pct)）
        # 21600 点 @2s ≈ 12 小时
        self._history = collections.deque(maxlen=21600)
        self._hist_cache = {"at": 0.0, "key": None, "val": None}

    def stop(self):
        self._stop.set()

    def _cfg(self):
        try:
            return self.cfg()
        except Exception:
            return {}

    def period_s(self):
        return max(int(self._cfg().get("bucket_period_s", 300) or 300), 10)

    # ---------------- 桶维护 ----------------
    def _ensure_bucket(self, ts: int):
        if self._cur_ts != ts:
            if self._cur_ts:
                self._flush(self._cur_ts)
            self._cur_ts = ts
            self._buckets[ts] = {
                "procs": {},                 # pid -> {name, exe, cpu_sec, mem_kb_sum, mem_kb_max, count}
                "cpu_pct_sum": 0.0,          # 机器总 CPU% 累积（0-100）
                "total_cpu_sec": 0.0,        # 全进程 CPU 秒总和（多核绝对值）
                "mem_kb_sum": 0.0,           # 每 tick 总内存累积
                "samples": 0,
                "peak_alive": 0,
            }
        return self._buckets[ts]

    def _flush(self, ts: int):
        b = self._buckets.pop(ts, None)
        if not b:
            return
        samples = b["samples"] or 1
        rows = []
        for pid, p in b["procs"].items():
            rows.append({
                "pid": pid, "name": p["name"],
                "cpu_sec": round(p["cpu_sec"], 3),
                "cpu_pct_avg": round(p["cpu_pct_sum"] / max(p["count"], 1), 2),
                "mem_kb": int(p["mem_kb_sum"] / max(p["count"], 1)),
                "mem_kb_max": int(p["mem_kb_max"]),
                "count": p["count"],
            })
        rows.sort(key=lambda x: x["cpu_sec"], reverse=True)
        n_procs = len(rows)
        # 只留 top N：旧实现把整台机器的进程表（本机 ~1000 个进程 ≈ 70 KB/桶）
        # 全塞进 SQLite，250 MB 库里有 249 MB 是这块，而历史曲线根本不用它。
        try:
            keep = int(self._cfg().get("bucket_top_procs", 10) or 10)
        except Exception:
            keep = 10
        arr = rows[:max(1, min(keep, 200))] if keep > 0 else []
        total_mem = b["mem_kb_sum"] / samples
        out = {
            "procs": arr,
            "n_procs": n_procs,
            "cpu_pct_avg": round(b["cpu_pct_sum"] / samples, 1),
            "cpu_sec_total": round(b["total_cpu_sec"], 2),
            "mem_kb": int(total_mem),
            "samples": samples,
            "peak_alive": b["peak_alive"],
            "start": ts,
        }
        store.put_bucket(ts, self.period_s(), out)
        cfg = self._cfg()
        try:
            store.maintain(
                buckets_keep=max(int(cfg.get("retention_buckets", 20160)), 24),
                events_days=int(cfg.get("retention_events_days", 14) or 14),
                mails_days=int(cfg.get("retention_mails_days", 30) or 30))
        except Exception as e:
            print("store maintain error:", e)

    # ---------------- 主循环 ----------------
    def run(self):
        try:
            self._live_cpu_pct = psutil.cpu_percent(interval=None) or 0.0
        except Exception:
            pass
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self._tick()
            except Exception as e:
                self.out_q.put(("internal", {}, {"error": "sampler: " + repr(e)}))
            wait = max(self.interval - (time.monotonic() - t0), 0.05)
            self._stop.wait(wait)

    def _tick(self):
        try:
            c = psutil.cpu_percent(interval=None)
            if c is not None:
                self._live_cpu_pct = c
        except Exception:
            pass
        try:
            self._live_mem_pct = psutil.virtual_memory().percent
        except Exception:
            pass

        now = time.time()
        cores = max(psutil.cpu_count() or 1, 1)
        ts = int(now // self.period_s()) * self.period_s()

        with self._lock:
            b = self._ensure_bucket(ts)
            seen = set()
            alive = 0
            tick_mem = 0.0
            proc_cpu_pcts = []   # (pid, name, cpu_pct_machine, rss_kb)
            for pr in psutil.process_iter(["pid", "name", "exe"]):
                pid = pr.info["pid"]
                try:
                    name = pr.info["name"] or "?"
                    exe = pr.info.get("exe") or ""
                except Exception:
                    continue
                # 空闲进程不计入饼图（否则会占满份额）
                if name in ("System Idle Process", "Idle", ""):
                    continue
                try:
                    ct = pr.cpu_times()
                    rss = pr.memory_info().rss
                except Exception:
                    continue
                cpu_t = ct.user + ct.system
                prev = self._prev.get(pid)
                d_cpu = max(cpu_t - prev[0], 0.0) if prev else 0.0   # prev[0] 才是 CPU 累计秒
                self._prev[pid] = [cpu_t, rss]
                seen.add(pid)
                alive += 1
                rss_kb = rss / 1024.0
                tick_mem += rss_kb
                p = b["procs"].setdefault(pid, {
                    "name": name, "exe": exe, "cpu_sec": 0.0,
                    "cpu_pct_sum": 0.0, "mem_kb_sum": 0.0, "mem_kb_max": 0, "count": 0})
                p["name"] = name
                p["exe"] = exe
                p["cpu_sec"] += d_cpu
                p["cpu_pct_sum"] += d_cpu / self.interval / cores * 100.0
                p["mem_kb_sum"] += rss_kb
                p["count"] += 1
                if rss_kb > p["mem_kb_max"]:
                    p["mem_kb_max"] = rss_kb
                proc_cpu_pcts.append((pid, name, d_cpu / self.interval / cores * 100.0))
            # 清理不存在的进程记录
            for pid in list(self._prev.keys()):
                if pid not in seen and pid not in b["procs"]:
                    del self._prev[pid]
            b["samples"] += 1
            b["cpu_pct_sum"] += self._live_cpu_pct
            b["mem_kb_sum"] += tick_mem
            b["total_cpu_sec"] += sum(c[2] for c in proc_cpu_pcts) / 100.0 * cores * self.interval
            b["peak_alive"] = max(b["peak_alive"], alive)
            self.tick_count += 1
            self._live_proc_count = alive
            self._history.append((int(now), round(self._live_cpu_pct, 1), round(self._live_mem_pct, 1)))

        self._check_high_cpu(proc_cpu_pcts, now)
        self._check_high_mem(now)

    # ---------------- 告警检测 ----------------
    def _check_high_cpu(self, proc_cpu_pcts, now):
        a = self._cfg().get("alerts", {})
        if not a.get("high_cpu_alert"):
            return
        thr = float(a.get("high_cpu_percent", 80))
        dur = float(a.get("high_cpu_duration_min", 2)) * 60
        with self._lock:
            hist = getattr(self, "_cpu_hist", None)
            if hist is None:
                hist = collections.defaultdict(lambda: collections.deque(maxlen=720))
                self._cpu_hist = hist
            for pid, name, pct in proc_cpu_pcts:
                if name in ("System Idle Process", "Idle", ""):
                    continue
                h = hist[pid]
                h.append((now, pct))
            # 清理过期
            for pid in list(hist.keys()):
                while hist[pid] and now - hist[pid][0][0] > dur + 120:
                    hist[pid].popleft()
                if not hist[pid]:
                    del hist[pid]
            alerted = getattr(self, "_cpu_alerted", {})
            for pid, h in list(hist.items()):
                vals = [x[1] for x in h]
                span = now - h[0][0]
                avg = sum(vals) / len(vals)
                if avg > thr and span >= dur and pid not in alerted:
                    alerted[pid] = now
                    name = next((n for p2, n, _ in proc_cpu_pcts if p2 == pid), "?")
                    self.out_q.put(("cpu_alert", {}, {
                        "pid": pid, "name": name,
                        "avg_pct": round(avg, 1), "threshold": thr,
                        "duration_s": int(span), "ts": int(now)}))
                elif avg < thr * 0.5:
                    alerted.pop(pid, None)
            self._cpu_alerted = alerted

    def _check_high_mem(self, now):
        a = self._cfg().get("alerts", {})
        if not a.get("high_mem_alert"):
            self._mem_high_streak = 0
            return
        thr = float(a.get("high_mem_percent", 92))
        dur = float(a.get("high_mem_duration_min", 2)) * 60
        if self._live_mem_pct >= thr:
            self._mem_high_streak += 1
        else:
            self._mem_high_streak = 0
            self._mem_alerted = False
        if self._mem_high_streak * self.interval >= dur and not self._mem_alerted:
            self._mem_alerted = True
            self.out_q.put(("mem_alert", {}, {
                "mem_pct": round(self._live_mem_pct, 1), "threshold": thr, "ts": int(now)}))

    # ---------------- 时间轴曲线 ----------------
    def history(self, minutes: int = 60, max_points: int = 240) -> dict:
        """返回最近 minutes 分钟的 CPU/内存时间轴（降采样到 max_points 个点）。

        返回结构：
          {"minutes":.., "interval_s":.., "from":ts, "to":ts,
           "points": [[ts, cpu_pct, mem_pct], ...],
           "peak": {"cpu":.., "mem":..}, "avg": {"cpu":.., "mem":..}}
        """
        minutes = max(int(minutes or 60), 1)
        max_points = max(int(max_points or 240), 10)
        # 缓存 1 秒：环形缓冲最多 21600 个点，扫一遍 + 分桶约 5 ms；卡片 1~3 秒轮询一次，
        # 同一秒内的重复请求直接吃缓存（采样间隔本身是 2 秒，数据不会更"新"）。
        key = (minutes, max_points)
        if self._hist_cache["key"] == key and time.time() - self._hist_cache["at"] < 1.0:
            return self._hist_cache["val"]
        now = int(time.time())
        start = now - minutes * 60
        with self._lock:
            rows = [r for r in self._history if r[0] >= start]
        if not rows:
            return {"minutes": minutes, "interval_s": self.interval, "from": start, "to": now,
                    "points": [], "peak": {"cpu": 0, "mem": 0}, "avg": {"cpu": 0, "mem": 0}}
        # 按时间分桶平均，保证曲线平滑且点数可控
        span = max(now - rows[0][0], 1)
        bucket = max(span / max_points, 1.0)
        buckets = {}
        for ts, c, m in rows:
            k = int((ts - rows[0][0]) // bucket)
            acc = buckets.setdefault(k, [0, 0.0, 0.0, 0])
            acc[0] = ts
            acc[1] += c
            acc[2] += m
            acc[3] += 1
        pts = []
        for k in sorted(buckets):
            ts, cs, ms, n = buckets[k]
            pts.append([ts, round(cs / n, 1), round(ms / n, 1)])
        cpus = [p[1] for p in pts]
        mems = [p[2] for p in pts]
        out = {
            "minutes": minutes,
            "interval_s": self.interval,
            "from": rows[0][0],
            "to": rows[-1][0],
            "points": pts,
            "peak": {"cpu": max(cpus), "mem": max(mems)},
            "avg": {"cpu": round(sum(cpus) / len(cpus), 1), "mem": round(sum(mems) / len(mems), 1)},
        }
        self._hist_cache.update({"at": time.time(), "key": key, "val": out})
        return out

    # ---------------- Web 快照 ----------------
    def live_brief(self) -> dict:
        """只回几个数字，**不进锁、不遍历进程表**。

        overview 是每 1~3 秒被卡片轮询的高频接口，原来它调 live_status()，
        那会把当前桶里 300~1000 个进程全部 round 一遍（实测 5~10 ms/次，
        占整个 overview 成本的三成）。这几个字段本质上是采样线程写好的标量，
        直接读就行。
        """
        return {
            "uptime_s": int(time.time() - self.start_time),
            "ticks": self.tick_count,
            "interval_s": self.interval,
            "period_s": self.period_s(),
            "cpu_pct": round(self._live_cpu_pct, 1),
            "mem_pct": round(self._live_mem_pct, 1),
            "proc_count": self._live_proc_count,
        }

    def live_status(self) -> dict:
        with self._lock:
            now = time.time()
            cur = self._buckets.get(self._cur_ts)
            info = {
                "uptime_s": int(time.time() - self.start_time),
                "ticks": self.tick_count,
                "interval_s": self.interval,
                "period_s": self.period_s(),
                "bucket_ts": self._cur_ts,
                "bucket_elapsed_s": int(now - self._cur_ts) if self._cur_ts else 0,
                "cpu_pct": round(self._live_cpu_pct, 1),
                "mem_pct": round(self._live_mem_pct, 1),
                "cores": psutil.cpu_count(),
            }
            if cur:
                rows = []
                for pid, p in cur["procs"].items():
                    rows.append({
                        "pid": pid, "name": p["name"], "exe": p.get("exe", ""),
                        "cpu_sec": round(p["cpu_sec"], 3),
                        "cpu_pct_avg": round(p["cpu_pct_sum"] / max(p["count"], 1), 2),
                        "mem_kb": int(p["mem_kb_sum"] / max(p["count"], 1)),
                        "count": p["count"],
                    })
                total_cpu = sum(r["cpu_sec"] for r in rows) or 1.0
                total_mem = sum(r["mem_kb"] for r in rows) or 1.0
                rows.sort(key=lambda r: r["cpu_sec"], reverse=True)
                for r in rows[:15]:
                    r["cpu_share"] = round(r["cpu_sec"] / total_cpu * 100, 2)
                    r["mem_share"] = round(r["mem_kb"] / total_mem * 100, 2)
                top_cpu = rows[:15]
                top_mem = sorted(rows, key=lambda r: r["mem_kb"], reverse=True)[:15]
                info["top_cpu"] = top_cpu
                info["top_mem"] = top_mem
                info["samples"] = cur["samples"]
                info["total_cpu_sec"] = round(cur["total_cpu_sec"], 2)
                info["cpu_pct_avg"] = round(cur["cpu_pct_sum"] / max(cur["samples"], 1), 1)
                info["total_mem_kb"] = int(cur["mem_kb_sum"] / max(cur["samples"], 1))
                info["peak_alive"] = cur["peak_alive"]
                info["partial"] = True
            return info
