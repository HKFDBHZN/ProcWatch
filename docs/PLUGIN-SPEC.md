# ProcWatch 扩展插件规范 v1

> 适用版本：ProcWatch 1.0.0+（插件宿主 `app/plugins.py`）
> 目标读者：人类开发者 / AI 编程助手
> 一句话：ProcWatch 是一个**插件宿主**。按本规范写一个 `plugins/<name>/` 目录放进去，
> 重启或热加载后，你就得到一个 HTTP 接口、一个 overview 注入字段、一个托盘菜单项——
> **不需要改动 ProcWatch 主程序的任何一行代码**。
>
> 要发给别人用，就把这个目录打成 **zip 插件包**，用 `POST /api/plugins/import` 导入（见 §14）。
> 宿主本体永远不含业务插件代码：业务能力一律以插件包形式「导入」，不是「集成」。

---

## 1. 快速开始（5 分钟）

安装插件有两种方式，任选其一（效果完全一样，都是落到 `plugins/<name>/`）：

```bash
# A) 直接放目录 —— 开发时最顺手
# 1) 复制模板（不要直接在 _template 里改）
xcopy /E /I plugins\_template plugins\weather

# 2) 改 manifest.json（见 §3）
#    name->weather  title->"天气"  enabled->true
#    overview_key->"weather"  route_prefix->"/api/ext/weather"

# 3) 改 plugin.py（见 §4、§10）

# 4) 重启 ProcWatch，或托盘菜单「插件/接口 → 刷新插件」热加载（POST /api/action reload_plugins）
```

```bash
# B) 打成 zip 插件包导入 —— 分发给别人 / 一台台部署时用（格式见 §14）
#    包内布局：weather/manifest.json + weather/plugin.py [+ 插件自有文件]
curl -X POST -H "Content-Type: application/json" ^
     -d "{\"path\":\"D:\\packs\\weather-1.0.0.zip\"}" ^
     http://127.0.0.1:8600/api/plugins/import
#    装完自动热加载，返回 installed + plugins
#    也可以直接用托盘菜单「插件/接口 → 导入插件包…」选这个 zip（等价 overwrite=true）
```

```bash
# 5) 验证（两种方式都一样）
curl http://127.0.0.1:8600/api/ext/plugins        # 确认 loaded=true
curl http://127.0.0.1:8600/api/ext/weather        # 你的接口
curl http://127.0.0.1:8600/api/ext/overview       # 确认多了 weather 字段
```

---

## 2. 目录结构

```
<APP_DIR>/plugins/
  _template/            # 模板目录（下划线开头 = 宿主跳过，不会加载）
    manifest.json
    plugin.py
  <你的插件名>/          # 以字母开头；建议小写字母+下划线
    manifest.json       # 必须
    <entry>.py          # 入口文件，默认 plugin.py
    ...                 # 插件自有文件（模块、数据文件等，随插件目录一起发布）
```

- 宿主随包自带的 `plugins/` **只有 `_template/` 这一个模板**，不含任何示例业务插件；
  第 12 章的示例插件以「单独插件包」形式分发，需要时自己拷进来。
- 插件目录本身随插件发布：**拷贝一个文件夹即可安装**；也可以把这个目录打成 zip
  插件包，用 `POST /api/plugins/import` 导入（格式见 §14）。删除文件夹 = 卸载，
  但要**重启**才真正生效（§8）。
- 插件目录**不在 `sys.path` 上**：同目录的辅助模块（如 `hwbridge.py`）不能写 `import hwbridge`，
  必须由入口文件按路径加载（`importlib.util.spec_from_file_location` + 自己塞 `sys.modules`），
  否则打包成 exe 后必然 ImportError。
- 宿主按目录名**字母序**加载；`_` 或 `.` 开头的目录不会被加载。
- 插件运行时的**可写数据目录**用 `ctx["data_dir"]`（即 `<APP_DIR>/data`），
  不要往系统目录或宿主代码目录写文件。

---

## 3. manifest.json 字段表

```json
{
  "name": "weather",
  "title": "天气",
  "version": "1.0.0",
  "description": "一句话说明这个插件做什么",
  "entry": "plugin",
  "enabled": true,
  "overview_key": "weather",
  "route_prefix": "/api/ext/weather",
  "config_section": "plugins.weather"
}
```

