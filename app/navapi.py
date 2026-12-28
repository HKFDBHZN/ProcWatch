# -*- coding: utf-8 -*-
"""NavBridge —— 为 Edge「新标签页」扩展提供本机聚合数据。

对外只读，不修改任何系统状态。数据分五块：
1. system   : CPU / 内存 / 运行时长 / 主机信息
2. history  : 由采样器内存环形缓冲提供的 CPU/内存时间轴（供曲线图）
3. disks    : 各盘符占用比例
4. tunnels  : 后台穿透/VPN 进程状态（樱花映射、Radmin VPN(小蓝盾)、小火箭VPN…）
5. mcsm     : MCSManager 面板实例状态 + 最近日志
另附 procwatch 自身的 MC 端口探测结果（来自 MCChecker）。
"""
import ctypes
import glob
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar

import psutil

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[=>]")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MCSM_DEFAULT_ROOT = ""
MCSM_DEFAULT_URL = "http://127.0.0.1:23333"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def strip_ansi(text: str) -> str:
    """去掉终端 ANSI 转义序列与 \r，保留可读文本。"""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = ANSI_RE.sub("", text)
    text = CTRL_RE.sub("", text)
    return text


def _volume_info(mount: str):
    """返回 (卷标, 文件系统)。失败返回空串。"""
    try:
        if not mount.endswith("\\"):
            mount += "\\"
        name = ctypes.create_unicode_buffer(261)
        fsname = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(mount), name, 261, None, None, None, fsname, 261)
        if ok:
            return name.value, fsname.value
    except Exception:
        pass
    return "", ""


def _fmt_gb(n: float) -> float:
    return round(float(n) / (1024 ** 3), 1)


# --------------------------------------------------------------------------- #
# 磁盘
# --------------------------------------------------------------------------- #
# 磁盘占用：`_volume_info()` 每个卷要问一次 Windows（GetVolumeInformation），
# 实测整份 disks() 要 27 ms；而磁盘占用是"分钟级"变化的数据，后台快照每 2 s
# 采一次纯属浪费（占整机 CPU 的一个百分点）。这里给结果加 10 s 缓存，
# 想要更新鲜就把 nav.snapshot_ttl_s 调小——两者取小即可。
_DISKS_CACHE = {"at": 0.0, "data": None}
_DISKS_TTL = 10.0


def disks() -> list:
    now = time.time()
    if _DISKS_CACHE["data"] is not None and now - _DISKS_CACHE["at"] < _DISKS_TTL:
        return [dict(x) for x in _DISKS_CACHE["data"]]
    out = []
    try:
        parts = psutil.disk_partitions(all=False)
    except Exception:
        return out
    seen = set()
    for p in parts:
        if not p.mountpoint or p.mountpoint in seen:
            continue
        seen.add(p.mountpoint)
        # 跳过光驱 / 空设备
        if "cdrom" in (p.opts or "") or p.fstype == "":
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        if not u.total:
            continue
        label, fs = _volume_info(p.mountpoint)
        letter = p.mountpoint[:2].rstrip("\\") or p.mountpoint
        out.append({
            "device": letter,
            "mount": p.mountpoint,
            "label": label,
            "fstype": fs or p.fstype,
            "total_gb": _fmt_gb(u.total),
            "used_gb": _fmt_gb(u.used),
            "free_gb": _fmt_gb(u.free),
            "percent": round(float(u.percent), 1),
        })
    out.sort(key=lambda d: d["device"])
    _DISKS_CACHE.update({"at": now, "data": [dict(x) for x in out]})
    return out


# --------------------------------------------------------------------------- #
# 后台穿透 / VPN 状态
# --------------------------------------------------------------------------- #
def _proc_snapshot() -> list:
    rows = []
    for pr in psutil.process_iter(["pid", "name", "exe", "create_time"]):
        try:
            rows.append({
                "pid": pr.info["pid"],
                "name": pr.info.get("name") or "",
                "exe": pr.info.get("exe") or "",
                "started": pr.info.get("create_time") or 0,
            })
        except Exception:
            continue
    return rows


_TUNNELS_CACHE = {"at": 0.0, "key": None, "data": None}
_TUNNELS_TTL = 5.0


