# -*- coding: utf-8 -*-
"""ProcWatch 数据服务（ThreadingHTTPServer，默认仅监听 127.0.0.1）。

    只对外提供 JSON 数据接口（/api/*、/api/ext/*、/health），不含任何页面。
"""
import base64, json, os, re, socket, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import config, store
from . import navapi
from . import envapi

class App:
    """全局运行时状态容器"""
    def __init__(self):
        self.sampler = None
        self.checker = None
        self.engine = None
        self.sender = None
        self.plugins = None
        self.port = None
        self.started_at = time.time()

APP = App()

def _cors_origin() -> str:
    try:
        return str((config.get().get("nav") or {}).get("cors_origin", "") or "")
    except Exception:
        return ""


def _send_json(h, obj, code=200):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Content-Length", str(len(data)))
    # 内网跨源访问（其他电脑上的扩展 / 普通网页兜底）需要 CORS
    if str(getattr(h, "path", "")).startswith("/api/ext/"):
        origin = _cors_origin()
        if origin:
            h.send_header("Access-Control-Allow-Origin", origin)
            h.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            h.send_header("Access-Control-Allow-Headers", "*")
            h.send_header("Vary", "Origin")
    h.end_headers()
    h.wfile.write(data)

def _read_body(h) -> dict:
    try:
        ln = int(h.headers.get("Content-Length") or 0)
        if ln <= 0:
            return {}
        raw = h.rfile.read(ln)
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}

def _read_raw(h) -> bytes:
    """读原始请求体（插件包上传走这条，不走 JSON）。"""
    try:
        ln = int(h.headers.get("Content-Length") or 0)
        if ln <= 0:
            return b""
        return h.rfile.read(ln)
    except Exception:
        return b""