| 字段 | 必填 | 类型 | 规则 |
|---|---|---|---|
| name | 是 | string | 小写字母/数字/下划线，建议与目录名一致；用于日志和 `/api/ext/plugins` |
| title | 是 | string | 中文显示名，托盘菜单用 |
| version | 否 | string | 插件版本，建议语义化 |
| description | 否 | string | 说明文字 |
| entry | 否 | string | 入口模块文件名（不含 .py），默认 `plugin` |
| enabled | 否 | bool | 默认 true；false 时宿主跳过该目录（不加载、不启动） |
| overview_key | 否 | string | 注入 `/api/ext/overview` 的字段名。**不得与内置字段重名**（见 §6） |
| route_prefix | 否 | string | 该插件处理的路由前缀，如 `/api/ext/weather`；不写则不接路由 |
| config_section | 否 | string | 插件在 config.json 的配置段路径（文档用，宿主不强制） |

> `overview_key`、`route_prefix` 都可以不写（纯后台插件，例如只做定时任务 + 告警）。
> 但至少要为插件保留一个可观测入口：要么有 route_prefix，要么有 overview_key。

---

## 4. plugin.py 接口约定

所有函数都是**可选**的，只实现需要的即可。函数签名必须与下表一致。

| 函数 | 签名 | 何时调用 | 约束 |
|---|---|---|---|
| init | `init(ctx)` | 宿主加载后调用一次 | **同步、必须快**（禁止网络/大文件）；保存 ctx 备用 |
| snapshot | `snapshot(cfg, allow_refresh=False) -> dict` | overview 注入 + 你的 GET 接口 | **永不抛异常**；慢数据返回缓存；必须返回 dict 才有注入价值 |
| handle_route | `handle_route(path, query, cfg) -> (status:int, obj) \| None` | GET /api/ext/* 未被内置路由命中时 | 不处理返回 None；处理返回 (200, dict) |
| start | `start(cfg_provider)` | 服务启动 / 热加载后 | 后台线程在这里启动；cfg_provider() 返回当前配置 dict |
| stop | `stop()` | 服务退出 / 热加载前 | **幂等**（重复调用不报错） |
| status | `status() -> dict` | 可选，供诊断 | 返回 dict |

### ctx 字段（init 收到的字典）

```python
{
  "app_dir":  "<APP_DIR>",        # 程序根目录（config.json 所在处）
  "data_dir": "<APP_DIR>\\data",  # 可写数据目录（你的缓存/状态放这里）
  "log_dir":  "<APP_DIR>\\logs",
  "version":  "1.0.0",
  "config_get":  lambda: dict,         # 读取当前配置
  "save_config": lambda: dict -> None, # 写回配置（谨慎使用，仅用于必要写回）
}
```

### handle_route 的 path 与 query

- `path` 是**完整路径**（query 已被剥离），如 `/api/ext/weather/forecast`。
- `query` 是 `urllib.parse.parse_qs` 的结果，形如 `{"city": ["beijing"]}`。

```python
def handle_route(path, query, cfg):
    if path == "/api/ext/weather":
        city = (query.get("city") or ["beijing"])[0]
        return (200, {"city": city, "temp": 21})
    return None
```

### 返回值与错误

- `None` → 宿主继续找下一个插件，最终 404。
- `(code, obj)` → 宿主以 `http code` + JSON 返回。
- 非 tuple → 宿主按 200 处理。
- 插件内部异常被宿主捕获并降级（日志 + 404/500 兜底），但**不要依赖它**——
  自己处理异常并返回降级数据是硬性要求（§9）。

---

## 5. 路由规则

1. 只处理 **GET**（ProcWatch 的 /api/ext/* 是只读数据接口）。
2. 匹配规则：`path == route_prefix` 或 `path.startswith(route_prefix + "/")`。
3. 内置路由优先：`/api/ext/overview`、`/api/ext/history`、`/api/ext/endpoints`、
   `/api/ext/disks`、`/api/ext/tunnels`、`/api/ext/mcsm`、`/api/ext/env`、
   `/api/ext/plugins`、`/health` 已被占用，插件不得抢占（否则永远轮不到你）。
4. 多个插件前缀冲突时，按插件目录字母序先到先得——取个不会撞的前缀。
5. `/api/ext/*` 的 CORS、`Cache-Control: no-store`、`Content-Type: application/json`
   由宿主自动设置，插件无需处理任何 HTTP 细节。
6. 支持 `OPTIONS` 预检（宿主统一 204）。

---

## 6. overview 注入

`/api/ext/overview` 是 ProcWatch 的**对外契约**（外部仪表盘/扩展依赖它）。
插件的 `snapshot()` 返回值会被写进 `payload[overview_key]`：

```json
{
  "now": ..., "system": {...}, "history": {...}, "disks": [...], "tunnels": [...],
  "mcsm": {...}, "mc_ports": [...], "endpoints": [...], "env": {...},
  "weather": { "...": "你的插件字段" }
}
```

**内置顶层字段（保留名单，不得重名）**：
`now`、`now_str`、`source`、`system`、`history`、`disks`、`tunnels`、
`mcsm`、`mc_ports`、`endpoints`、`env`。

规则：

- `overview_key` 与保留名单冲突时宿主会**跳过并告警**，你的数据不会出现。
- **字段一旦发布就不能改名/删除**（对外契约）；要加字段就加新 key。
- 未启用/未配置/出错时，建议返回降级结构，例如：
  `{"enabled": false, "ok": false, "error": "未配置"}`，
  保证前端拿到字段不崩（参考第 12 章示例插件的 `enabled/configured/ok/error` 约定）。
- 注入发生在每个 overview 请求时（同步调用 snapshot），所以 snapshot **必须是毫秒级**：
  数据在后台线程拉好存内存，snapshot 只读缓存。耗时操作用 `allow_refresh=True` 控制：
  宿主每次注入都以 True 调用，但你的实现里应只在缓存过期时才真正刷新（见第 12 章示例插件）。

---

## 7. 配置文件

- 插件配置放 `config.json`，路径建议与 `manifest.json` 的 `config_section` 一致。
  宿主**不会**自动帮你维护默认值——**插件自带默认值字典**，读取时做合并：

```python
DEFAULT_WEATHER = {"city": "beijing", "refresh_min_s": 10, "enabled": False}

def _cfg(cfg):
    src = (cfg.get("plugins") or {}).get("weather") or {}
    out = dict(DEFAULT_WEATHER)
    out.update({k: v for k, v in src.items() if v is not None})
    return out
```

- 配置修改后用户会调用 `POST /api/action {"action":"reload_config"}`；
  插件不要缓存配置副本太久——每次 snapshot/route/后台循环都从 `cfg` 重新读。
- 需要写回配置（例如刷新 token）时用 `ctx["save_config"]`（会触发宿主保存）。

---

## 8. 生命周期与热加载

```
服务启动
  └─ 扫描 plugins/*/manifest.json（enabled=true 的）
      └─ importlib 加载 <entry>.py
          └─ init(ctx)
              └─ start(cfg_provider)      # 后台线程启动

