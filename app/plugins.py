# -*- coding: utf-8 -*-
"""ProcWatch 插件宿主（扩展接口 v1）。

插件目录：<APP_DIR>/plugins/<name>/manifest.json + <entry>.py
完整规范见 docs/PLUGIN-SPEC.md。

宿主职责
--------
1. 扫描 plugins 目录，按 manifest.json 加载插件入口模块（importlib 动态加载）
2. 生命周期：加载时调用 init(ctx)；启动/关闭时调用 start(cfg_provider) / stop()
3. 数据聚合：把插件 snapshot(cfg) 注入 /api/ext/overview 的 <overview_key> 字段
4. 路由分发：/api/ext/* 中未被内置路由处理的路径交给插件 handle_route()
5. 热重载：reload() 重新扫描并重启（托盘「刷新插件」、POST /api/action reload_plugins）

设计约束
--------
* 插件任何异常都不能影响主服务：所有调用 try/except 包裹并记日志，降级返回
* 插件可选用 overview_key / route_prefix；不提供则纯后台插件
* 加载是同步的但必须快（禁止插件在 init/start 里做阻塞网络请求；拉数据放后台线程）
"""
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import sys
import threading
import zipfile

log = logging.getLogger("plugins")

# 内置 overview 顶层字段（插件 overview_key 不得与之重名）
RESERVED_OVERVIEW_KEYS = {
    "now", "now_str", "source", "system", "history", "disks",
    "tunnels", "mcsm", "mc_ports", "endpoints", "env",
}

# ------------------------------------------------------------------ #
# 插件包（可导入 zip）的安全上限
# ------------------------------------------------------------------ #
PACK_MAX_BYTES = 64 * 1024 * 1024        # 单个包文件上限
PACK_MAX_FILES = 2000                    # 包内文件数上限
PACK_MAX_UNPACKED = 256 * 1024 * 1024    # 解压后总大小上限（防 zip 炸弹）
_PACK_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")
_IS_SYMLINK = 0o120000


class _Plugin:
    """单个已发现插件的运行时记录。"""

    def __init__(self, name: str, dir_path: str, manifest: dict):
        self.name = name
        self.dir = dir_path
        self.manifest = manifest
        self.module = None
        self.error = None
        self.loaded = False

    @property
    def title(self) -> str:
        return str(self.manifest.get("title") or self.name)

    def call(self, fn_name: str, *args, **kwargs):
        """安全调用插件导出函数；异常/缺失返回 None。"""
        if not self.loaded or self.module is None:
            return None
        fn = getattr(self.module, fn_name, None)
        if fn is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            log.warning("插件 %s.%s 调用异常: %r", self.name, fn_name, exc)
            return None


