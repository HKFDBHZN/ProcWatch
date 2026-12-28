# -*- coding: utf-8 -*-
"""ProcWatch 安装程序（绿色版 zip 已嵌入本 exe）。

安装到 %LOCALAPPDATA%\\ProcWatch：
  * 解压程序本体（保留用户已有数据 data/、logs/、config.json）
  * 创建桌面与开始菜单快捷方式
  * 写入 HKCU 卸载注册表项 + uninstall.ps1（控制面板「应用」可卸载）

无管理员权限要求。
"""
import os
import subprocess
import sys
import zipfile

APP_NAME = "ProcWatch"
VERSION = "1.0.0"
ZIP_NAME = "ProcWatch-%s-portable.zip" % VERSION

INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_NAME)
LINK_NAME = "ProcWatch 监控"


def log(msg=""):
    print(msg, flush=True)


def _payload_zip():
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    cands = [
        os.path.join(base, "payload", ZIP_NAME),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist", ZIP_NAME),
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    raise FileNotFoundError("安装包数据缺失: " + ZIP_NAME)


def _stop_running():
    for name in ("ProcWatch.exe", "ProcWatch-Portable.exe", "ProcWatchDbg.exe"):
        try:
            subprocess.run(["taskkill", "/f", "/im", name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def _shortcut(link_path, target, workdir):
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$s = $ws.CreateShortcut('%s'); "
        "$s.TargetPath = '%s'; $s.WorkingDirectory = '%s'; "
        "$s.Description = 'ProcWatch 进程/服务器监控数据服务'; $s.Save()"
        % (link_path.replace("'", "''"), target.replace("'", "''"),
           workdir.replace("'", "''"))
    )
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", ps], capture_output=True)


def _write_uninstaller():
    path = os.path.join(INSTALL_DIR, "uninstall.ps1")
    lines = [
        '$ErrorActionPreference = "SilentlyContinue"',
        '$dir = "' + INSTALL_DIR + '"',
        'Get-Process ProcWatch,ProcWatch-Portable,ProcWatchDbg | Stop-Process -Force',
        'Remove-Item "$env:USERPROFILE\\Desktop\\' + LINK_NAME + '.lnk" -Force',
        'Remove-Item "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\\' + LINK_NAME + '.lnk" -Force',
        'Remove-Item "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\ProcWatch" -Recurse -Force',
        'Remove-ItemProperty "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" -Name ProcWatch -Force',
        'for ($i = 0; $i -lt 20; $i++) {',
        '    Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue',
        '    if (-not (Test-Path $dir)) { break }',
        '    Start-Sleep -Milliseconds 500',
        '}',
        'Write-Host "ProcWatch 已卸载（程序与数据目录一并删除）。"',
    ]
    script = "\r\n".join(lines) + "\r\n"
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(script)
    return path


def _register_autostart(exe):
    try:
        import winreg
        k = winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                             r"Software\\Microsoft\\Windows\\CurrentVersion\\Run")
        winreg.SetValueEx(k, "ProcWatch", 0, winreg.REG_SZ, '"' + exe + '"')
        winreg.CloseKey(k)
    except Exception:
        pass


def _register_uninstall(uninst_path):
    key = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ProcWatch"
    ps = (
        "$k = '%s'; "
        "New-Item -Path $k -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name DisplayName -Value 'ProcWatch 监控服务' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name DisplayVersion -Value '%s' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name Publisher -Value 'ProcWatch' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name DisplayIcon -Value '%s' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name InstallLocation -Value '%s' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name UninstallString -Value 'powershell -NoProfile -ExecutionPolicy Bypass -File \"%s\"' -PropertyType String -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name NoModify -Value 1 -PropertyType DWord -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name NoRepair -Value 1 -PropertyType DWord -Force | Out-Null; "
        "New-ItemProperty -Path $k -Name EstimatedSize -Value %d -PropertyType DWord -Force | Out-Null"
        % (key, VERSION, os.path.join(INSTALL_DIR, "ProcWatch.exe"),
           INSTALL_DIR, uninst_path, os.path.getsize(os.path.join(INSTALL_DIR, "ProcWatch.exe")) // 1024)
    )
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", ps], capture_output=True)


def main():
    log("=" * 56)
    log("  ProcWatch 监控服务 %s  安装程序" % VERSION)
    log("=" * 56)
    log()
    log("目标目录: " + INSTALL_DIR)
    log()

    try:
        payload = _payload_zip()
    except FileNotFoundError as e:
        log("错误: " + str(e))
        input("按回车退出…")
        return 2

    _stop_running()
    os.makedirs(INSTALL_DIR, exist_ok=True)

    log("正在解压程序文件…")
    with zipfile.ZipFile(payload) as z:
        z.extractall(INSTALL_DIR)

    exe = os.path.join(INSTALL_DIR, "ProcWatch.exe")
    if not os.path.isfile(exe):
        log("错误: 解压后未找到 ProcWatch.exe")
        input("按回车退出…")
        return 3

    log("正在创建快捷方式…")
    desk = os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"),
                        "Desktop", LINK_NAME + ".lnk")
    smenu = os.path.join(os.environ.get("APPDATA") or "",
                         "Microsoft\\Windows\\Start Menu\\Programs", LINK_NAME + ".lnk")
    _shortcut(desk, exe, INSTALL_DIR)
    _shortcut(smenu, exe, INSTALL_DIR)

    log("正在注册卸载信息…")
    uninst = _write_uninstaller()
    _register_uninstall(uninst)
    _register_autostart(exe)

    log()
    log("安装完成！")
    log("  程序: " + exe)
    log("  桌面快捷方式: " + desk)
    log("  数据目录: " + INSTALL_DIR + "\\data")
    log()
    try:
        ans = input("按回车立即启动服务（输入 n 跳过）: ").strip().lower()
    except EOFError:
        ans = ""
    if ans != "n":
        try:
            subprocess.Popen([exe], cwd=INSTALL_DIR,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            log("服务已启动，托盘图标出现在任务栏通知区。")
        except Exception as e:
            log("启动失败: %r" % (e,))
    log()
    log("卸载：控制面板 →「程序和功能」→ ProcWatch 监控服务，或运行安装目录下 uninstall.ps1")
    try:
        input("按回车关闭本窗口…")
    except EOFError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