热加载（托盘「插件/接口 → 刷新插件」或 POST /api/action reload_plugins）
  └─ 所有插件 stop() → 重新扫描 → init → start

退出
  └─ stop()
```

- `start()` 中启动的线程必须 `daemon=True`，名字用插件名，便于排查。
- `stop()` 必须能在 1 秒内返回并让线程退出（用 Event 通知）。
- 热加载会重新执行 `init`，插件要能接受重复初始化（重置状态）。
- **热加载只增不减**：`reload` = `stop_all → discover → start_all`，`enabled=false` 或删掉目录后
  刷新插件，旧实例仍可能留在内存里服务（旧线程、旧路由）。**禁用/卸载必须重启宿主**。
- 卸载插件：删除 `plugins/<name>` 目录 → **重启**（不是热加载）。你的数据文件留在 `data_dir` 里，
  不会被自动清理（这是有意的：重装插件可继续用）。
- 安装插件：放目录 / 导入插件包（§14），导入会**自动热加载**，不需要重启。

---

## 9. 安全与隔离（硬性要求，验收会查）

1. **永不抛异常**：所有对外导出函数内部 try/except，异常时返回降级结果并记日志。
2. **禁止阻塞**：init/start/snapshot/handle_route 中禁止网络 IO（健康插件只在后台线程里联网）；
   HTTP 请求必须设置超时（≤15s）。
3. **失败退避**：后台轮询失败后要退避（示例插件是 120s），不要忙等。
4. **日志**：`logging.getLogger("plugins.<name>")`，不要用 print。
5. **线程**：daemon=True；stop 幂等；不要在模块级开线程。
6. **文件**：只写 `ctx["data_dir"]`；读配置文件用 ctx["config_get"]，不要硬编码路径。
7. **安全**：不执行系统命令、不写系统目录、不做隐蔽外发；需要联网的插件必须在 manifest/文档中写明。
8. **隐私**：不读取与插件功能无关的用户数据；敏感凭据只在 config.json 里配，不写死在代码里。

---

## 10. 最小示例（完整可跑）

manifest.json（见 §3）。plugin.py：

```python
# -*- coding: utf-8 -*-
"""ProcWatch 插件模板（hello world）——复制本目录改造。"""
import logging
import time

