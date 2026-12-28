# -*- coding: utf-8 -*-
"""ProcWatch 主入口：进程/服务器监控数据服务。

用法：
  python main.py                     后台常驻（带托盘）
  python main.py --foreground        前台运行，日志同时打到控制台（调试用）
  python main.py --port=8600         本次运行覆盖端口（不写回配置文件）
  python main.py --config=C:/path/to/config.json  指定配置文件路径（首次运行自动生成）
  python main.py --no-tray           不创建托盘图标

打包后等价于直接双击 ProcWatch.exe。
"""
import ctypes
import logging
import logging.handlers
import os
import queue
import signal
import subprocess
import sys
import threading
import time

from app import config, store
from app.sampler import Sampler
from app.mcchecker import MCChecker
from app.alerting import AlertEngine, MailSender
from app.web import Server, APP

LOG_FILE = os.path.join(config.LOG_DIR, "procwatch.log")
_MUTEX_NAME = "Local\\ProcWatch-a83f1d2e-7c4b-4d3a-9b1f-6f2c9d4e5a01"
_mutex_handle = None
_EXIT_EVT = threading.Event()
_RESTART_EVT = threading.Event()


_BOOT_DEBUG = bool(os.environ.get("PROCWATCH_BOOT_DEBUG"))


def _boot(stage):
    """启动阶段标记（仅 PROCWATCH_BOOT_DEBUG=1 时生效，用于排查打包启动问题）。"""
    if not _BOOT_DEBUG:
        return
    try:
        with open(os.path.join(config.LOG_DIR, "_boot_stage.txt"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), stage))
    except Exception:
        pass
    try:
        print("[boot]", stage, flush=True)
    except Exception:
        pass


