# -*- coding: utf-8 -*-
"""MC 服务器端口监控线程：按配置周期性 TCP 探测，状态翻转时上报事件。"""
import socket, threading, time, queue
from . import config

class ServerState:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.state = "disabled" if not cfg.get("enabled", True) else "checking"  # up|down|checking|disabled
        self.fails = 0
        self.last_ok = None
        self.last_fail = None
        self.changed_at = time.time()
        self.latency_ms = None
        self.last_error = ""
        self.was_down = False          # 上次探测是否处于宕机状态（用于恢复判断）
        self.lock = threading.RLock()   # snapshot() 可能在持有锁时被调用，需可重入

    def key(self):
        return f"{self.cfg.get('host')}:{self.cfg.get('port')}"

    def snapshot(self):
        with self.lock:
            return {
                "name": self.cfg.get("name", ""),
                "host": self.cfg.get("host", ""),
                "port": self.cfg.get("port", 25565),
                "protocol": self.cfg.get("protocol", "tcp"),
                "enabled": self.cfg.get("enabled", True),
                "state": self.state,
                "fails": self.fails,
                "latency_ms": self.latency_ms,
                "last_error": self.last_error,
                "last_ok": self.last_ok,
                "last_fail": self.last_fail,
                "changed_at": self.changed_at,
            }

def _probe(host: str, port: int, timeout: float):
    """TCP 连通性探测，返回 (ok, latency_ms, err)"""
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            lat = (time.monotonic() - t0) * 1000
            return True, round(lat, 1), ""
    except socket.timeout:
        return False, None, "连接超时"
    except OSError as e:
        return False, None, str(e)

class MCChecker(threading.Thread):
    """周期性检查所有已启用的服务器；状态翻转通过 out_q 上报事件。"""
    def __init__(self, out_q: queue.Queue, cfg_provider, interval: float = 30):
        super().__init__(name="mc-checker", daemon=True)
        self.out_q = out_q
        self.cfg_provider = cfg_provider
        self.interval = interval
        self._stop = threading.Event()
        self._states = {}
        self._lock = threading.RLock()

    def stop(self):
        self._stop.set()

    def _ensure_states(self, servers):
        with self._lock:
            for s in servers:
                key = s.get("host") + ":" + str(s.get("port"))
                if key not in self._states:
                    self._states[key] = ServerState(s)
                else:
                    self._states[key].cfg = s
                    self._states[key].state = "disabled" if not s.get("enabled", True) else self._states[key].state

    def snapshots(self):
        cfg = self.cfg_provider()
        servers = cfg.get("mc", {}).get("servers", [])
        self._ensure_states(servers)
        keys = {s.get("host") + ":" + str(s.get("port")) for s in servers}
        with self._lock:
            # 移除已从配置删除的服务器状态
            for k in list(self._states):
                if k not in keys:
                    del self._states[k]
            return [self._states[k].snapshot() for k in sorted(self._states)]

    def run(self):
        while not self._stop.is_set():
            try:
                cfg = self.cfg_provider()
                mc = cfg.get("mc", {})
                interval = mc.get("check_interval_s", 30) or 30
                timeout = mc.get("connect_timeout_s", 5) or 5
                threshold = mc.get("fail_threshold", 3) or 3
                self.interval = interval
                servers = mc.get("servers", [])
                self._ensure_states(servers)
                for s in servers:
                    if not s.get("enabled", True):
                        continue
                    key = s.get("host") + ":" + str(s.get("port"))
                    st = self._states.get(key)
                    if st is None:
                        continue
                    ok, lat, err = _probe(s.get("host"), s.get("port"), timeout)
                    with st.lock:
                        now = time.time()
                        was_down_before = st.state == "down"
                        if ok:
                            st.latency_ms = lat
                            st.last_ok = now
                            st.last_error = ""
                            st.fails = 0
                            if st.state != "up":
                                st.state = "up"
                                st.changed_at = now
                                # 从宕机恢复
                                if was_down_before and st.was_down:
                                    self.out_q.put(("mc_recovery", s, st.snapshot()))
                                st.was_down = False
                        else:
                            st.last_error = err
                            st.last_fail = now
                            st.fails += 1
                            if st.state == "up" or st.state == "checking":
                                st.state = "down" if st.fails >= threshold else "checking"
                            elif st.state == "down":
                                pass
                            if st.fails >= threshold and st.state != "down":
                                st.state = "down"
                                st.changed_at = now
                            if st.state == "down" and st.fails == threshold:
                                # 首次判定宕机
                                self.out_q.put(("mc_down", s, st.snapshot()))
                                st.was_down = True
            except Exception as e:
                self.out_q.put(("internal", {}, {"error": "mc checker: " + str(e)}))
            # 睡眠（可被打断）
            self._stop.wait(max(interval, 5))