log = logging.getLogger("plugins.hello")
_CTX = {}
_STATE = {"started_at": None}


def init(ctx):
    global _CTX
    _CTX = dict(ctx or {})
    log.info("hello 插件初始化 (data_dir=%s)", _CTX.get("data_dir"))


def snapshot(cfg, allow_refresh=False):
    return {
        "ok": True,
        "hello": "world",
        "ts": time.time(),
        "uptime_s": round(time.time() - (_STATE["started_at"] or time.time()), 1),
    }


def handle_route(path, query, cfg):
    if path == "/api/ext/hello":
        params = {k: v[0] if v else "" for k, v in (query or {}).items()}
        return (200, {"ok": True, "msg": "hello from plugin", "params": params})
    return None


def start(cfg_provider):
    _STATE["started_at"] = time.time()
    log.info("hello 插件已启动")


def stop():
    log.info("hello 插件已停止")


def status():
    return {"loaded": True, "started_at": _STATE["started_at"]}
```

---

## 11. 验收自检清单（AI 写完必须逐条跑通）

```bash
# 1. 语法
python -m py_compile plugins\<name>\plugin.py

# 2. 启动 ProcWatch（或热加载）
#    托盘「插件/接口 → 刷新插件」 / POST /api/action {"action":"reload_plugins"}

# 3. 插件被加载
curl http://127.0.0.1:8600/api/ext/plugins
#    期望：plugins 数组里有你的插件，且 loaded=true、error=null

# 4. 路由可用（若声明了 route_prefix）
curl http://127.0.0.1:8600/api/ext/<prefix>
#    期望：200 + JSON

# 5. overview 注入（若声明了 overview_key）
curl http://127.0.0.1:8600/api/ext/overview
#    期望：顶层出现 <overview_key> 字段

# 6. 降级场景：断网 / 清空配置 / 删除数据文件后重启
#    期望：接口仍返回 200，字段里 enabled/ok=false 或带 error，不 500

# 7. 热加载
#    改插件文件 → 刷新插件 → 再查 3/4/5

# 8. 卸载
#    删除 plugins\<name> → 重启 → /api/ext/plugins 中不再有它（或路由 404）
#    注意：只热加载不重启 = 假卸载（§8「热加载只增不减」）

# 9. 插件包导入（若要以 zip 分发）
curl -X POST -H "Content-Type: application/zip" --data-binary "@weather-1.0.0.zip" ^
     http://127.0.0.1:8600/api/plugins/import
#    期望：200 + {"ok":true,"installed":{...},"plugins":[...]}，且 installed.name == manifest.name
```

**通过标准**：以上 9 条全过，且日志里没有 `Traceback` 与 `WARNING 插件.*异常`。

---

## 12. 参考实现

本仓库自带的最小参考实现就是 `plugins/_template/`：它演示了 manifest 字段、`init(ctx)` 里
创建并补齐自有配置段（`ctx.config_section`）、`snapshot()` 注入 overview 字段、`handle_route()`
挂子路由这几件最基本的事。照抄这个骨架，把业务逻辑写进自己的 `plugin.py`（或拆成同目录的
辅助模块，用 `Path(__file__).parent` 加入 `sys.path` 后 import）即可。

对接口径（复制这种写法最稳妥）：

- 配置段：插件自己的配置放在 `config.json` 的 `nav.<你的插件名>` 下——宿主默认配置里**没有**
  这一段，由插件在自己的 `init(ctx)` 里创建并补齐缺失键（详见第 9 章）
- overview：`/api/ext/overview` 里 `manifest.overview_key` 指定的那个顶层字段
- 路由：`manifest.route_prefix` 下的任意子路径，由 `handle_route()` 处理
- 后台线程：在 `start(ctx)` 里起线程、`stop()` 里收尾，失败自行退避

---

## 13. 版本与兼容

- 规范版本 **v1**（ProcWatch 1.0.0+）。
- 宿主保证：`init/snapshot/handle_route/start/stop/status` 的调用约定与 ctx 字段名稳定；
  `/api/ext/plugins` 的返回结构稳定。
- 未来若不兼容变更，会升级规范版本号并在本文档顶部说明迁移方法。
- 插件自身的 manifest 可以不写版本号；但在 `manifest.json` 里写了 `version` 会显示在
  `/api/ext/plugins` 中，建议写上。

---

## 14. 插件包（可导入 zip）

**为什么有这个东西**：本体只做「宿主 + 基础功能」，业务能力（硬件监控、云服务数据、设备控制……）
一律以插件包形式**导入**，而不是编进主程序。升级本体不会踩到业务代码，换机器也只需导入一个文件。

### 14.1 包格式

一个普通 zip，**只装一个插件**：

```
weather-1.0.0.zip
└─ weather/                  ← 目录名 = 插件名（manifest.name 优先）
   ├─ manifest.json          ← 必须，字段同 §3
   ├─ plugin.py              ← 必须，manifest.entry 指向的文件
   └─ <插件自有文件>          ← 可选，任意层级（辅助模块、数据、图标…）
