# -*- coding: utf-8 -*-
"""系统托盘（可选增强）：pystray 实现。

菜单：
  * 打开配置目录
  * 开放局域网访问（需管理员）—— 用 netsh 添加防火墙入站规则
  * 插件/接口 —— 导入插件包、列出已加载插件、打开插件目录、刷新插件（热重载）
  * 开机自启（仅打包版显示，写 HKCU Run）
  * 重启服务
  * 退出

托盘失败（无桌面、无 pystray）时静默跳过，不影响主程序。
"""
import logging
import os
import subprocess
import threading
import winreg

_port = 8600
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "ProcWatch"


def _autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
        return True
    except OSError:
        return False


def _set_autostart(enable):
    import sys
    exe = os.path.abspath(sys.executable)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if enable:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, '"' + exe + '"')
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except OSError:
                pass


def _make_image():
    from PIL import Image, ImageDraw
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    box = (6, 6, size - 6, size - 6)
    d.ellipse(box, outline=(70, 120, 220, 255), width=6)
    # 两个扇形模拟饼图
    d.pieslice(box, start=-90, end=40, fill=(90, 170, 255, 255))
    d.pieslice(box, start=40, end=170, fill=(255, 160, 80, 255))
    d.pieslice(box, start=170, end=270, fill=(120, 220, 140, 255))
    # 中心留白
    cx = cy = size // 2
    r = 12
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255, 255))
    return img


def _open_firewall(icon=None, item=None):
    """以管理员身份添加防火墙入站规则（重复执行时先删旧规则）。"""
    name = "ProcWatch 数据服务端口"
    cmd = (
        'netsh advfirewall firewall delete rule name="%s" >nul 2>&1 & '
        'netsh advfirewall firewall add rule name="%s" dir=in action=allow '
        'protocol=TCP localport=%d' % (name, name, _port)
    )
    try:
        import ctypes
        ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "cmd.exe", "/c " + cmd, None, 1)
    except Exception:
        pass


def _pick_zip_file():
    """弹系统原生「打开」对话框选一个 .zip；取消返回 None。

    不用 tkinter：打包版 spec 里 excludes 了 tkinter，走 ctypes 调 comdlg32 才在
    onedir/onefile 两种产物里都能用。
    """
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return None

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
        ]

    OFN_FILEMUSTEXIST = 0x00001000
    OFN_PATHMUSTEXIST = 0x00000800
    OFN_EXPLORER = 0x00080000
    OFN_NOCHANGEDIR = 0x00000008

    buf = ctypes.create_unicode_buffer(2048)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = "插件包 (*.zip)\0*.zip\0所有文件 (*.*)\0*.*\0\0"
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = "选择 ProcWatch 插件包（.zip）"
    ofn.lpstrDefExt = "zip"
    ofn.Flags = OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_EXPLORER | OFN_NOCHANGEDIR
    try:
        ok = ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn))
    except Exception:
        logging.getLogger("tray").warning("打开文件对话框失败", exc_info=True)
        return None
    return (buf.value or None) if ok else None


