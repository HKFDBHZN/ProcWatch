# -*- coding: utf-8 -*-
"""ProcWatch 插件模板（最小可运行示例，hello world）。

使用方法
--------
1. 复制本目录（_template）改名为你的插件名，例：plugins/weather
2. 改 manifest.json：name->weather、title->"天气"、enabled->true、
   overview_key->"weather"（要不要注入 overview）、route_prefix->"/api/ext/weather"
3. 改本文件：实现 snapshot() / handle_route() / start() / stop() / status()
4. 重启 ProcWatch 或托盘菜单「插件/接口 → 刷新插件」热加载
5. 用 GET /api/ext/plugins 确认 loaded=true，再用 GET /api/ext/<route_prefix> 验证

完整规范见 docs/PLUGIN-SPEC.md。所有导出函数都可选；只写需要的即可。
"""
import logging
import time

log = logging.getLogger("plugins.hello")

_CTX = {}  # 宿主注入：app_dir / data_dir / log_dir / version / config_get / save_config
_STATE = {"started_at": None}


def init(ctx):
    """宿主加载后调用一次（同步，必须快，禁止阻塞网络请求）。"""
    global _CTX
    _CTX = dict(ctx or {})
    log.info("hello 插件初始化 (data_dir=%s)", _CTX.get("data_dir"))


def snapshot(cfg, allow_refresh=False):
    """返回注入 /api/ext/overview 的字段（字段名 = manifest.overview_key）。

    必须永不抛异常；数据慢就返回缓存值。返回 dict 才会被注入。
    """
    return {
        "ok": True,
        "hello": "world",
        "ts": time.time(),
        "uptime_s": round(time.time() - (_STATE["started_at"] or time.time()), 1),
    }


def handle_route(path, query, cfg):
    """处理 GET /api/ext/hello（path 为完整路径，query 为 parse_qs 结果）。

    返回 (status_code, obj) 或 None（None = 不处理，交还宿主继续匹配/404）。
    """
    if path == "/api/ext/hello":
        params = {k: v[0] if v else "" for k, v in (query or {}).items()}
        return (200, {"ok": True, "msg": "hello from plugin", "params": params})
    return None


def start(cfg_provider):
    """服务启动时调用（后台线程等在这里启动）。cfg_provider: () -> 当前配置 dict"""
    _STATE["started_at"] = time.time()
    log.info("hello 插件已启动")


def stop():
    """服务退出时调用；必须幂等（重复调用不报错）。"""
    log.info("hello 插件已停止")


def status():
    """可选：给 /api/ext/plugins 或自定义接口用的状态。"""
    return {"loaded": True, "started_at": _STATE["started_at"]}
