# -*- coding: utf-8 -*-
"""配置加载/保存。首次运行自动生成 config.json，可用 POST /api/config 修改。"""
import copy, json, os, sys, threading

VERSION = "1.0.0"


def _pick_runtime_dir() -> str:
    """确定可写的持久化运行目录。

    - 打包运行（PyInstaller）：以 exe 所在目录为基准。__file__ 在临时解包
      目录里，不能用来定位数据目录；该目录不可写时回退 %LOCALAPPDATA%\\ProcWatch。
    - 源码运行：以项目根目录为基准。

    配置/日志/数据一律放在这个目录下，保证绿色版"解压即用、互不污染"。
    """
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        os.makedirs(base, exist_ok=True)
        probe = os.path.join(base, ".procwatch_probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return base
    except Exception:
        fallback = os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ProcWatch")
        os.makedirs(fallback, exist_ok=True)
        return fallback


APP_DIR = _pick_runtime_dir()
DATA_DIR = os.path.join(APP_DIR, "data")
LOG_DIR = os.path.join(APP_DIR, "logs")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
# 扩展插件目录：<APP_DIR>/plugins/<name>/manifest.json + entry.py（规范见 docs/PLUGIN-SPEC.md）
PLUGINS_DIR = os.path.join(APP_DIR, "plugins")

DEFAULT_CONFIG = {
    "bind_host": "127.0.0.1",
    "enable_ipv6": True,
    "bind_host_v6": "::",
    "port": 8600,
    "sample_interval_s": 2,
    "bucket_period_s": 300,
    "retention_buckets": 2016,
    # 每个时段桶只存 CPU 最高的前 N 个进程（0/负数 = 不存进程明细）。
    # 旧版本存全部进程（本机约 1000 个，~70 KB/桶），250 MB 的库基本全是它。
    "bucket_top_procs": 10,
    "retention_events_days": 14,
    "retention_mails_days": 30,
    "dashboard_auto_open": False,
    "display_names": {},   # 面板显示名覆盖: {原始进程名: 友好名}(仅影响面板显示)
    "mc": {
        "check_interval_s": 30,
        "connect_timeout_s": 5,
        "fail_threshold": 3,
        "servers": []
    },
    "alerts": {
        "recipient_email": "you@example.com",
        "mc_down": True,
        "mc_recovery": False,
        "high_cpu_alert": False,
        "high_cpu_percent": 80,
        "high_cpu_duration_min": 2,
        "high_mem_alert": False,
        "high_mem_percent": 92,
        "resend_interval_min": 0
    },
    "mail": {
        "mcp_url": "http://127.0.0.1:46321/mcp",
        "retry_interval_s": 60,
        "sender_name": "ProcWatch 监控"
    },
    # ---------------- 新标签页数据桥接（NavBridge） ----------------
    "nav": {
        "enabled": True,
        "history_minutes": 60,
        "history_points": 240,
        # 重数据（disks/tunnels/mcsm 在线）后台快照刷新周期：请求永不阻塞，
        # 代价是数据最多落后这么久。
        "snapshot_ttl_s": 2.0,
        # 允许跨源读取 /api/ext/*（内网其他电脑、普通网页兜底访问时需要）。
        # 设为 "" 可关闭；本接口只读，不含任何凭据。
        "cors_origin": "*",
        "mcsm": {
            "enabled": False,
            "panel_url": "http://<MCSM_HOST>:<MCSM_PORT>",
            "username": "",
            "password": "",
            "daemon_id": "",
            "root": "",
            "log_lines": 10,
            "log_size": "6kb"
        },
        "tunnels": []
    }
}

# 必须是可重入锁：load() 持有该锁时会调用 save()，而 save() 也会 with _lock。
_lock = threading.RLock()
_cfg = None

def _ensure_dirs():
    for d in (DATA_DIR, LOG_DIR, PLUGINS_DIR):
        os.makedirs(d, exist_ok=True)

def load() -> dict:
    global _cfg
    with _lock:
        if _cfg is not None:
            return _cfg
        _ensure_dirs()
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    user = json.load(f)
                merged = _deep_merge(copy.deepcopy(DEFAULT_CONFIG), user)
            except Exception:
                merged = copy.deepcopy(DEFAULT_CONFIG)
                print("config load error, use defaults")
        else:
            merged = copy.deepcopy(DEFAULT_CONFIG)
            merged["mc"]["servers"] = [
                {"name": "示例Java服(请修改)", "host": "127.0.0.1", "port": 25565,
                 "protocol": "tcp", "enabled": False}
            ]
            save(merged)
        _cfg = merged
        return _cfg

def get() -> dict:
    return load()

def save(cfg: dict) -> None:
    global _cfg
    with _lock:
        _ensure_dirs()
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
        _cfg = cfg

def reload() -> dict:
    global _cfg
    with _lock:
        _cfg = None
    return load()

def update(patch: dict) -> dict:
    cur = copy.deepcopy(get())
    _deep_merge(cur, patch)
    save(cur)
    return cur

def _deep_merge(base: dict, patch: dict) -> dict:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base
