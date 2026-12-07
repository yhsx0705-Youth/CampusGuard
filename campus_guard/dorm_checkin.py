"""Scheduled dormitory check-in daemon (20:00 - 23:30).

Supports three flexible modes (link & mode can be changed anytime):
1. wechat_assist: For `#小程序://...` links — copies link to clipboard, launches PC WeChat,
   pops up an on-top reminder dialog, and repeats every N minutes until marked done.
2. http_api: Full silent auto check-in via HTTP GET/POST with optional encrypted token.
3. browser_open: Automatically opens an HTTPS check-in URL in the default browser.
"""

from __future__ import annotations

import datetime
import logging
import os
import platform
import random
import subprocess
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from .config import ConfigManager
from .vault import SecretVault

logger = logging.getLogger("campus_guard.dorm_checkin")


def copy_to_clipboard(text: str) -> bool:
    """Copy text to system clipboard on Windows, macOS, and Linux."""
    system = platform.system()
    try:
        if system == "Windows":
            proc = subprocess.run(
                ["clip"],
                input=text.encode("utf-16le"),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                timeout=3,
            )
            return proc.returncode == 0
        if system == "Darwin":
            proc = subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=3)
            return proc.returncode == 0
        for cmd in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            try:
                proc = subprocess.run(cmd, input=text.encode("utf-8"), timeout=3)
                if proc.returncode == 0:
                    return True
            except FileNotFoundError:
                continue
    except Exception as exc:
        logger.debug("Clipboard copy failed: %s", exc)
    return False