def _restore_std_streams():
    """--noconsole 打包后 sys.stdout/stderr 为 None，print 会崩；重定向到日志文件。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        os.makedirs(config.LOG_DIR, exist_ok=True)
        f = open(os.path.join(config.LOG_DIR, "stderr.log"), "a", encoding="utf-8",
                 errors="replace", buffering=1)  # 行缓冲，异常及时落盘
    except Exception:
        f = open(os.devnull, "w")
    sys.stdout = sys.stdout or f
    sys.stderr = sys.stderr or f


def _acquire_single_instance() -> bool:
    """命名互斥体实现单实例。返回 False 表示已有实例在跑。"""
    global _mutex_handle
    try:
        k32 = ctypes.windll.kernel32
        _mutex_handle = k32.CreateMutexW(None, False, _MUTEX_NAME)
        return k32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def _release_mutex():
    global _mutex_handle
    if _mutex_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(_mutex_handle)
        except Exception:
            pass
        _mutex_handle = None


def setup_logging(verbose: bool):
    os.makedirs(config.LOG_DIR, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if verbose:
        try:
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(fmt)
            root.addHandler(sh)
        except Exception:
            pass


def parse_args(argv):
    opts = {"port": None, "config": None,
            "foreground": "--foreground" in argv or "-v" in argv,
            "no_tray": "--no-tray" in argv}
    for a in argv:
        if a.startswith("--port="):
            try:
                opts["port"] = int(a.split("=", 1)[1])
            except Exception:
                pass
        elif a.startswith("--config="):
            opts["config"] = a.split("=", 1)[1]
    return opts


def run():
    _restore_std_streams()
    _boot("run entered")
    opts = parse_args(sys.argv[1:])

    if opts["config"]:
        p = os.path.abspath(opts["config"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        config.CONFIG_PATH = p
    _boot("args parsed")

    if not _acquire_single_instance():
        # 已有实例：静默退出（不重复开端口）
        try:
            logging.getLogger("main").info("检测到已有 ProcWatch 实例，退出")
        except Exception:
            pass
        return
    _boot("mutex acquired")

    setup_logging(opts["foreground"])
    _boot("logging ready")
    log = logging.getLogger("main")

    cfg = config.load()
    _boot("config loaded")
    if opts["port"]:
        cfg["port"] = int(opts["port"])
    store.pending_mails()   # 确保 DB/表就绪
    APP.started_at = time.time()

    def cfg_provider():
        try:
            return config.get()
        except Exception:
            return config.DEFAULT_CONFIG

    q = queue.Queue()
    interval = max(float(cfg.get("sample_interval_s", 2) or 2), 0.5)
    sampler = Sampler(q, cfg_provider, interval=interval)
    checker = MCChecker(q, cfg_provider)
    engine = AlertEngine(q, cfg_provider)
    sender = MailSender(cfg_provider)

    APP.sampler = sampler
    APP.checker = checker
    APP.engine = engine
    APP.sender = sender

    sampler.start()
    checker.start()
    engine.start()
    sender.start()
    _boot("threads started")

    # 扩展插件：扫描 <APP_DIR>/plugins 并启动（健康插件等）。
    # 插件加载失败/运行异常只降级，不影响主程序启动。
    try:
        from app import plugins as plugins_host
        APP.plugins = plugins_host.Host(config.PLUGINS_DIR, {
            "app_dir": config.APP_DIR,
            "data_dir": config.DATA_DIR,
            "log_dir": config.LOG_DIR,
            "version": config.VERSION,
            "config_get": config.get,
            "save_config": config.save,
        }).discover()
        APP.plugins.start_all(cfg_provider)
        st = APP.plugins.stats()
        log.info("插件已加载: %s/%s (目录 %s)", st["loaded"], st["count"], st["dir"])
    except Exception as e:
        log.warning("插件宿主初始化失败: %r", e)

    host = cfg.get("bind_host", "127.0.0.1")
    port = int(cfg.get("port", 8600) or 8600)
    host_v6 = cfg.get("bind_host_v6", "::") or "::"
    enable_v6 = bool(cfg.get("enable_ipv6", True))
    _boot("about to bind http %s:%d" % (host, port))
    srv = Server(host, port, host_v6=host_v6, enable_ipv6=enable_v6).start()
    port = srv.actual_port
    APP.port = port
    _boot("http bound")

    log.info("ProcWatch %s 已启动，数据接口: http://%s:%d/health  (日志: %s)",
             config.VERSION, host, port, LOG_FILE)
    log.info("数据目录: %s", config.APP_DIR)
    try:
        from app import navapi
        eps = navapi.endpoints(port)
        log.info("IPv6 监听: %s  |  对外可访问地址: %s",
                 ("%s:%d" % (host_v6, port)) if srv.httpd6 else "未启用",
                 ", ".join(e["url"] for e in eps) or "(无)")
    except Exception as e:
        log.warning("枚举对外地址失败: %r", e)
    store.add_event("info", "ProcWatch 启动", f"数据接口 http://{host}:{port}", "info")

    # 托盘：打开配置目录 / 开放局域网访问 / 插件/接口（含导入插件包） / 开机自启 / 重启服务 / 退出
    if not opts["no_tray"]:
        try:
            from app import tray

            def _import_pack_from_tray(path):
                """托盘选中的 zip → 装进 plugins/<name>/ 并热加载（覆盖旧版本）。"""
                if APP.plugins is None:
                    raise RuntimeError("插件宿主未启动")
                res = APP.plugins.install_pack(path, overwrite=True)
                try:
                    APP.plugins.reload(cfg_provider)
                except Exception:
                    log.warning("插件包已安装，但热加载失败", exc_info=True)
                return res

            tray.start_tray(
                on_restart=lambda: _RESTART_EVT.set(),
                on_exit=lambda: _EXIT_EVT.set(),
                config_dir=config.APP_DIR,
                port=port,
                list_plugins=(lambda: APP.plugins.list_loaded()) if APP.plugins else None,
                on_refresh_plugins=(lambda: APP.plugins.reload(cfg_provider)) if APP.plugins else None,
                on_import_pack=(_import_pack_from_tray if APP.plugins else None),
            )
        except Exception as e:
            log.warning("托盘启动失败: %r", e)

    def _cleanup():
        log.info("正在关闭…")
        try:
            sampler.stop(); checker.stop(); engine.stop(); sender.stop()
        except Exception:
            pass
        try:
            if APP.plugins is not None:
                APP.plugins.stop_all()
        except Exception:
            pass
        try:
            srv.stop()
        except Exception:
            pass
        time.sleep(0.5)
        try:
            with sampler._lock:
                if sampler._cur_ts:
                    sampler._flush(sampler._cur_ts)
        except Exception:
            pass

    def shutdown(signum=None, frame=None):
        _cleanup()
        _release_mutex()
        os._exit(0)

    def restart():
        log.info("正在重启…")
        _cleanup()
        _release_mutex()
        try:
            if getattr(sys, "frozen", False):
                cmd = [sys.executable] + sys.argv[1:]
            else:
                cmd = [sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
            subprocess.Popen(cmd, close_fds=True)
        except Exception:
            log.exception("重启失败")
        os._exit(0)

    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, shutdown)
        except Exception:
            pass

    try:
        while True:
            if _EXIT_EVT.wait(0.5):
                shutdown()
            if _RESTART_EVT.is_set():
                restart()
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        import traceback
        logging.getLogger("main").error("FATAL: %s\n%s", e, traceback.format_exc())
        time.sleep(2)
        raise