def _msgbox(text, title="ProcWatch", flags=0x40):
    """原生消息框（0x40 信息 / 0x10 错误）。托盘线程里弹，阻塞可接受。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title), int(flags))
    except Exception:
        logging.getLogger("tray").debug("消息框失败", exc_info=True)


def import_pack_via_dialog(on_import_pack, rebuild=None):
    """选 zip → 交给 on_import_pack(path) 导入 → 弹窗反馈。

    返回 install 结果（用户取消或失败返回 None）。对话框与回调分开写，是为了能在
    无桌面环境里替换掉 _pick_zip_file / _msgbox 直接测这条链路。
    """
    log = logging.getLogger("tray")
    path = _pick_zip_file()
    if not path:
        return None
    try:
        res = on_import_pack(path) or {}
    except Exception as e:
        log.warning("导入插件包失败: %r", e)
        _msgbox("导入失败：\n%s" % e, "ProcWatch 插件包", 0x10)
        return None
    title = res.get("title") or res.get("name") or os.path.basename(path)
    extra = "（已覆盖旧版本）" if res.get("replaced") else ""
    _msgbox("已导入插件：%s %s\n文件 %s 个%s\n\n目录：%s"
            % (title, res.get("version") or "", res.get("files"), extra, res.get("dir") or ""),
            "ProcWatch 插件包", 0x40)
    log.info("托盘导入插件包成功: %s", res)
    if rebuild is not None:
        try:
            rebuild()
        except Exception:
            log.debug("导入后刷新菜单失败", exc_info=True)
    return res


def start_tray(on_restart, on_exit, config_dir, port=8600,
               list_plugins=None, on_refresh_plugins=None, on_import_pack=None):
    """启动托盘图标；失败返回 None。

    list_plugins: 可选，返回插件列表（[{title, name, dir, loaded, ...}]），用于菜单展示
    on_refresh_plugins: 可选，点击「刷新插件」时调用（热重载）
    on_import_pack: 可选，接收 zip 路径并完成安装（装完由本模块负责刷新菜单）
    """
    global _port
    _port = int(port or 8600)
    log = logging.getLogger("tray")
    try:
        import pystray
    except Exception:
        log.warning("托盘不可用：导入 pystray 失败", exc_info=True)
        return None

    def _open_path(path):
        try:
            os.startfile(path)
        except Exception:
            pass

    def _plugin_dir():
        return os.path.join(config_dir, "plugins")

    def _open_config(icon=None, item=None):
        _open_path(config_dir)

    def _opener(path):
        """pystray 只接受 0/1/2 个参数的可调用对象；2 参数回调最合适。"""
        def _cb(icon=None, item=None):
            _open_path(path)
        return _cb

    def _toggle_autostart(icon=None, item=None):
        try:
            _set_autostart(not _autostart_enabled())
            if icon is not None:
                icon.update_menu()
        except Exception:
            pass

    icon_holder = {"icon": None}

    def _build_plugin_items():
        items = []
        if on_import_pack is not None:
            items.append(pystray.MenuItem("导入插件包…", _import_pack))
        items.append(pystray.MenuItem("打开插件目录", lambda i=None, it=None: _open_path(_plugin_dir())))
        if on_refresh_plugins is not None:
            items.append(pystray.MenuItem("刷新插件", _refresh_plugins))
        try:
            pl = list_plugins() if list_plugins is not None else []
        except Exception:
            pl = []
        if pl:
            items.append(pystray.Menu.SEPARATOR)
            for p in pl:
                title = str(p.get("title") or p.get("name") or "?")
                if not p.get("loaded"):
                    title += " (未加载)"
                target = p.get("dir") or _plugin_dir()
                items.append(pystray.MenuItem("插件: " + title, _opener(target)))
        return items

    def _build_menu_full(icon=None, item=None):
        items = [
            pystray.MenuItem("打开配置目录", _open_config),
            pystray.MenuItem("开放局域网访问（需管理员）", _open_firewall),
        ]
        if list_plugins is not None or on_refresh_plugins is not None:
            items.append(pystray.MenuItem("插件/接口", pystray.Menu(*_build_plugin_items())))
        import sys as _sys
        if getattr(_sys, "frozen", False):
            items.append(pystray.MenuItem(
                "开机自启", _toggle_autostart,
                checked=lambda i: _autostart_enabled()))
        items.extend([
            pystray.MenuItem("重启服务", lambda i=None, it=None: on_restart()),
            pystray.MenuItem("退出", lambda i=None, it=None: on_exit()),
        ])
        return pystray.Menu(*items)

    def _build_menu(icon=None, item=None):
        """菜单构建失败时退回简版，保证托盘本身能出来。"""
        try:
            return _build_menu_full(icon, item)
        except Exception:
            log.exception("构建托盘菜单失败，退回简版菜单")
            return pystray.Menu(
                pystray.MenuItem("打开配置目录", _open_config),
                pystray.MenuItem("退出", _opener_exit()),
            )

    def _opener_exit():
        def _cb(icon=None, item=None):
            on_exit()
        return _cb

    def _rebuild_menu():
        try:
            ic = icon_holder.get("icon")
            if ic is not None:
                ic.menu = _build_menu()
                ic.update_menu()
        except Exception:
            log.debug("刷新托盘菜单失败", exc_info=True)

    def _import_pack(icon=None, item=None):
        import_pack_via_dialog(on_import_pack, _rebuild_menu)

    def _refresh_plugins(icon=None, item=None):
        try:
            if on_refresh_plugins is not None:
                on_refresh_plugins()
        except Exception:
            pass
        _rebuild_menu()

    def _setup_icon(ic):
        # 自定义 setup：显式设置 visible，并把失败原因记进日志（默认 setup 会吞异常）
        try:
            ic.visible = True
            log.info("托盘 setup 完成: visible=%s icon_data=%s",
                     ic.visible, bool(getattr(ic, "_icon", None)))
        except Exception:
            log.exception("托盘 setup 设置 visible 失败")

    def _run(icon):
        log.info("托盘线程已进入消息循环")
        try:
            icon.run(setup=_setup_icon)
            log.info("托盘消息循环正常结束")
        except Exception:
            log.exception("托盘消息循环异常退出")

    try:
        log.info("创建托盘图标: pystray=%s", getattr(pystray, "__name__", "?") + " " + str(getattr(pystray, "HAS_DEFAULT_ACTION", "")))
        icon = pystray.Icon("procwatch", _make_image(), "ProcWatch 监控", _build_menu())
        icon_holder["icon"] = icon
        t = threading.Thread(target=_run, args=(icon,), name="tray", daemon=True)
        t.start()
        log.info("托盘图标已启动（线程 %s）", t.name)

        def _report():
            try:
                log.info("托盘图标状态: visible=%s", getattr(icon, "visible", "?"))
            except Exception:
                log.exception("读取托盘图标状态失败")

        def _hint():
            # 首次运行给一次气泡提示：Windows 常把新图标收进 ^ 隐藏区
            try:
                flag = os.path.join(config_dir, ".tray_hint_shown")
                if os.path.exists(flag):
                    return
                icon.notify("已在后台运行。若看不到图标，请点任务栏右下角的 ^ 查看。",
                            "ProcWatch 监控")
                with open(flag, "w", encoding="utf-8") as f:
                    f.write("1")
                log.info("已发送首次托盘提示气泡")
            except Exception:
                log.debug("托盘提示气泡发送失败", exc_info=True)

        threading.Timer(2.5, _report).start()
        threading.Timer(3.0, _hint).start()
        return icon
    except Exception:
        log.exception("创建托盘图标失败")
        return None
