# ProcWatch 核心

在 Windows 上后台常驻的进程 / 主机监控程序，**只提供 JSON 数据接口**（不含任何网页界面），
可以作为桌面小组件（如 HitdesKardsFlash）、浏览器扩展或其他本地程序的数据源。
业务能力（硬件监控、云服务数据、设备控制……）通过 **插件包（zip）** 导入，不编进主程序。

## 功能

- **进程采样**：每 `sample_interval_s`（默认 2 s）采样全部进程的 CPU / 内存，按 `bucket_period_s`
  （默认 300 s）聚合成历史时段桶；每桶只保留 CPU 最高的 `bucket_top_procs` 个进程，存 SQLite
- **主机状态**：CPU、内存、交换区、磁盘、开机时长、网卡地址（`endpoints`）
- **MC 服务器探测**：周期 TCP 探测 `mc.servers`，可选邮件告警（通过本机 Mine Mail 的 MCP 服务）
- **MCSM 面板在线探测**：只判断面板是否在线（300 ms TCP 探测），不拉实例列表
- **磁盘 / 隧道 / 环境数据**：磁盘占用、frp/VPN 隧道进程状态、可选的环境数据上报
- **插件宿主**：扫描 `plugins/<name>/manifest.json`，向 overview 注入字段、挂 `/api/ext/<prefix>/...` 路由，
  支持热加载 / 卸载、`POST /api/plugins/import` 导入 zip 插件包
- **托盘图标**（pystray）+ 可选开机自启

## 下载（不用装 Python）