```

也支持把 `manifest.json` 直接放包根（这时目录名取 zip 文件名），但**推荐带一层目录**，
与 `plugins/` 里的布局一致，便于人工核对。

- 包里**不要**放 `__pycache__/`、`data/`、`logs/`、`config.json`：会原样落盘，纯属垃圾。
- 包内可以有多层子目录，解压后原样落在 `plugins/<name>/` 下。
- 最小示例：把 `plugins/_template/` 整个目录压缩成 zip（顶层目录名即插件名）即可导入。

### 14.2 导入接口

```
POST /api/plugins/import
```

三种投递方式，任选其一：

| 方式 | 请求 | 适用 |
|---|---|---|
| 原始 zip 体 | `Content-Type: application/zip`，body = zip 字节 | 脚本 / 上传 |
| 本机路径 | `{"path": "packs\\weather-1.0.0.zip"}` | 本机命令行最省事（不用 base64） |
| base64 | `{"zip_base64": "UEsDB..."}` | 只给得起 JSON 的通道 |

可选 `"overwrite": true`：目标 `plugins/<name>/` 已存在时**先整目录删除再解压**
（默认 `false`，此时返回 400 并提示带 overwrite）。

**不想敲 HTTP 也行**：托盘「插件/接口 → 导入插件包…」→ 系统文件对话框选 zip → 宿主内部调同一个 `Host.install_pack(path, overwrite=True)`、热加载、刷新菜单、弹窗告知结果。这是给最终用户准备的路径（覆盖安装即升级），不需要开端口、不需要 curl。

**不想敲 HTTP 也行**：托盘「插件/接口 → 导入插件包…」→ 系统文件对话框选 zip → 宿主内部调同一个 `Host.install_pack(path, overwrite=True)`、热加载、刷新菜单、弹窗告知结果。这是给最终用户准备的路径（覆盖安装即升级），不需要开端口、不需要 curl。

成功响应（装完**自动热加载**，不必再调 `reload_plugins`）：

```json
{
  "ok": true,
  "installed": {
    "name": "weather", "title": "天气", "version": "1.0.0",
    "entry": "plugin", "dir": "<APP_DIR>\\plugins\\weather",
    "files": 4, "replaced": false
  },
  "plugins": [ { "name": "weather", "loaded": true, "error": null, "...": "..." } ]
}
```

失败一律 **400 + `{"ok": false, "error": "<人话>"}`**，绝不 500：

| 情况 | 文案 |
|---|---|
| 不是 zip / 空包 | `不是合法的 zip 文件: …` / `插件包是空的` |
| 缺 manifest | `插件包里找不到 manifest.json（应在 <name>/manifest.json 或包根）` |
| 多个 manifest | `插件包里有多个 manifest.json，无法判断装哪个: …` |
| 缺入口文件 | `插件包里缺少入口文件 weather/plugin.py（manifest.entry=plugin）` |
| 插件名非法 | `插件名不合法（字母开头，仅字母数字 _ . -，不能以下划线/点开头）` |
| 已存在未覆盖 | `插件 weather 已存在（要覆盖请带 overwrite=true）` |
| 空请求 | `需要 zip 请求体，或 JSON 里的 path / zip_base64` |
| 宿主未起 | 503 `插件宿主未启动` |

### 14.3 安全边界（宿主强制）

- 拒绝绝对路径条目、`..` 越界条目、符号链接条目（防止解压到插件目录之外）。
- 单包 ≤ 64 MB、≤ 2000 个文件、解压后 ≤ 256 MB（防 zip 炸弹）。
- 导入 = **解压 + 热加载**：不解压到临时目录再执行、不跑包内任何安装脚本。
  插件代码只在 `init/start` 时才被执行，与手工放目录完全等价，导入**不增加**信任面。
- 导入**不做**签名校验：能往 `plugins/` 写文件的人本来就能改宿主，别把导入当沙箱。

### 14.4 卸载

导入接口只负责装。卸载仍是「删 `plugins/<name>` + **重启**」（§8「热加载只增不减」），
数据留在 `data_dir` 里不会跟着删。