def launch_wechat() -> Tuple[bool, str]:
    """Attempt to launch or focus PC WeChat on Windows or macOS."""
    system = platform.system()
    try:
        if system == "Windows":
            # 1. Try Windows Registry
            try:
                import winreg

                for hive, subkey in (
                    (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\WeChat"),
                ):
                    try:
                        with winreg.OpenKey(hive, subkey) as k:
                            install_dir, _ = winreg.QueryValueEx(k, "InstallPath")
                            exe = Path(install_dir) / "WeChat.exe"
                            if exe.exists():
                                os.startfile(str(exe))  # type: ignore[attr-defined]
                                return True, f"已唤起微信 ({exe})"
                    except OSError:
                        continue
            except Exception:
                pass

            # 2. Common install paths
            common_paths = [
                Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tencent" / "WeChat" / "WeChat.exe",
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tencent" / "WeChat" / "WeChat.exe",
                Path(r"D:\Program Files\Tencent\WeChat\WeChat.exe"),
                Path(r"D:\Program Files (x86)\Tencent\WeChat\WeChat.exe"),
            ]
            for p in common_paths:
                if p.exists():
                    os.startfile(str(p))  # type: ignore[attr-defined]
                    return True, f"已唤起微信 ({p})"
            return False, "未自动找到微信安装路径，请手动打开微信并粘贴链接"

        if system == "Darwin":
            proc = subprocess.run(["open", "-a", "WeChat"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if proc.returncode == 0:
                return True, "已唤起 macOS 微信"
            return False, "未找到 WeChat.app，请手动打开微信"

        return False, "当前系统不支持自动唤起微信，请手动打开"
    except Exception as exc:
        return False, f"唤起微信失败: {exc}"


def _parse_hhmm(hhmm: str, default: Tuple[int, int]) -> Tuple[int, int]:
    try:
        parts = hhmm.strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return default


def is_in_window(now: datetime.datetime, start_str: str, end_str: str) -> bool:
    sh, sm = _parse_hhmm(start_str, (20, 0))
    eh, em = _parse_hhmm(end_str, (23, 30))
    cur = now.hour * 60 + now.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end


def resolve_checkin_mode(cfg: Dict[str, Any]) -> str:
    mode = cfg.get("mode", "auto")
    if mode != "auto":
        return mode
    http_url = str(cfg.get("http_api", {}).get("url", "")).strip()
    if http_url:
        return "http_api"
    link = str(cfg.get("link", "")).strip()
    if link.startswith(("#小程序://", "weixin://")):
        return "wechat_rpa"
    if link.startswith(("http://", "https://")):
        return "browser_open"
    return "wechat_rpa"


def _send_webhook(webhook_url: str, title: str, content: str) -> None:
    url = webhook_url.strip()
    if not url:
        return
    try:
        requests.post(
            url,
            json={"title": title, "content": content, "msgtype": "text", "text": {"content": f"{title}\n{content}"}},
            timeout=5,
        )
    except Exception as exc:
        logger.debug("Webhook push failed: %s", exc)


@dataclass
class CheckinStatus:
    done_today: bool = False
    in_window: bool = False
    mode: str = "wechat_assist"
    window_text: str = "20:00-23:30"
    message: str = "等待打卡时段 (20:00-23:30)"
    last_done_time: str = ""


class DormCheckinDaemon:
    """Manages nightly dormitory check-in scheduling and execution."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        vault: SecretVault,
        on_status: Optional[Callable[[CheckinStatus], None]] = None,
        on_reminder: Optional[Callable[[str, str, str], None]] = None,
    ) -> None:
        self.config_mgr = config_mgr
        self.vault = vault
        self.on_status = on_status
        self.on_reminder = on_reminder  # (title, link, hint_msg)
        self.status = CheckinStatus()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_trigger_ts: float = 0.0
        self._today_random_offset_min: Optional[int] = None
        self._today_offset_date: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._refresh_status()
        self._thread = threading.Thread(target=self._run_loop, name="DormCheckinDaemon", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _today_str(self) -> str:
        return datetime.date.today().isoformat()

    def is_done_today(self) -> bool:
        st = self.config_mgr.get_state()
        return st.get("last_checkin_date") == self._today_str()

    def mark_done_today(self, mode: str = "manual") -> None:
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        self.config_mgr.update_state(
            {
                "last_checkin_date": self._today_str(),
                "last_checkin_time": now_str,
                "last_checkin_mode": mode,
            }
        )
        logger.info("Dorm check-in marked done today (%s) via %s", now_str, mode)
        self._refresh_status()

    def reset_today(self) -> None:
        self.config_mgr.update_state({"last_checkin_date": "", "last_checkin_time": ""})
        self._last_trigger_ts = 0.0
        self._refresh_status()

    def _emit(self) -> None:
        if self.on_status:
            try:
                self.on_status(self.status)
            except Exception:
                pass

    def _refresh_status(self) -> None:
        cfg = self.config_mgr.get()["checkin"]
        st = self.config_mgr.get_state()
        now = datetime.datetime.now()
        done = st.get("last_checkin_date") == self._today_str()
        in_win = is_in_window(now, cfg.get("window_start", "20:00"), cfg.get("window_end", "23:30"))
        mode = resolve_checkin_mode(cfg)
        win_txt = f"{cfg.get('window_start', '20:00')}-{cfg.get('window_end', '23:30')}"

        self.status.done_today = done
        self.status.in_window = in_win
        self.status.mode = mode
        self.status.window_text = win_txt
        self.status.last_done_time = st.get("last_checkin_time", "") if done else ""

        if not cfg.get("enabled", True):
            self.status.message = "打卡已关闭"
        elif done:
            self.status.message = f"今日已打卡 ({self.status.last_done_time})"
        elif in_win:
            self.status.message = f"打卡窗口中 ({win_txt})"
        else:
            self.status.message = f"待打卡 ({win_txt})"
        self._emit()

    def _execute_http_api(self, cfg: Dict[str, Any]) -> Tuple[bool, str]:
        api = cfg.get("http_api", {})
        url = str(api.get("url", "")).strip() or str(cfg.get("link", "")).strip()
        if not url.startswith(("http://", "https://")):
            return False, "HTTP API 模式需要有效的 http/https 链接"

        token = self.vault.get_checkin_token()
        headers = {k: str(v).replace("{token}", token) for k, v in api.get("headers", {}).items()}
        body = api.get("json_body", {})
        method = str(api.get("method", "POST")).upper()
        keywords = api.get("success_keywords", ["success", "成功", "已打卡"])

        try:
            resp = requests.request(method, url, headers=headers, json=body if method != "GET" else None, timeout=10)
            text_lower = resp.text.lower()
            if resp.status_code < 400 and any(str(kw).lower() in text_lower for kw in keywords):
                return True, f"自动接口打卡成功 (HTTP {resp.status_code})"
            return False, f"接口返回异常 (HTTP {resp.status_code}): {resp.text[:120]}"
        except Exception as exc:
            return False, f"请求失败: {exc}"

    def trigger_now(self, manual: bool = False) -> Tuple[bool, str]:
        """Run the configured check-in action immediately."""
        cfg = self.config_mgr.get()["checkin"]
        title = cfg.get("title", "智慧学工平安打卡")
        link = str(cfg.get("link", "")).strip()
        mode = resolve_checkin_mode(cfg)
        webhook = str(cfg.get("webhook_url", "")).strip()
        self._last_trigger_ts = time.time()

        if mode == "wechat_rpa":
            from .wechat_rpa import run_wechat_rpa_checkin

            ok, msg = run_wechat_rpa_checkin(link, cfg.get("wechat_rpa", {}))
            if ok:
                self.mark_done_today(mode="wechat_rpa")
                _send_webhook(webhook, f"✅ {title}全自动完成", msg)
            else:
                logger.warning("WeChat RPA check-in failed: %s", msg)
                _send_webhook(webhook, f"⚠️ {title}自动打卡未完成", msg)
                if manual and self.on_reminder:
                    self.on_reminder(title, link, f"全自动 RPA 执行未完成：{msg}")
            return ok, msg

        if mode == "http_api":
            ok, msg = self._execute_http_api(cfg)
            if ok:
                self.mark_done_today(mode="http_api")
                _send_webhook(webhook, f"✅ {title}成功", msg)
            else:
                logger.warning("HTTP API check-in failed: %s", msg)
                _send_webhook(webhook, f"⚠️ {title}失败", msg)
                if manual and self.on_reminder:
                    self.on_reminder(title, link, f"自动接口打卡失败：{msg}\n请检查接口配置。")
            return ok, msg

        if mode == "browser_open" and link.startswith(("http://", "https://")):
            copy_to_clipboard(link)
            webbrowser.open(link)
            hint = "已在默认浏览器打开打卡页面，完成后请点击「标记今日已打卡」。"
            if self.on_reminder:
                self.on_reminder(title, link, hint)
            _send_webhook(webhook, f"⏰ {title}提醒", f"已自动打开网页：{link}")
            return True, hint

        # Default: wechat_assist (for `#小程序://...` links)
        copied = copy_to_clipboard(link) if link else False
        wx_ok, wx_msg = launch_wechat()
        hint_lines = []
        if copied:
            hint_lines.append("1. 小程序链接已自动复制到剪贴板。")
        if wx_ok:
            hint_lines.append(f"2. {wx_msg}，请在微信「文件传输助手」或任意聊天框粘贴发送并点击打开。")
        else:
            hint_lines.append(f"2. {wx_msg}")
        hint_lines.append("3. 打卡完成后请点击下方「今日已打卡」，今晚将不再提醒。")
        hint = "\n".join(hint_lines)

        if self.on_reminder:
            self.on_reminder(title, link, hint)
        _send_webhook(webhook, f"⏰ {title}提醒", f"请在 {cfg.get('window_end', '23:30')} 前完成打卡：\n{link}")
        logger.info("Triggered WeChat assist reminder (manual=%s)", manual)
        return True, hint

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cfg = self.config_mgr.get()["checkin"]
                self._refresh_status()

                if cfg.get("enabled", True) and not self.is_done_today():
                    now = datetime.datetime.now()
                    start_str = cfg.get("window_start", "20:00")
                    end_str = cfg.get("window_end", "23:30")

                    if is_in_window(now, start_str, end_str):
                        mode = resolve_checkin_mode(cfg)
                        today = self._today_str()
                        if self._today_offset_date != today:
                            max_delay = max(0, int(cfg.get("auto_random_delay_min", 10)))
                            self._today_random_offset_min = random.randint(0, max_delay) if mode in ("http_api", "wechat_rpa") else 0
                            self._today_offset_date = today

                        sh, sm = _parse_hhmm(start_str, (20, 0))
                        elapsed_min = (now.hour * 60 + now.minute) - (sh * 60 + sm)
                        remind_sec = max(60.0, float(cfg.get("remind_interval_min", 15)) * 60.0)

                        if elapsed_min >= (self._today_random_offset_min or 0):
                            if time.time() - self._last_trigger_ts >= remind_sec:
                                self.trigger_now(manual=False)
            except Exception as exc:
                logger.exception("Dorm check-in loop error: %s", exc)

            self._stop_event.wait(timeout=20.0)