def tunnels(cfg: dict) -> list:
    spec = ((cfg.get("nav") or {}).get("tunnels")) or []
    # 这条一次要 70+ ms（扫全机进程拿 exe/create_time，再枚举网卡），而穿透/VPN 的
    # 状态是"分钟级"变化的东西。后台快照每 2 s 采一次，白白吃掉三个多点的单核。
    # 缓存 5 s：卡片看到的"运行中/未连接"最多迟 5 秒，完全够用。
    key = json.dumps(spec, sort_keys=True, ensure_ascii=False, default=str)
    now = time.time()
    if _TUNNELS_CACHE["key"] == key and now - _TUNNELS_CACHE["at"] < _TUNNELS_TTL:
        return [dict(x) for x in _TUNNELS_CACHE["data"]]
    procs = _proc_snapshot()
    low = [(p, (p["name"] or "").lower()) for p in procs]

    # 网卡信息（用于判断 Radmin VPN 是否已连线）
    adapters = {}
    try:
        for name, addrs in psutil.net_if_addrs().items():
            ips = [a.address for a in addrs if a.family == 2 and a.address and a.address != "127.0.0.1"]
            stats = psutil.net_if_stats().get(name)
            adapters[name] = {
                "up": bool(stats.isup) if stats else False,
                "ips": ips,
            }
    except Exception:
        pass

    result = []
    for t in spec:
        names = [str(n).lower() for n in (t.get("processes") or [])]
        hits = [p for p, ln in low if ln in names]
        by_name = {}
        for p in hits:
            by_name.setdefault(p["name"], []).append(p)
        # 主进程判定：取声明顺序里第一个有命中的进程名
        primary = ""
        for n in (t.get("processes") or []):
            if n in by_name:
                primary = n
                break
        running = bool(hits)

        items = []
        for n in (t.get("processes") or []):
            got = by_name.get(n) or []
            items.append({
                "label": (t.get("labels") or {}).get(n, n),
                "count": len(got),
                "ok": bool(got),
            })

        adapter = t.get("adapter")
        if adapter:
            info = adapters.get(adapter)
            if info is None:
                # 允许按包含关系匹配网卡名
                for k, v in adapters.items():
                    if adapter.lower() in k.lower():
                        info = v
                        break
            ok = bool(info and info["up"] and info["ips"])
            items.append({
                "label": "虚拟网卡",
                "count": 1 if ok else 0,
                "ok": ok,
                "extra": (info["ips"][0] if ok else "未连接"),
            })
            running = running or ok

        up_ms = 0
        if hits:
            starts = [h["started"] for h in hits if h["started"]]
            if starts:
                up_ms = int((time.time() - min(starts)) * 1000)

        result.append({
            "id": t.get("id") or t.get("name") or "?",
            "name": t.get("name") or "?",
            "kind": t.get("kind") or "tunnel",
            "desc": t.get("desc") or "",
            "running": running,
            "primary": primary,
            "process_count": len(hits),
            "uptime_ms": up_ms,
            "items": items,
            "procs": [{"pid": p["pid"], "name": p["name"]} for p in hits[:12]],
        })
    _TUNNELS_CACHE.update({"at": now, "key": key, "data": [dict(x) for x in result]})
    return result


