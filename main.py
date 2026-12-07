"""CampusGuard entry point: seamless campus auto-login + unattended dorm check-in + desktop speed overlay."""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import shutil
import sys
import time
from pathlib import Path

from campus_guard.campus_net import CARRIER_LABELS, CampusNetworkDaemon
from campus_guard.config import ConfigManager
from campus_guard.dorm_checkin import DormCheckinDaemon
from campus_guard.logger import setup_logger
from campus_guard.net_monitor import NetworkMonitorDaemon
from campus_guard.vault import SecretVault, mask_account


def _install_autostart() -> None:
    system = platform.system()
    project_dir = Path(__file__).resolve().parent
    main_py = project_dir / "main.py"

    if system == "Windows":
        startup_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup_dir.mkdir(parents=True, exist_ok=True)
        vbs = startup_dir / "CampusGuard.vbs"
        pythonw = shutil.which("pythonw") or sys.executable
        vbs_content = (
            'Set WshShell = CreateObject("WScript.Shell")\n'
            f'WshShell.Run """{pythonw}"" ""{main_py}""", 0, False\n'
        )
        vbs.write_text(vbs_content, encoding="utf-8")
        print(f"✅ Windows 开机自启已配置：{vbs}")
    elif system == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist = plist_dir / "com.campusguard.agent.plist"
        plist_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.campusguard.agent</string>
    <key>ProgramArguments</key>
    <array>
        <string>{sys.executable}</string>
        <string>{main_py}</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><false/>
</dict>
</plist>
"""
        plist.write_text(plist_content, encoding="utf-8")
        print(f"✅ macOS 开机自启已配置：{plist}")
    else:
        print("Linux 请使用 systemd user service 或 crontab @reboot 启动 main.py。")


def _uninstall_autostart() -> None:
    system = platform.system()
    if system == "Windows":
        vbs = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "CampusGuard.vbs"
        if vbs.exists():
            vbs.unlink()
            print(f"✅ 已移除开机自启：{vbs}")
        else:
            print("未发现 Windows 开机自启项。")
    elif system == "Darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.campusguard.agent.plist"
        if plist.exists():
            plist.unlink()
            print(f"✅ 已移除开机自启：{plist}")
        else:
            print("未发现 macOS 开机自启项。")


def _interactive_setup(config_mgr: ConfigManager, vault: SecretVault) -> None:
    print(f"\n=== CampusGuard 安全配置向导（加密后端：{vault.backend_name}）===")
    cur_u, _ = vault.get_campus_credentials()
    cfg = config_mgr.get()

    user = input(f"校园网账号 [{mask_account(cur_u)}]: ").strip()
    pwd = getpass.getpass("校园网密码 (输入时不回显，留空保持不变): ")
    if user and pwd:
        vault.set_campus_credentials(user, pwd)
    elif user:
        _, old_pwd = vault.get_campus_credentials()
        vault.set_campus_credentials(user, old_pwd)
    elif pwd:
        vault.set_campus_credentials(cur_u, pwd)

    print("运营商可选：", ", ".join(f"{k}({v})" for k, v in CARRIER_LABELS.items()))
    carrier = input(f"运营商 [{cfg['campus']['carrier']}]: ").strip() or cfg["campus"]["carrier"]
    link = input(f"宿舍打卡链接 [{cfg['checkin']['link']}]: ").strip() or cfg["checkin"]["link"]

    config_mgr.update({"campus": {"carrier": carrier}, "checkin": {"link": link}})
    print("✅ 配置已加密保存！账号密码不会写入任何明文文件。\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="CampusGuard: 校园网无缝重连 + 宿舍全自动打卡 + 桌面网速悬浮窗")
    parser.add_argument("--headless", action="store_true", help="无界面纯后台运行（不显示桌面悬浮窗）")
    parser.add_argument("--setup", action="store_true", help="交互式安全配置账号密码与打卡链接")
    parser.add_argument("--login-now", action="store_true", help="立即执行一次校园网认证测试并退出")
    parser.add_argument("--checkin-now", action="store_true", help="立即执行一次宿舍自动打卡测试并退出")
    parser.add_argument("--install-autostart", action="store_true", help="设置开机静默自启 (Windows / macOS)")
    parser.add_argument("--uninstall-autostart", action="store_true", help="取消开机自启")
    args = parser.parse_args()

    logger = setup_logger()
    config_mgr = ConfigManager()
    vault = SecretVault()

    if args.install_autostart:
        _install_autostart()
        return
    if args.uninstall_autostart:
        _uninstall_autostart()
        return
    if args.setup:
        _interactive_setup(config_mgr, vault)
        return

    campus_daemon = CampusNetworkDaemon(config_mgr, vault)
    checkin_daemon = DormCheckinDaemon(config_mgr, vault)
    net_monitor = NetworkMonitorDaemon(config_mgr)

    if args.login_now:
        ok, msg = campus_daemon.attempt_login()
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        sys.exit(0 if ok else 1)

    if args.checkin_now:
        ok, msg = checkin_daemon.trigger_now(manual=True)
        print(f"[{'OK' if ok else 'FAIL'}] {msg}")
        sys.exit(0 if ok else 1)

    if args.headless:
        logger.info("Starting CampusGuard in headless mode (vault=%s)", vault.backend_name)
        campus_daemon.start()
        checkin_daemon.start()
        net_monitor.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            campus_daemon.stop()
            checkin_daemon.stop()
            net_monitor.stop()
        return

    from campus_guard.overlay_ui import CampusGuardApp

    logger.info("Starting CampusGuard GUI overlay (vault=%s)", vault.backend_name)
    app = CampusGuardApp(config_mgr, vault, campus_daemon, checkin_daemon, net_monitor)
    app.run()


if __name__ == "__main__":
    main()