class Host:
    """插件宿主：discover() -> start_all() -> inject_overview()/handle_route()。"""

    def __init__(self, plugins_dir: str, ctx: dict | None = None):
        self.plugins_dir = plugins_dir
        self.ctx = dict(ctx or {})
        self._plugins: list[_Plugin] = []
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # 发现与加载
    # ------------------------------------------------------------------ #
    def discover(self) -> "Host":
        with self._lock:
            self._plugins = []
            if not self.plugins_dir or not os.path.isdir(self.plugins_dir):
                log.info("插件目录不存在: %s", self.plugins_dir)
                return self
            for entry in sorted(os.listdir(self.plugins_dir)):
                if entry.startswith("_") or entry.startswith("."):
                    continue  # _template 等模板目录不加载
                d = os.path.join(self.plugins_dir, entry)
                mf = os.path.join(d, "manifest.json")
                if not os.path.isdir(d) or not os.path.isfile(mf):
                    continue
                try:
                    with open(mf, "r", encoding="utf-8-sig") as f:
                        manifest = json.load(f)
                except Exception as exc:  # noqa: BLE001
                    log.warning("插件 %s 的 manifest.json 读取失败: %r", entry, exc)
                    continue
                if not isinstance(manifest, dict):
                    log.warning("插件 %s 的 manifest.json 不是对象，跳过", entry)
                    continue
                if not manifest.get("enabled", True):
                    log.info("插件 %s 已禁用（manifest.enabled=false），跳过", entry)
                    continue
                p = _Plugin(str(manifest.get("name") or entry), d, manifest)
                self._load_plugin(p)
                self._plugins.append(p)
            log.info(
                "插件扫描完成: %s",
                ", ".join("%s%s" % (p.name, "" if p.loaded else "(加载失败)") for p in self._plugins)
                or "(无插件)",
            )
            return self

    def _load_plugin(self, p: _Plugin) -> None:
        entry = str(p.manifest.get("entry") or "plugin")
        py = os.path.join(p.dir, entry + ".py")
        if not os.path.isfile(py):
            p.error = "入口文件缺失: " + py
            log.warning("插件 %s: %s", p.name, p.error)
            return
        modname = "procwatch_plugins." + p.name
        try:
            spec = importlib.util.spec_from_file_location(modname, py)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[modname] = mod
            spec.loader.exec_module(mod)
        except Exception as exc:  # noqa: BLE001
            p.error = "加载失败: %r" % (exc,)
            log.warning("插件 %s 加载失败: %r", p.name, exc)
            return
        p.module = mod
        try:
            if hasattr(mod, "init"):
                mod.init(self.ctx)
            p.loaded = True
        except Exception as exc:  # noqa: BLE001
            p.error = "init 失败: %r" % (exc,)
            log.warning("插件 %s init 失败: %r", p.name, exc)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def start_all(self, cfg_provider) -> None:
        with self._lock:
            for p in self._plugins:
                p.call("start", cfg_provider)

    def stop_all(self) -> None:
        with self._lock:
            for p in self._plugins:
                p.call("stop")

    def reload(self, cfg_provider) -> list:
        """热重载：停掉旧插件 -> 重新扫描 -> 重新启动。返回插件列表。"""
        with self._lock:
            self.stop_all()
            self.discover()
            self.start_all(cfg_provider)
            return self.list_loaded()

    # ------------------------------------------------------------------ #
    # 插件包导入（可导入 zip）
    # ------------------------------------------------------------------ #
    def install_pack(self, src, overwrite: bool = False) -> dict:
        """把插件包（zip）解到 plugins/<name>/。**不自动重载**，由调用方决定何时 reload。

        src：zip 字节（bytes/bytearray）或 zip 文件路径（str）。
        包内布局（二选一）：
            <name>/manifest.json + <name>/<entry>.py + 插件自有文件
            manifest.json + <entry>.py（直接放包根，目录名取 zip 文件名）
        非法包一律抛 ValueError，消息可直接展示给用户。
        """
        if isinstance(src, (bytes, bytearray)):
            data = bytes(src)
            pack_label = "<上传的 zip>"
        else:
            path = str(src or "")
            if not path or not os.path.isfile(path):
                raise ValueError("插件包不存在: %s" % (path or "(空路径)",))
            if os.path.getsize(path) > PACK_MAX_BYTES:
                raise ValueError("插件包过大（上限 %d MB）" % (PACK_MAX_BYTES >> 20))
            with open(path, "rb") as f:
                data = f.read()
            pack_label = os.path.basename(path)
        if not data:
            raise ValueError("插件包是空的")
        if len(data) > PACK_MAX_BYTES:
            raise ValueError("插件包过大（上限 %d MB）" % (PACK_MAX_BYTES >> 20))
        if not self.plugins_dir:
            raise ValueError("宿主没有配置插件目录")

        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ValueError("不是合法的 zip 文件: %s" % pack_label)

        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if not infos:
                raise ValueError("插件包里没有任何文件: %s" % pack_label)
            if len(infos) > PACK_MAX_FILES:
                raise ValueError("插件包文件数过多（%d > %d）" % (len(infos), PACK_MAX_FILES))
            total = sum(i.file_size for i in infos)
            if total > PACK_MAX_UNPACKED:
                raise ValueError("插件包解压后过大（%d MB > %d MB）"
                                 % (total >> 20, PACK_MAX_UNPACKED >> 20))

            rels = {}
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    raise ValueError("插件包里有绝对路径条目，拒绝导入: %s" % name)
                parts = [p for p in name.split("/") if p not in ("", ".")]
                if not parts or ".." in parts:
                    raise ValueError("插件包里有非法路径条目，拒绝导入: %s" % name)
                if (info.external_attr >> 16) & 0o170000 == _IS_SYMLINK:
                    raise ValueError("插件包里有符号链接条目，拒绝导入: %s" % name)
                rels[name] = info

            manifests = [n for n in rels
                         if n.rsplit("/", 1)[-1] == "manifest.json" and n.count("/") <= 1]
            if not manifests:
                raise ValueError("插件包里找不到 manifest.json（应在 <name>/manifest.json 或包根）")
            if len(manifests) > 1:
                raise ValueError("插件包里有多个 manifest.json，无法判断装哪个: %s"
                                 % ", ".join(sorted(manifests)))
            mpath = manifests[0]
            mparts = mpath.split("/")
            prefix = (mparts[0] + "/") if len(mparts) == 2 else ""
            fallback_name = mparts[0] if prefix else os.path.splitext(pack_label)[0]

            try:
                manifest = json.loads(zf.read(rels[mpath]).decode("utf-8-sig"))
            except Exception as exc:  # noqa: BLE001
                raise ValueError("manifest.json 解析失败: %r" % (exc,))
            if not isinstance(manifest, dict):
                raise ValueError("manifest.json 不是 JSON 对象")

            name = str(manifest.get("name") or fallback_name).strip()
            if not _PACK_NAME_RE.match(name) or name.startswith(("_", ".")):
                raise ValueError("插件名不合法（字母开头，仅字母数字 _ . -，不能以下划线/点开头）: %r"
                                 % (name,))
            entry = str(manifest.get("entry") or "plugin")
            entry_rel = prefix + entry + ".py"
            if entry_rel not in rels:
                raise ValueError("插件包里缺少入口文件 %s（manifest.entry=%s）" % (entry_rel, entry))

            target = os.path.join(self.plugins_dir, name)
            target_real = os.path.realpath(target)
            existed = os.path.exists(target)
            if existed and not overwrite:
                raise ValueError("插件 %s 已存在（要覆盖请带 overwrite=true）" % name)

            with self._lock:
                if existed:
                    shutil.rmtree(target, ignore_errors=True)
                os.makedirs(target_real, exist_ok=True)
                n_files = 0
                for rel, info in rels.items():
                    if prefix and not rel.startswith(prefix):
                        continue
                    sub = rel[len(prefix):] if prefix else rel
                    dest = os.path.realpath(os.path.join(target_real, sub))
                    if not (dest == target_real or dest.startswith(target_real + os.sep)):
                        raise ValueError("插件包含越界路径，拒绝导入: %s" % rel)
                    os.makedirs(os.path.dirname(dest) or target_real, exist_ok=True)
                    with zf.open(info) as fsrc, open(dest, "wb") as fdst:
                        shutil.copyfileobj(fsrc, fdst)
                    n_files += 1

        log.info("插件包已导入: %s -> %s（%d 个文件，覆盖=%s）", pack_label, target, n_files, existed)
        return {
            "name": name,
            "title": str(manifest.get("title") or name),
            "version": str(manifest.get("version") or ""),
            "entry": entry,
            "dir": target,
            "files": n_files,
            "replaced": existed,
        }

    # ------------------------------------------------------------------ #
    # 数据注入 / 路由
    # ------------------------------------------------------------------ #
    def inject_overview(self, cfg: dict, payload: dict) -> None:
        """把各插件的 snapshot() 注入 overview payload（overview_key 字段）。"""
        for p in self._plugins:
            key = str(p.manifest.get("overview_key") or "")
            if not key or not p.loaded:
                continue
            if key in RESERVED_OVERVIEW_KEYS:
                log.warning("插件 %s 的 overview_key=%s 与内置字段冲突，已跳过", p.name, key)
                continue
            val = p.call("snapshot", cfg, True)
            if isinstance(val, dict):
                payload[key] = val

    def handle_route(self, path: str, query: dict, cfg: dict):
        """按 route_prefix 分发 GET 请求。返回 (status, obj) 或 None。"""
        for p in self._plugins:
            if not p.loaded or p.module is None:
                continue
            prefix = str(p.manifest.get("route_prefix") or "")
            if prefix:
                prefix = prefix.rstrip("/")
                if not (path == prefix or path.startswith(prefix + "/")):
                    continue
            elif not hasattr(p.module, "handle_route"):
                continue
            res = p.call("handle_route", path, query, cfg)
            if res is None:
                continue
            if isinstance(res, tuple) and len(res) == 2:
                try:
                    return int(res[0]), res[1]
                except Exception:  # noqa: BLE001
                    return 200, res[1]
            return 200, res
        return None

    # ------------------------------------------------------------------ #
    # 状态查询
    # ------------------------------------------------------------------ #
    def list_loaded(self) -> list:
        out = []
        for p in self._plugins:
            out.append({
                "name": p.name,
                "title": p.title,
                "version": str(p.manifest.get("version") or ""),
                "loaded": bool(p.loaded),
                "error": p.error,
                "overview_key": str(p.manifest.get("overview_key") or ""),
                "route_prefix": str(p.manifest.get("route_prefix") or ""),
                "dir": p.dir,
            })
        return out

    def stats(self) -> dict:
        return {
            "count": len(self._plugins),
            "loaded": sum(1 for p in self._plugins if p.loaded),
            "dir": self.plugins_dir,
        }