class Handler(BaseHTTPRequestHandler):
    server_version = "ProcWatch/1.0"
    protocol_version = "HTTP/1.1"
    # keep-alive 空闲超时（秒）：避免客户端挂着的连接无限占线程，
    # 超时后服务端主动关闭，客户端连接池会重建连接。
    timeout = 30

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免刷屏

    # ---------- helpers ----------
    def _status_payload(self):
        import time as _t
        _t0 = _t.time()
        cfg = config.get()
        _t1 = _t.time()
        st = APP.sampler.live_status() if APP.sampler else {}
        _t2 = _t.time()
        mc = APP.checker.snapshots() if APP.checker else []
        _t3 = _t.time()
        ev = store.recent_events(25)
        ml = store.recent_mails(12)
        _t4 = _t.time()
        eng = APP.engine.status() if APP.engine else {}
        _t5 = _t.time()
        up = int(_t.time() - APP.started_at)
        if _t5 - _t0 > 0.3:
            print(f"[diag] status payload slow: cfg={(_t1-_t0)*1000:.0f}ms sampler={(_t2-_t1)*1000:.0f}ms checker={(_t3-_t2)*1000:.0f}ms store={(_t4-_t3)*1000:.0f}ms engine={(_t5-_t4)*1000:.0f}ms", flush=True)
        return {
            "now": time.time(),
            "now_str": time.strftime("%Y-%m-%d %H:%M:%S"),
            "uptime_s": up,
            "version": config.VERSION,
            "hostname": os.environ.get("COMPUTERNAME", ""),
            "sampler": st,
            "mc": mc,
            "events": ev,
            "mails": ml,
            "alert": eng,
            "bucket_period_s": cfg.get("bucket_period_s", 300),
        }

    def do_OPTIONS(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/ext/"):
            self.send_response(204)
            origin = _cors_origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    # ---------- routing ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path == "/api/status":
                _send_json(self, self._status_payload())
            elif path == "/api/probe_sampler":
                _send_json(self, {"sampler": APP.sampler.live_status() if APP.sampler else None})
            elif path == "/api/probe_checker":
                _send_json(self, {"mc": APP.checker.snapshots() if APP.checker else []})
            elif path == "/api/probe_engine":
                _send_json(self, {"engine": APP.engine.status() if APP.engine else None})
            elif path == "/api/probe_store":
                _send_json(self, {"events": len(store.recent_events(5)), "mails": len(store.recent_mails(5))})
            elif path == "/api/mc":
                mc = APP.checker.snapshots() if APP.checker else []
                _send_json(self, {"mc": mc})
            elif path == "/api/events":
                _send_json(self, {"events": store.recent_events(100)})
            elif path == "/api/mails":
                _send_json(self, {"mails": store.recent_mails(50), "pending": store.pending_mails()})
            elif path == "/api/buckets":
                try:
                    lim = int(self.path.split("limit=", 1)[1].split("&")[0])
                except Exception:
                    lim = 200
                _send_json(self, {"buckets": store.list_buckets(max(1, min(lim, 2000)))})
            elif path.startswith("/api/bucket/"):
                try:
                    ts = int(path.rsplit("/", 1)[1])
                except Exception:
                    ts = 0
                b = store.get_bucket(ts)
                _send_json(self, {"bucket": b})
            elif path == "/api/config":
                _send_json(self, {"config": config.get()})
            elif path == "/api/healthz":
                _send_json(self, {"ok": True, "t": time.time()})
            # ---------- 新标签页数据桥接 NavBridge ----------
            elif path == "/api/ext/overview":
                cfg = config.get()
                q = parse_qs(urlparse(self.path).query)
                only = (q.get("only") or [None])[0]
                payload = navapi.overview(
                    cfg,
                    sampler=APP.sampler,
                    checker=APP.checker,
                )
                port = int(cfg.get("port", 8600) or 8600)
                payload["endpoints"] = navapi.endpoints(port)
                payload["env"] = envapi.snapshot()
                # 插件注入（如健康插件的 health 字段）；插件异常一律降级，不影响 overview
                try:
                    if APP.plugins is not None:
                        APP.plugins.inject_overview(cfg, payload)
                except Exception as e:
                    print("[warn] 插件注入 overview 失败: %r" % (e,), flush=True)
                if only:
                    wanted = [x.strip() for x in str(only).split(",") if x.strip()]
                    if wanted:
                        keep = {"now", "now_str", "source", "schema", "stale"}
                        payload = {k: v for k, v in payload.items() if k in keep or k in wanted}
                _send_json(self, payload)
            elif path == "/api/ext/detail":
                # 重数据（MCSM 实例/日志、磁盘、隧道）——卡片侧低频路径，
                # 与 overview 合并后字段名不变，所以卡片不用改
                cfg = config.get()
                payload = navapi.detail(cfg, sampler=APP.sampler, checker=APP.checker)
                try:
                    if APP.plugins is not None:
                        APP.plugins.inject_overview(cfg, payload)
                except Exception:
                    pass
                _send_json(self, payload)
            elif path == "/api/ext/history":
                q = parse_qs(urlparse(self.path).query)
                try:
                    minutes = int((q.get("minutes") or ["60"])[0])
                except Exception:
                    minutes = 60
                try:
                    points = int((q.get("points") or ["240"])[0])
                except Exception:
                    points = 240
                if APP.sampler is None:
                    _send_json(self, {"points": [], "minutes": minutes})
                else:
                    _send_json(self, APP.sampler.history(minutes=minutes, max_points=points))
            elif path == "/api/ext/endpoints":
                port = int(config.get().get("port", 8600) or 8600)
                eps = navapi.endpoints(port)
                _send_json(self, {
                    "port": port,
                    "ipv6_enabled": bool(config.get().get("enable_ipv6", True)),
                    "hostname": os.environ.get("COMPUTERNAME", ""),
                    "endpoints": eps,
                    # 便于客户端直接使用：IPv4 优先，IPv6 兜底
                    "urls": [e["url"] for e in eps],
                })
            elif path == "/api/ext/disks":
                _send_json(self, {"disks": navapi.disks()})
            elif path == "/api/ext/tunnels":
                _send_json(self, {"tunnels": navapi.tunnels(config.get())})
            elif path == "/api/ext/mcsm":
                # 先探活（300ms 内失败即离线），只有面板真的活着才去登录拉实例，
                # 避免面板没启动时每个请求都等 6s 超时
                cfg = config.get()
                mcfg = (cfg.get("nav") or {}).get("mcsm") or {}
                light = navapi.MCSM.online(mcfg)
                if light.get("online"):
                    full = navapi.MCSM.instances(mcfg)
                    full.setdefault("latency_ms", light.get("latency_ms"))
                    full.setdefault("checked_at", light.get("checked_at"))
                    light = full
                _send_json(self, light)
            elif path == "/api/ext/mcsm/logs":
                q = parse_qs(urlparse(self.path).query)
                uuid = (q.get("uuid") or [""])[0]
                try:
                    lines = int((q.get("lines") or ["12"])[0])
                except Exception:
                    lines = 12
                _send_json(self, {"uuid": uuid, "lines": navapi.mcsm_logs(config.get(), uuid, lines)})
            elif path == "/api/ext/env":
                q = parse_qs(urlparse(self.path).query)
                try:
                    minutes = int((q.get("minutes") or ["240"])[0])
                except Exception:
                    minutes = 240
                try:
                    pts = int((q.get("points") or ["240"])[0])
                except Exception:
                    pts = 240
                _send_json(self, envapi.snapshot(minutes=minutes, max_points=pts))
            elif path == "/api/ext/plugins":
                # 已加载插件清单（名字/标题/版本/overview_key/route_prefix/加载状态）
                _send_json(self, {
                    "plugins": APP.plugins.list_loaded() if APP.plugins else [],
                    "stats": APP.plugins.stats() if APP.plugins else {"count": 0, "loaded": 0},
                })
            elif path == "/health":
                # 供外部探活/版本核对（打包形态也保持一致）
                _send_json(self, {"ok": True, "version": config.VERSION})
            else:
                # 插件路由兜底：/api/ext/* 中未内置的路径交给插件 handle_route()
                handled = False
                if APP.plugins is not None and path.startswith("/api/ext/"):
                    try:
                        res = APP.plugins.handle_route(
                            path, parse_qs(urlparse(self.path).query), config.get())
                    except Exception as e:
                        res = None
                        print("[warn] 插件路由异常: %r" % (e,), flush=True)
                    if res is not None:
                        code, obj = (res if isinstance(res, tuple) else (200, res))
                        _send_json(self, obj, code)
                        handled = True
                if not handled:
                    _send_json(self, {"error": "not found", "path": path}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                _send_json(self, {"error": repr(e)}, 500)
            except Exception:
                pass

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            if path == "/api/env/report":
                _send_json(self, envapi.report(_read_body(self)))
            elif path == "/api/config":
                patch = _read_body(self)
                cfg = config.update(patch)
                # 通知各线程重新读取
                _send_json(self, {"ok": True, "config": cfg})
            elif path == "/api/plugins/import":
                # 导入插件包（zip），装完立刻热加载。三种投递方式任选其一：
                #   1) 原始 zip 体：Content-Type: application/zip
                #   2) JSON {"path": "packs\\weather-1.0.0.zip"}   ← 本机命令行最省事
                #   3) JSON {"zip_base64": "UEsDB..."}
                # 可选 "overwrite": true 覆盖同名插件目录。
                # 注意：reload 只增不减，卸载插件仍需重启（见 PLUGIN-SPEC §8）。
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                overwrite = False
                if ctype in ("application/zip", "application/x-zip-compressed",
                             "application/octet-stream"):
                    src = _read_raw(self)
                else:
                    body = _read_body(self)
                    overwrite = bool(body.get("overwrite"))
                    if body.get("path"):
                        src = str(body.get("path"))
                    elif body.get("zip_base64"):
                        try:
                            src = base64.b64decode(str(body.get("zip_base64")))
                        except Exception as exc:  # noqa: BLE001
                            _send_json(self, {"ok": False,
                                              "error": "zip_base64 解码失败: %r" % (exc,)}, 400)
                            return
                    else:
                        _send_json(self, {"ok": False,
                                          "error": "需要 zip 请求体，或 JSON 里的 path / zip_base64"}, 400)
                        return
                if APP.plugins is None:
                    _send_json(self, {"ok": False, "error": "插件宿主未启动"}, 503)
                    return
                try:
                    info = APP.plugins.install_pack(src, overwrite=overwrite)
                except ValueError as exc:
                    _send_json(self, {"ok": False, "error": str(exc)}, 400)
                    return
                pl = APP.plugins.reload(lambda: config.get())
                _send_json(self, {"ok": True, "installed": info, "plugins": pl})
            elif path == "/api/action":
                body = _read_body(self)
                act = body.get("action", "")
                if act == "test_mail":
                    ok = APP.engine.send_manual_test() if APP.engine else False
                    _send_json(self, {"ok": ok})
                elif act == "simulate_mc_down":
                    ok = APP.engine.simulate_mc_down() if APP.engine else False
                    _send_json(self, {"ok": ok})
                elif act == "open_dashboard":
                    webbrowser.open("http://127.0.0.1:%d/" % config.get().get("port", 8600))
                    _send_json(self, {"ok": True})
                elif act == "reload_config":
                    config.reload()
                    _send_json(self, {"ok": True, "config": config.get()})
                elif act == "reload_plugins":
                    pl = APP.plugins.reload(lambda: config.get()) if APP.plugins else []
                    _send_json(self, {"ok": True, "plugins": pl})
                elif act == "ping":
                    _send_json(self, {"pong": time.time()})
                elif act == "set_display_names":
                    # 整体替换“进程显示名”映射: {原始进程名: 友好名}，空串=删除
                    mp = body.get("map")
                    if not isinstance(mp, dict):
                        _send_json(self, {"error": "map required"}, 400)
                    else:
                        clean = {}
                        for k, v in mp.items():
                            if isinstance(k, str) and k.strip():
                                clean[k.strip()] = str(v if v is not None else "").strip()
                        cfg = config.get()
                        cfg["display_names"] = clean
                        config.save(cfg)
                        _send_json(self, {"ok": True, "display_names": clean})
                else:
                    _send_json(self, {"error": "unknown action"}, 400)
            else:
                _send_json(self, {"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                _send_json(self, {"error": repr(e)}, 500)
            except Exception:
                pass


_QUIET_EXC = (ConnectionAbortedError, ConnectionResetError, BrokenPipeError,
              ConnectionError, TimeoutError, socket.timeout)


class _QuietHTTPServer(ThreadingHTTPServer):
    """客户端断开连接不该被当成服务端错误。

    浏览器/卡片会提前建连再放弃（预连接、连接池回收、页面刷新），旧实现让
    socketserver 默认的 handle_error 打整段 traceback 到 stderr——48 小时攒了
    879 条、0.54 MB，纯噪音还占写盘。这里把连接类异常静音，真异常照旧打印。
    """
    daemon_threads = True
    request_queue_size = 128   # 默认只有 5，跨机高并发时会偶发连接被拒

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, _QUIET_EXC):
            return
        super().handle_error(request, client_address)


class _V6HTTPServer(_QuietHTTPServer):
    """IPv6 监听。显式把 IPV6_V6ONLY 设为 1，避免与 IPv4 的 0.0.0.0 绑定冲突。"""
    address_family = socket.AF_INET6
    daemon_threads = True
    request_queue_size = 128   # 默认只有 5，跨机高并发时会偶发连接被拒

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        except Exception:
            pass
        return super().server_bind()


class Server:
    """同时监听 IPv4 与 IPv6：

    - IPv4: <bind_host>:<port>（默认 0.0.0.0，内网其他电脑可直接访问）
    - IPv6: <bind_host_v6>:<port>（默认 ::，作为内网 IPv4 不可达时的兜底）
    """

    def __init__(self, host: str, port: int, host_v6: str = "::", enable_ipv6: bool = True):
        self.host = host
        self.host_v6 = host_v6
        self.port = port
        self.enable_ipv6 = enable_ipv6
        self.httpd = None       # IPv4（保持兼容）
        self.httpd6 = None      # IPv6
        self._threads = []
        self.actual_port = port

    def start(self):
        # IPv4（绑 0 端口时取回真实端口，供 IPv6 复用）
        self.httpd = _QuietHTTPServer((self.host, self.port), Handler)
        self.httpd.daemon_threads = True
        self.httpd.request_queue_size = 128   # 默认只有 5，跨机高并发时会偶发连接被拒
        self.actual_port = self.httpd.server_address[1]
        self._spawn(self.httpd, "httpd4")

        if self.enable_ipv6:
            try:
                self.httpd6 = _V6HTTPServer((self.host_v6, self.actual_port), Handler)
                self._spawn(self.httpd6, "httpd6")
            except Exception as e:
                self.httpd6 = None
                print("[warn] IPv6 监听失败（%s:%d）：%r" % (self.host_v6, self.actual_port, e), flush=True)
        # 预热：首请求不再付 psutil/网卡枚举/快照第一轮的冷启动开销
        try:
            navapi.warmup(config.get(), self.actual_port)
        except Exception:
            pass
        return self

    def _spawn(self, srv, name):
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self):
        for srv in (self.httpd, self.httpd6):
            try:
                if srv:
                    srv.shutdown()
                    srv.server_close()
            except Exception:
                pass