# --------------------------------------------------------------------------- #
# MCSManager 面板客户端
# --------------------------------------------------------------------------- #
class MCSMClient:
    """极简 MCSM 10.x 面板客户端：登录一次，复用会话 Cookie + token。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._opener = None
        self._token = None
        self._login_at = 0.0
        self._daemon_id = None
        self._daemon_probe_at = 0.0
        self.last_error = ""
        self.version = ""

    # ---- 基础 ----
    def _new_opener(self):
        cj = http.cookiejar.CookieJar()
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    def _call(self, base: str, path: str, body=None, token: str = None, timeout: float = 6.0):
        url = base.rstrip("/") + path
        if token:
            url += ("&" if "?" in url else "?") + "token=" + token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers={
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": "ProcWatch-NavBridge/1.0",
        })
        with self._opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def _login(self, base: str, user: str, pwd: str) -> bool:
        self._opener = self._new_opener()
        resp = self._call(base, "/api/auth/login", {"username": user, "password": pwd})
        if resp.get("status") != 200:
            self.last_error = str(resp.get("data") or "登录失败")
            self._token = None
            return False
        self._token = resp.get("data")
        self._login_at = time.time()
        self.last_error = ""
        # 面板版本（顺带探活）
        try:
            ov = self._call(base, "/api/overview", token=self._token)
            self.version = (ov.get("data") or {}).get("version", "")
        except Exception:
            pass
        return True

    def _ensure(self, base: str, user: str, pwd: str) -> bool:
        if self._token and (time.time() - self._login_at) < 1800:
            return True
        try:
            return self._login(base, user, pwd)
        except Exception as e:
            self.last_error = repr(e)
            self._token = None
            return False

    # ---- 守护进程 ID 自动发现 ----
    def daemon_id(self, root: str) -> str:
        now = time.time()
        if self._daemon_id and now - self._daemon_probe_at < 300:
            return self._daemon_id
        self._daemon_probe_at = now
        roots = [root] if root else []
        roots += [r"C:\mcsmanager", r"D:\mcsmanager", r"E:\mcsmanager"]
        for r in roots:
            if not r:
                continue
            pat = os.path.join(r, "web", "data", "RemoteServiceConfig", "*.json")
            for f in sorted(glob.glob(pat)):
                self._daemon_id = os.path.splitext(os.path.basename(f))[0]
                return self._daemon_id
        return ""

    # ---- 对外 ----
    def instances(self, mcfg: dict) -> dict:
        base = (mcfg.get("panel_url") or MCSM_DEFAULT_URL).rstrip("/")
        user = mcfg.get("username") or ""
        pwd = mcfg.get("password") or ""
        out = {"enabled": bool(mcfg.get("enabled", True)), "online": False,
               "error": "", "version": self.version, "instances": []}
        if not out["enabled"]:
            out["error"] = "未启用"
            return out
        with self._lock:
            try:
                if not self._ensure(base, user, pwd):
                    out["error"] = self.last_error or "登录失败"
                    return out
                did = mcfg.get("daemon_id") or self.daemon_id(mcfg.get("root") or "")
                if not did:
                    out["error"] = "未找到守护进程 ID（RemoteServiceConfig）"
                    return out
                resp = self._call(
                    base, "/api/service/remote_service_instances?daemonId=%s&page=1&page_size=50"
                          % urllib.parse.quote(did), token=self._token)
                if resp.get("status") != 200:
                    # token 过期，重登一次
                    self._token = None
                    if not self._login(base, user, pwd):
                        out["error"] = self.last_error or "重新登录失败"
                        return out
                    resp = self._call(
                        base, "/api/service/remote_service_instances?daemonId=%s&page=1&page_size=50"
                              % urllib.parse.quote(did), token=self._token)
                if resp.get("status") != 200:
                    out["error"] = str(resp.get("data"))
                    return out
                data = resp.get("data") or {}
                for it in (data.get("data") or []):
                    cfgp = it.get("config") or {}
                    info = it.get("info") or {}
                    status = it.get("status")
                    out["instances"].append({
                        "uuid": it.get("instanceUuid"),
                        "name": cfgp.get("nickname") or it.get("instanceUuid"),
                        "type": cfgp.get("type") or "",
                        "status": status,
                        "running": status == 3,
                        "players": info.get("currentPlayers"),
                        "max_players": info.get("maxPlayers"),
                        "version": info.get("version") or "",
                        "latency": info.get("latency"),
                        "mc_online": info.get("mcPingOnline"),
                        "cwd": cfgp.get("cwd") or "",
                    })
                out["online"] = True
                out["daemon_id"] = did
            except Exception as e:
                out["error"] = repr(e)
        return out

    def logs(self, mcfg: dict, uuid: str, lines: int = 10, size: str = "6kb") -> list:
        base = (mcfg.get("panel_url") or MCSM_DEFAULT_URL).rstrip("/")
        user = mcfg.get("username") or ""
        pwd = mcfg.get("password") or ""
        with self._lock:
            try:
                if not self._ensure(base, user, pwd):
                    return []
                did = mcfg.get("daemon_id") or self.daemon_id(mcfg.get("root") or "")
                if not did:
                    return []
                resp = self._call(
                    base,
                    "/api/protected_instance/outputlog?daemonId=%s&uuid=%s&size=%s"
                    % (urllib.parse.quote(did), urllib.parse.quote(uuid), urllib.parse.quote(size)),
                    token=self._token, timeout=8.0)
                if resp.get("status") != 200:
                    self._token = None
                    return []
                text = strip_ansi(str(resp.get("data") or ""))
                rows = [ln.rstrip() for ln in text.split("\n")]
                rows = [ln for ln in rows if ln.strip()]
                return rows[-int(lines):]
            except Exception:
                return []

    # ---- 在线探测（只判断面板是否活着，不做登录、不拉实例）----
    def online(self, mcfg: dict, ttl: float = 8.0) -> dict:
        """只做 TCP 探活：300 ms 内连不上就判离线。

        面板没启动时旧实现要等 6 s HTTP 超时（Windows 上连接被拒还要多等 2 s
        重试），一次 overview 就被这 4~6 s 吃掉。这里原则是**快速失败 + 结果缓存**，
        并且永不抛异常——上层只把返回值塞进 payload。
        """
        base = (mcfg.get("panel_url") or MCSM_DEFAULT_URL).strip().rstrip("/")
        out = {"enabled": bool(mcfg.get("enabled", True)), "online": False,
               "panel_url": base, "latency_ms": None, "checked_at": time.time(),
               "version": self.version or "", "error": ""}
        if not out["enabled"]:
            out["error"] = "未启用"
            return out
        host, port, scheme = _split_url(base)
        if not host:
            out["error"] = "panel_url 无效"
            return out
        key = (host, port)
        now = time.time()
        cached = _PROBE_CACHE.get(key)
        if cached and now - cached["at"] < ttl:
            out.update(cached["value"])
            out["checked_at"] = cached["at"]
            return out

        ok, ms, err = tcp_probe(host, port, timeout=0.3)
        out["online"] = ok
        out["latency_ms"] = round(ms, 1)
        out["error"] = "" if ok else err
        if ok and mcfg.get("username") and mcfg.get("password"):
            # 面板活着且配了凭据，顺手取一下版本号（1.5 s 上限，失败不影响在线判定）
            try:
                with self._lock:
                    if self._ensure(base, mcfg.get("username") or "", mcfg.get("password") or ""):
                        out["version"] = self.version or ""
            except Exception:
                pass
        with _PROBE_LOCK:
            _PROBE_CACHE[key] = {"at": time.time(), "value": dict(out)}
        return out


MCSM = MCSMClient()


# --------------------------------------------------------------------------- #
# 探活小工具
# --------------------------------------------------------------------------- #
_PROBE_CACHE = {}
_PROBE_LOCK = threading.Lock()


def tcp_probe(host: str, port: int, timeout: float = 0.3):
    """(是否连得上, 耗时 ms, 人话错误)。绝不抛异常。"""
    t0 = time.perf_counter()
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        return True, (time.perf_counter() - t0) * 1000.0, ""
    except Exception as e:
        return False, (time.perf_counter() - t0) * 1000.0, _short_err(e)
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _short_err(e) -> str:
    """把底层异常翻成一句人能看的原因（卡片上显示的就是这句话）。"""
    name = type(e).__name__
    if isinstance(e, ConnectionRefusedError):
        return "拒绝连接（服务没启动）"
    if isinstance(e, socket.timeout) or name == "timeout":
        return "连接超时（%0.1f s 内无响应）" % 0.3
    if isinstance(e, socket.gaierror):
        return "域名解析失败：%s" % (getattr(e, "strerror", "") or name)
    if isinstance(e, OSError):
        win = getattr(e, "winerror", None)
        return "网络错误 %s%s" % (name, ("(WinError %s)" % win) if win else "")
    return name


def _split_url(url: str):
    """'http://127.0.0.1:23333' -> ('127.0.0.1', 23333, 'http')。"""
    try:
        u = urllib.parse.urlsplit(url if "//" in url else "//" + url)
        host = u.hostname or ""
        scheme = u.scheme or "http"
        port = u.port or (443 if scheme == "https" else 80)
        return host, int(port), scheme
    except Exception:
        return "", 0, "http"


# --------------------------------------------------------------------------- #
# 对外可访问地址（内网 IPv4 优先，IPv6 兜底）
# --------------------------------------------------------------------------- #
_VIRTUAL_HINTS = ("wsl", "vethernet", "radmin", "bluetooth", "vpn", "docker", "loopback", "teredo", "pseudo")


def _is_private_v4(ip: str) -> bool:
    if ip.startswith("10.") or ip.startswith("192.168."):
        return True
    if ip.startswith("172."):
        try:
            return 16 <= int(ip.split(".")[1]) <= 31
        except Exception:
            return False
    return False


def _iface_score(iface: str) -> int:
    low = (iface or "").lower()
    return 60 if any(h in low for h in _VIRTUAL_HINTS) else 0


_EP_CACHE = {"at": 0.0, "key": None, "data": None}
_EP_TTL = 5.0


def endpoints(port: int = None, scheme: str = "http") -> list:
    """枚举本机可供其他设备访问的数据桥地址。

    排序策略：内网 IPv4（192.168/10/172.16-31，物理网卡）→ 其他 IPv4 →
    全局 IPv6（/64 优先）→ ULA IPv6。链路本地（fe80::）与回环一律排除。

    结果按 (port, scheme) 缓存 5 秒：`psutil.net_if_addrs()` 单次要 3~4 ms，
    而网卡地址几乎不会秒级变化——overview 每 1~3 秒被轮询一次，没必要每次重算。
    """
    if _EP_CACHE["key"] == (port, scheme) and time.time() - _EP_CACHE["at"] < _EP_TTL:
        return [dict(x) for x in _EP_CACHE["data"]]
    now = time.time()
    if not port:
        try:
            from . import config as _cfg
            port = int((_cfg.get() or {}).get("port", 8600) or 8600)
        except Exception:
            port = 8600

    rows = []
    # 主机名 / mDNS 别名：服务器 IP 变了也能连上（Windows 局域网用 LLMNR/NetBIOS 解析）
    host = (os.environ.get("COMPUTERNAME") or "").strip()
    if host:
        rows.append((15, 0, {"url": "%s://%s:%d" % (scheme, host, port),
                             "host": host, "kind": "hostname", "iface": "hostname", "prefix": None}))
        rows.append((16, 0, {"url": "%s://%s.local:%d" % (scheme, host, port),
                             "host": host + ".local", "kind": "mdns", "iface": "hostname", "prefix": None}))

    try:
        snics = psutil.net_if_addrs()
    except Exception:
        snics = {}

    for name, addrs in snics.items():
        base = _iface_score(name)
        for a in addrs:
            fam = getattr(a, "family", None)
            raw = (a.address or "").split("%")[0]
            if not raw:
                continue
            if fam == socket.AF_INET:
                if raw.startswith("127.") or raw.startswith("169.254."):
                    continue
                score = base + (10 if _is_private_v4(raw) else 40)
                rows.append((score, 0, {
                    "url": "%s://%s:%d" % (scheme, raw, port),
                    "host": raw, "kind": "ipv4", "iface": name, "prefix": None,
                }))
            elif fam == socket.AF_INET6:
                low = raw.lower()
                if low in ("::1",) or low.startswith("fe80"):
                    continue
                mask = (getattr(a, "netmask", "") or "").lower()
                wide = 0 if mask.startswith("ffff:ffff:ffff:ffff:") else 1     # /64 优先
                ula = low.startswith("fd") or low.startswith("fc")
                score = base + (200 if not ula else 260) + wide * 10
                rows.append((score, wide, {
                    "url": "%s://[%s]:%d" % (scheme, raw, port),
                    "host": raw, "kind": "ipv6", "iface": name,
                    "prefix": 64 if wide == 0 else 128,
                }))
    rows.sort(key=lambda r: (r[0], r[1]))
    out = [r[2] for r in rows]
    _EP_CACHE.update({"at": now, "key": (port, scheme), "data": [dict(x) for x in out]})
    return out


# --------------------------------------------------------------------------- #
# 聚合
# --------------------------------------------------------------------------- #
# system_info 原本每调一次就做 4 次系统查询：virtual_memory(3.4 ms) +
# swap_memory(3.6 ms) + boot_time + pids(3.3 ms)，合计约 11 ms。卡片每 1~3 秒
# 轮询一次 overview，就成了整机 CPU 的第一大开销（实测 overview 26.6 ms/次，
# 其中一半是这里）。而这些数字要么根本不变（hostname/核数/os/boot_time），
# 要么由采样线程每拍已经在算（cpu_pct/mem_pct/进程数）。所以：
#   * 静态部分只算一次；
#   * 内存/交换区按 TTL 缓存（1 s / 5 s），请求只读缓存；
#   * 采样线程给了 live 值时，连 pids() 都不调。
_SYS_STATIC = {}
_SYS_MEM_CACHE = {"at": 0.0, "mem_total_mb": 0, "mem_used_mb": 0, "mem_free_mb": 0, "mem_pct": 0.0}
_SYS_SWAP_CACHE = {"at": 0.0, "pct": 0.0}
_SYS_MEM_TTL = 1.0
_SYS_SWAP_TTL = 5.0


def _sys_static() -> dict:
    if _SYS_STATIC:
        return _SYS_STATIC
    import platform
    st = {
        "hostname": os.environ.get("COMPUTERNAME", ""),
        "user": os.environ.get("USERNAME", ""),
        "cpu_cores": 0, "cpu_cores_physical": 0,
        "boot_time": 0, "os": "",
    }
    try:
        st["cpu_cores"] = psutil.cpu_count() or 0
        st["cpu_cores_physical"] = psutil.cpu_count(logical=False) or 0
    except Exception:
        pass
    try:
        st["boot_time"] = int(psutil.boot_time())
    except Exception:
        pass
    try:
        st["os"] = "%s %s" % (platform.system(), platform.release())
    except Exception:
        pass
    _SYS_STATIC.update(st)
    return _SYS_STATIC


def system_info(live: dict = None) -> dict:
    """系统快照。live 是采样线程的标量（cpu_pct/mem_pct/proc_count），给了就不再查。"""
    st = _sys_static()
    now = time.time()
    info = {
        "hostname": st["hostname"],
        "user": st["user"],
        "cpu_cores": st["cpu_cores"],
        "cpu_cores_physical": st["cpu_cores_physical"],
        "cpu_pct": 0.0, "mem_pct": 0.0,
        "mem_total_mb": 0, "mem_used_mb": 0, "mem_free_mb": 0,
        "swap_pct": 0.0,
        "boot_time": st["boot_time"],
        "uptime_s": int(now - st["boot_time"]) if st["boot_time"] else 0,
        "proc_count": 0,
        "os": st["os"],
    }
    if now - _SYS_MEM_CACHE["at"] >= _SYS_MEM_TTL:
        try:
            vm = psutil.virtual_memory()
            _SYS_MEM_CACHE.update({
                "at": now,
                "mem_total_mb": int(vm.total / 1048576),
                "mem_used_mb": int((vm.total - vm.available) / 1048576),
                "mem_free_mb": int(vm.available / 1048576),
                "mem_pct": round(float(vm.percent), 1),
            })
        except Exception:
            _SYS_MEM_CACHE["at"] = now
    for k in ("mem_total_mb", "mem_used_mb", "mem_free_mb", "mem_pct"):
        info[k] = _SYS_MEM_CACHE[k]
    if now - _SYS_SWAP_CACHE["at"] >= _SYS_SWAP_TTL:
        try:
            _SYS_SWAP_CACHE.update({"at": now, "pct": round(float(psutil.swap_memory().percent), 1)})
        except Exception:
            _SYS_SWAP_CACHE["at"] = now
    info["swap_pct"] = _SYS_SWAP_CACHE["pct"]
    if live:
        info["cpu_pct"] = live.get("cpu_pct", 0.0)
        info["mem_pct"] = live.get("mem_pct", info["mem_pct"])
        info["proc_count"] = int(live.get("proc_count") or 0)
        if live.get("interval_s") is not None:
            info["sample_interval_s"] = live.get("interval_s")
        if live.get("ticks") is not None:
            info["ticks"] = live.get("ticks")
        if not info["proc_count"]:
            try:
                info["proc_count"] = len(psutil.pids())
            except Exception:
                pass
    else:
        try:
            info["proc_count"] = len(psutil.pids())
        except Exception:
            pass
    return info


class _HeavySnapshot:
    """重数据（disks / tunnels / mcsm 在线）的后台快照。

    为什么要有它：这三个源里 MCSM 会等 HTTP 超时（面板没起时 4~6 s），把整份
    overview 拖成 6.4 s。改法不是"少查"，而是"查的人不要挡请求的人"：

    * 调用方（HTTP 线程）只读快照，**永不阻塞**；
    * 后台线程按 ttl 轮询，每个源单独线程跑 + 单项超时，超时/异常就保留上一轮的值
      并打上 stale（带 age 与错误原因），绝不让一个慢源拖垮其它源；
    * 快照里带每个源的采集时间，overview 的 stale 字段直接来自这里。
    """

    SOURCES = ("disks", "tunnels", "mcsm")
    TIMEOUTS = {"disks": 1.0, "tunnels": 1.2, "mcsm": 1.0}

    def __init__(self, ttl: float = 2.0):
        self._ttl = max(0.5, float(ttl))
        self._lock = threading.Lock()
        # 先放一个"探测中"的占位，保证冷启动第一个请求就有稳定形状（字段不缺失）
        self._data = {"disks": [], "tunnels": [],
                      "mcsm": {"enabled": None, "online": None, "error": "探测中",
                               "instances": [], "latency_ms": None}}
        self._meta = {k: {"at": 0.0, "stale": True, "error": "尚未采集"} for k in self.SOURCES}
        self._thread = None
        self._stop = threading.Event()
        self._cfg = {}

    # ---- 生命周期 ----
    def ensure(self, cfg: dict):
        """记录最新配置并确保后台线程在跑（首次调用时才真正起线程）。"""
        if cfg is not None:
            self._cfg = cfg
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="nav-snapshot", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._refresh()
            except Exception:
                pass
            self._stop.wait(self._ttl)

    # ---- 采集 ----
    def _refresh(self):
        cfg = self._cfg or {}
        mcsm_cfg = ((cfg.get("nav") or {}).get("mcsm") or {})
        jobs = {
            "disks": lambda: disks(),
            "tunnels": lambda: tunnels(cfg),
            "mcsm": lambda: MCSM.online(mcsm_cfg),
        }
        results = {}
        threads = []
        for key, fn in jobs.items():
            def _run(k=key, f=fn):
                try:
                    results[k] = (True, f())
                except Exception as e:
                    results[k] = (False, repr(e))
            t = threading.Thread(target=_run, name="nav-snap-" + key, daemon=True)
            t.start()
            threads.append((key, t))

        now = time.time()
        for key, t in threads:
            t.join(self.TIMEOUTS.get(key, 1.5))
            with self._lock:
                if t.is_alive():
                    # 慢源：保留旧值，标记 stale（不等待、不阻塞下一轮）
                    self._meta[key] = {"at": self._meta[key]["at"],
                                       "stale": True,
                                       "error": "采集超时（>%0.1fs）" % self.TIMEOUTS.get(key, 1.5)}
                    continue
                ok, val = results.get(key, (False, "无结果"))
                if ok:
                    self._data[key] = val
                    self._meta[key] = {"at": now, "stale": False, "error": ""}
                else:
                    self._meta[key] = {"at": self._meta[key]["at"], "stale": True, "error": str(val)}

    # ---- 读取 ----
    def snapshot(self):
        """返回 (data, meta)；data 里的容器别就地改（HTTP 线程直接用）。"""
        with self._lock:
            return dict(self._data), {k: dict(v) for k, v in self._meta.items()}


_HEAVY = None
_HEAVY_LOCK = threading.Lock()


def heavy_snapshot(cfg: dict = None) -> _HeavySnapshot:
    """进程内单例：第一次调用时创建并起后台线程。"""
    global _HEAVY
    if _HEAVY is None:
        with _HEAVY_LOCK:
            if _HEAVY is None:
                ttl = float(((cfg or {}).get("nav") or {}).get("snapshot_ttl_s", 2.0) or 2.0)
                _HEAVY = _HeavySnapshot(ttl=ttl)
    if cfg is not None:
        _HEAVY.ensure(cfg)
    return _HEAVY


def warmup(cfg: dict, port: int = 8600):
    """启动预热：把首次调用的固定开销（psutil 首次枚举、网卡枚举、快照第一轮）
    挪到后台线程。不预热的话重启后第一个 /api/ext/overview 要付 400~700 ms。
    """
    def _run():
        for fn in (lambda: system_info(),
                   lambda: endpoints(port),
                   lambda: heavy_snapshot(cfg)):
            try:
                fn()
            except Exception:
                pass
    threading.Thread(target=_run, name="nav-warmup", daemon=True).start()


def _stale_block(meta: dict) -> dict:
    now = time.time()
    ages, errors, any_stale = {}, {}, False
    for k, m in (meta or {}).items():
        at = m.get("at") or 0.0
        ages[k] = round(now - at, 1) if at else None
        if m.get("error"):
            errors[k] = m["error"]
        if m.get("stale"):
            any_stale = True
    return {"any": any_stale, "age_s": ages, "errors": errors,
            "note": "stale=true 表示该项是上一次成功采集的旧值，原因见 errors"}


def overview(cfg: dict, sampler=None, checker=None, only=None) -> dict:
    """轻量总览：**只读内存/快照，不做任何可能阻塞的 I/O**（目标 <100 ms）。

    重数据（disks/tunnels/mcsm）由后台线程维护，这里直接取快照；要更完整的
    MCSM 实例/日志请走 detail()（GET /api/ext/detail）。
    """
    nav = cfg.get("nav") or {}
    snap = heavy_snapshot(cfg)
    data, meta = snap.snapshot()

    live = None
    if sampler is not None:
        try:
            live = sampler.live_brief()
        except Exception:
            live = None
    sysinfo = system_info(live=live)

    minutes = int(nav.get("history_minutes", 60) or 60)
    hist = {"minutes": minutes, "interval_s": 2, "points": []}
    if sampler is not None:
        try:
            hist = sampler.history(minutes=minutes,
                                   max_points=int(nav.get("history_points", 240) or 240))
        except Exception:
            pass

    mc_ports = []
    if checker is not None:
        try:
            mc_ports = checker.snapshots()
        except Exception:
            pass

    mcsm_light = dict(data.get("mcsm") or {})
    # 在线探测只回答"活着没"，实例/日志属于 detail；这里显式说明，免得卡片瞎猜
    mcsm_light.setdefault("instances", [])
    mcsm_light["detail"] = "/api/ext/detail"

    payload = {
        "now": time.time(),
        "now_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "procwatch-navbridge",
        "schema": 2,
        "system": sysinfo,
        "history": hist,
        "mc_ports": mc_ports,
        "disks": data.get("disks") or [],
        "tunnels": data.get("tunnels") or [],
        "mcsm": mcsm_light,
        "stale": _stale_block(meta),
    }
    if only:
        wanted = [x.strip() for x in str(only).split(",") if x.strip()]
        if wanted:
            keep = {"now", "now_str", "source", "schema", "stale"}
            payload = {k: v for k, v in payload.items() if k in keep or k in wanted}
    return payload


def detail(cfg: dict, sampler=None, checker=None) -> dict:
    """重数据：MCSM 实例与日志 + 磁盘/隧道全量。

    只在真有需要时被调用（卡片侧低频路径）。面板离线时**不做任何登录尝试**，
    直接返回在线探测结果，保证这个接口在面板挂掉时也是毫秒级。
    """
    nav = cfg.get("nav") or {}
    mcfg = nav.get("mcsm") or {}
    snap = heavy_snapshot(cfg)
    data, meta = snap.snapshot()

    mcsm = dict(data.get("mcsm") or {})
    mcsm.setdefault("instances", [])
    mcsm["logs"] = {}
    if mcsm.get("enabled") and mcsm.get("online"):
        try:
            full = MCSM.instances(mcfg)
            # 在线探测的结果更权威（instances() 可能因 token 过期报错）
            mcsm.update({k: v for k, v in full.items() if k != "error" or not mcsm.get("error")})
            n = int(mcfg.get("log_lines", 10) or 10)
            size = str(mcfg.get("log_size", "6kb") or "6kb")
            for it in mcsm.get("instances") or []:
                if it.get("running"):
                    mcsm["logs"][it["uuid"]] = MCSM.logs(mcfg, it["uuid"], lines=n, size=size)
        except Exception as e:
            mcsm["error"] = _short_err(e)

    return {
        "now": time.time(),
        "now_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "procwatch-navbridge",
        "schema": 2,
        "disks": data.get("disks") or [],
        "tunnels": data.get("tunnels") or [],
        "mcsm": mcsm,
        "stale": _stale_block(meta),
    }


def mcsm_logs(cfg: dict, uuid: str, lines: int = 12) -> list:
    nav = cfg.get("nav") or {}
    mcfg = nav.get("mcsm") or {}
    return MCSM.logs(mcfg, uuid, lines=lines, size=str(mcfg.get("log_size", "6kb") or "6kb"))