到 **[Releases](https://github.com/HKFDBHZN/ProcWatch/releases/latest)** 下载 Windows x64 版：

| 文件 | 怎么用 |
|---|---|
| `ProcWatch-1.0.0-portable.zip` | **绿色版**：解压到任意目录，双击 `ProcWatch.exe`（推荐） |
| `ProcWatch-Setup-1.0.0.exe` | **安装版**：装到 `%LOCALAPPDATA%\ProcWatch`，自动建快捷方式 |
| `ProcWatch-Portable.exe` | **单文件版**：双击即用（每次解到临时目录，启动稍慢） |

## 环境要求

- Windows 10 / 11 x64
- Python 3.10+（实测 3.14）
- 依赖见 `requirements.txt`：`psutil`、`pystray`、`Pillow`

```powershell
python -m pip install -r requirements.txt
```

## 启动

```powershell
python main.py                         # 后台常驻（带托盘）
python main.py --foreground            # 前台运行，日志同时打到控制台（调试）
python main.py --port=8600             # 本次运行覆盖端口（不写回配置）
python main.py --config=C:\path\to\config.json
python main.py --no-tray               # 不创建托盘图标
```

- 默认监听 **`http://127.0.0.1:8600`**；IPv6 默认 `[::]:8600`（`enable_ipv6` / `bind_host_v6`）
- 首次运行自动生成 `config.json`（结构见 `config.example.json`）；配置也可以用 `POST /api/config` 修改
- 源码运行时配置在项目根目录 `config.json`；打包后为 exe 同目录
- 数据目录 `data/`（SQLite），日志 `logs/procwatch.log`
- 探活：`GET /health` → `{"ok": true, "version": "1.0.0"}`

## 目录结构

```
ProcWatch/
├─ main.py                 主入口（启动 / 托盘 / 配置 / 信号）
├─ installer.py            安装程序（Setup exe 的源码）
├─ app/
│  ├─ config.py            配置默认值、加载、保存
│  ├─ sampler.py           进程 / 主机采样 + 历史桶 + 后台采样线程
│  ├─ store.py             SQLite 存取（WAL、清理、压缩）
│  ├─ navapi.py            overview / detail 数据组装、磁盘 / 隧道 / MCSM
│  ├─ web.py               HTTP 服务与全部路由
│  ├─ plugins.py           插件宿主（扫描、加载、注入、路由、导入、热重载）
│  ├─ envapi.py            环境数据上报缓存
│  ├─ mcchecker.py         MC 服务器 TCP 探测
│  ├─ alerting.py          告警引擎与邮件队列
│  ├─ mailer.py            通过 Mine Mail MCP 发邮件
│  └─ tray.py              托盘图标与菜单
├─ plugins/
│  ├─ README.md            插件目录说明
│  └─ _template/           插件骨架（manifest.json + plugin.py）
├─ docs/PLUGIN-SPEC.md     插件开发规范（接口、钩子、加载、热重载、插件包）
├─ build/                  图标与版本信息（PyInstaller 用）
├─ tools/build_all.ps1     一键构建：onedir → portable.zip → Portable.exe → Setup.exe
├─ ProcWatch*.spec         PyInstaller 配置
├─ requirements.txt
└─ config.example.json     配置模板（占位符）
```

## 配置

完整字段见 `config.example.json`，常用项：

| 键 | 默认 | 说明 |
|---|---|---|
| `bind_host` / `port` | `127.0.0.1` / `8600` | HTTP 监听地址 |
| `enable_ipv6` / `bind_host_v6` | `true` / `::` | IPv6 监听 |
| `sample_interval_s` | 2 | 采样周期 |
| `bucket_period_s` | 300 | 历史桶时长 |
| `retention_buckets` | 2016 | 保留桶数（2016 × 5 min = 7 天） |
| `bucket_top_procs` | 10 | 每桶只存 CPU 前 N 个进程（≤0 不存进程明细） |
| `retention_events_days` / `retention_mails_days` | 14 / 30 | 事件 / 邮件保留天数 |
| `mc.servers[]` | `[]` | MC 服务器列表（`name/host/port/protocol/enabled`） |
| `alerts.*` | — | 邮件告警开关与阈值 |
| `mail.mcp_url` | — | Mine Mail MCP 地址 |
| `nav.enabled` | true | 是否启用 `/api/ext/*` |
| `nav.snapshot_ttl_s` | 2.0 | 磁盘/隧道/MCSM 后台快照刷新周期（请求不阻塞，最多落后这么久） |
| `nav.cors_origin` | `*` | `/api/ext/*` 的 CORS 来源，设为 `""` 关闭 |
| `nav.mcsm.*` | — | MCSM 面板地址、账号、根目录等 |
| `nav.tunnels[]` | `[]` | 要监听的隧道 / VPN 进程组 |

## HTTP 接口

所有接口只读返回 JSON（`/api/config` 的 POST、`/api/plugins/import`、`/api/action` 除外）。

### `GET /api/ext/overview`

轻量快照（默认给 1 s 级轮询用）。顶层字段：

| 字段 | 说明 |
|---|---|
| `now` / `now_str` / `source` / `schema` | 时间戳、来源、接口 schema 版本（2） |
| `system` | `hostname/user/cpu_cores/cpu_cores_physical/cpu_pct/mem_pct/mem_total_mb/mem_used_mb/mem_free_mb/swap_pct/boot_time/uptime_s/proc_count/os` |
| `history` | `{minutes, interval_s, from, to, points: [[ts, cpu, mem, ...]], peak:{cpu,mem}, avg:{cpu,mem}}` |
| `mc_ports[]` | MC 服务器探测状态：`name/host/port/protocol/enabled/state/fails/latency_ms/last_error/last_ok/last_fail/changed_at` |
| `disks[]` | `device/mount/label/fstype/total_gb/used_gb/free_gb/percent` |
| `tunnels[]` | `id/name/kind/desc/running/primary/process_count/uptime_ms/items/procs` |
| `mcsm` | 在线摘要：`enabled/online/panel_url/latency_ms/checked_at/version/error`（不含实例/日志） |
| `stale` | `{any, age_s:{disks,tunnels,mcsm}, errors, note}` —— 后台快照是否过期 |
| `endpoints[]` | 本机可访问地址：`url/host/kind/iface/prefix`（内网 IPv4 优先） |
| `env` | 环境数据：`online/device/temp/hum/ts/age_s/count/devices/points/history_minutes` |
| `<plugin key>` | 各插件注入的字段（`manifest.overview_key`） |

- 可选 `?only=a,b,c`：只保留列出的顶层字段（`now/now_str/source/schema/stale` 始终保留）
- 插件异常不会影响 overview（降级为缺字段）

### `GET /api/ext/detail`

低频的重数据（给 3 s 级轮询用），与 overview 合并后字段名相同，另含：

| 字段 | 说明 |
|---|---|
| `disks[]` / `tunnels[]` / `stale` | 同上 |
| `mcsm` | `enabled/online/panel_url/latency_ms/checked_at/version/error` + `instances[]`（面板在线时才有）+ `logs` |
| `<plugin key>` | 插件全量数据（`snapshot()`） |

### 其他

| 接口 | 说明 |
|---|---|
| `GET /api/ext/history?minutes=60&points=240` | 历史曲线点 |
| `GET /api/ext/endpoints` | 端口 + 所有可访问 URL |
| `GET /api/ext/disks` / `/api/ext/tunnels` | 单独取磁盘 / 隧道 |
| `GET /api/ext/mcsm` | MCSM 在线探测；面板在线时附实例列表 |
| `GET /api/ext/mcsm/logs?uuid=..&lines=12` | MCSM 实例日志 |
| `GET /api/ext/env?minutes=240&points=240` | 环境数据 |
| `GET /api/ext/plugins` | 已加载插件清单与统计 |
| `POST /api/plugins/import` | 导入 zip 插件包（原始 zip 体 / `{"path":...}` / `{"zip_base64":...}`） |
| `POST /api/config` | 保存配置 |
| `GET /api/status` `/api/mc` `/api/events` `/api/mails` `/api/buckets` `/api/bucket/<ts>` | 进程监控 / MC / 事件 / 邮件 / 历史桶 |
| `POST /api/env/report` | 外部上报环境数据 |
| `GET /health` `/api/healthz` | 探活 |

插件子路由：`/api/ext/<plugin prefix>/...` 由插件 `handle_route()` 处理（未匹配则 404）。

## 插件开发

见 [`docs/PLUGIN-SPEC.md`](docs/PLUGIN-SPEC.md)。最小骨架在 `plugins/_template/`：

- `manifest.json`：`name`、`title`、`version`、`entry`、`overview_key`、`route_prefix`
- `plugin.py`：`init(ctx)` / `snapshot(ctx)` / `handle_route(ctx, path, query)` / `start(ctx)` / `stop(ctx)` / `status(ctx)`

把 `plugins/_template/` 改成自己的插件、整个目录压成 zip，用 `POST /api/plugins/import` 或托盘菜单
「导入插件包…」导入即可，无需重启主程序。

## 打包

需要先安装 PyInstaller（`python -m pip install pyinstaller`），然后：

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\build_all.ps1
```

产物在 `dist\`：`ProcWatch\`（onedir 目录）、`ProcWatch-<Version>-portable.zip`、
`ProcWatch-Portable.exe`（单文件）、`ProcWatch-Setup-<Version>.exe`（安装程序）。
`-SkipOnedir` / `-SkipPortable` / `-SkipSetup` 可跳过对应步骤。

## 注意

- 默认只监听 `127.0.0.1`；要让局域网其他设备读取，把 `bind_host` 改为 `0.0.0.0`（接口只读、不含凭据，但仍建议只在可信内网开启）
- `config.json` 里可能有邮箱、MCSM 账号密码等敏感信息，不要提交到版本库（`.gitignore` 已忽略）
- MCSM 账号密码只保存在本机 `config.json`，不会出现在任何 API 返回中
