"""Zero-touch PC WeChat Mini Program RPA engine (Windows Win32 / optional UIAutomation / macOS AppleScript).

Workflow (100% unattended when PC WeChat is logged in):
1. Bring PC WeChat to foreground.
2. Search & open '文件传输助手' (File Transfer Helper).
3. Send the configured `#小程序://...` link.
4. Click the sent Mini Program link in the chat area to open the Mini Program window.
5. Wait for the Mini Program window to appear and load.
6. Click target check-in buttons automatically:
   - Priority A: Windows UIAutomation text match (e.g. 平安打卡 / 立即打卡 / 提交 / 确认)
   - Priority B: Configured relative window coordinates (rx, ry in 0.0~1.0) so ANY Mini Program works!
7. Close the Mini Program window cleanly.
"""

from __future__ import annotations

import ctypes
import logging
import platform
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from .dorm_checkin import copy_to_clipboard, launch_wechat

logger = logging.getLogger("campus_guard.wechat_rpa")

DEFAULT_BUTTON_KEYWORDS = [
    "平安打卡",
    "立即打卡",
    "一键打卡",
    "确认打卡",
    "每日打卡",
    "提交打卡",
    "提交",
    "打卡",
    "签到",
    "确认",
]


# ---------------------------------------------------------------------------
# Windows low-level Win32 input & window helpers (zero external dependencies)
# ---------------------------------------------------------------------------

class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _win_find_window(class_name: Optional[str], title_substr: Optional[str] = None) -> int:
    user32 = ctypes.windll.user32
    if class_name and not title_substr:
        hwnd = user32.FindWindowW(class_name, None)
        if hwnd:
            return int(hwnd)

    found = [0]

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        txt_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, txt_buf, 256)
        cls_val = cls_buf.value
        txt_val = txt_buf.value
        if class_name and class_name != cls_val:
            return True
        if title_substr and title_substr.lower() not in txt_val.lower():
            return True
        found[0] = int(hwnd)
        return False

    user32.EnumWindows(_enum_cb, 0)
    return found[0]


def _win_focus_window(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.35)


def _win_get_rect(hwnd: int) -> Tuple[int, int, int, int]:
    rect = _RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _win_click(x: int, y: int) -> None:
    user32 = ctypes.windll.user32
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.08)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.05)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def _win_key_combo(*vk_codes: int) -> None:
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for vk in vk_codes:
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.03)
    for vk in reversed(vk_codes):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_RETURN = 0x0D
VK_F4 = 0x73
VK_F = 0x46
VK_V = 0x56


def _win_try_uia_click_keywords(window_title_hint: str, keywords: List[str]) -> Tuple[bool, str]:
    """Optional precision click using `uiautomation` package if installed."""
    try:
        import uiautomation as auto  # type: ignore
    except ImportError:
        return False, "uiautomation 未安装，使用坐标自动点击模式"

    try:
        win = auto.WindowControl(searchDepth=1, SubName=window_title_hint)
        if not win.Exists(3, 0.3):
            return False, f"未在 UIA 树中找到窗口: {window_title_hint}"
        win.SetFocus()
        for kw in keywords:
            for ctrl_type in (auto.ButtonControl, auto.TextControl):
                ctrl = ctrl_type(searchFromControl=win, SubName=kw)
                if ctrl.Exists(0.6, 0.2):
                    ctrl.Click()
                    return True, f"UIA 自动点击按钮: {kw}"
        return False, "未在小程序控件树中找到匹配按钮"
    except Exception as exc:
        return False, f"UIA 点击异常: {exc}"


def _run_windows_wechat_rpa(
    link: str,
    rpa_cfg: Dict[str, Any],
) -> Tuple[bool, str]:
    target_chat = str(rpa_cfg.get("chat_target", "文件传输助手")).strip() or "文件传输助手"
    mini_title = str(rpa_cfg.get("miniapp_title", "智慧学工")).strip() or "智慧学工"
    load_wait = max(2.0, float(rpa_cfg.get("miniapp_load_wait_sec", 6.0)))
    keywords = rpa_cfg.get("button_keywords") or DEFAULT_BUTTON_KEYWORDS
    click_steps = rpa_cfg.get("relative_clicks") or [
        {"rx": 0.50, "ry": 0.85, "wait_sec": 2.0, "label": "底部主打卡按钮"},
        {"rx": 0.50, "ry": 0.62, "wait_sec": 1.5, "label": "二次确认按钮"},
    ]

    # Step 1: Ensure PC WeChat window is open & focused
    hwnd = _win_find_window("WeChatMainWndForPC") or _win_find_window("Qt51514QWindowIcon", "微信")
    if not hwnd:
        launch_wechat()
        for _ in range(12):
            time.sleep(0.8)
            hwnd = _win_find_window("WeChatMainWndForPC") or _win_find_window("Qt51514QWindowIcon", "微信")
            if hwnd:
                break
    if not hwnd:
        return False, "未检测到已登录的电脑端微信窗口（请保持微信后台登录）"

    _win_focus_window(hwnd)

    # Step 2: Ctrl+F -> paste 文件传输助手 -> Enter
    copy_to_clipboard(target_chat)
    _win_key_combo(VK_CONTROL, VK_F)
    time.sleep(0.4)
    _win_key_combo(VK_CONTROL, VK_V)
    time.sleep(0.7)
    _win_key_combo(VK_RETURN)
    time.sleep(0.6)

    # Step 3: Paste `#小程序://...` link -> Enter to send
    copy_to_clipboard(link)
    _win_key_combo(VK_CONTROL, VK_V)
    time.sleep(0.35)
    _win_key_combo(VK_RETURN)
    time.sleep(1.0)

    # Step 4: Click the sent link message in the bottom-right of the chat history area
    l, t, r, b = _win_get_rect(hwnd)
    w, h = max(1, r - l), max(1, b - t)
    msg_rx = float(rpa_cfg.get("chat_link_rx", 0.78))
    msg_ry = float(rpa_cfg.get("chat_link_ry", 0.68))
    _win_click(int(l + w * msg_rx), int(t + h * msg_ry))

    # Step 5: Wait for Mini Program window to appear
    mini_hwnd = 0
    for _ in range(15):
        time.sleep(0.6)
        mini_hwnd = _win_find_window(None, mini_title)
        if mini_hwnd and mini_hwnd != hwnd:
            break

    if not mini_hwnd:
        # Retry slightly higher in case chat input height differs
        _win_focus_window(hwnd)
        _win_click(int(l + w * msg_rx), int(t + h * (msg_ry - 0.06)))
        for _ in range(10):
            time.sleep(0.6)
            mini_hwnd = _win_find_window(None, mini_title)
            if mini_hwnd and mini_hwnd != hwnd:
                break

    if not mini_hwnd:
        return False, f"已发送小程序链接，但未检测到「{mini_title}」小程序窗口弹出（可在设置中微调点击位置）"

    _win_focus_window(mini_hwnd)
    time.sleep(load_wait)

    # Step 6: Try UIAutomation semantic button click first, then relative coordinates
    uia_ok, uia_msg = _win_try_uia_click_keywords(mini_title, keywords)
    if uia_ok:
        time.sleep(2.0)
        # Also attempt secondary confirmation if any dialog appeared
        _win_try_uia_click_keywords(mini_title, ["确定", "确认", "提交", "完成"])
    else:
        ml, mt, mr, mb = _win_get_rect(mini_hwnd)
        mw, mh = max(1, mr - ml), max(1, mb - mt)
        for step in click_steps:
            rx = float(step.get("rx", 0.5))
            ry = float(step.get("ry", 0.85))
            wait_sec = float(step.get("wait_sec", 1.5))
            _win_click(int(ml + mw * rx), int(mt + mh * ry))
            time.sleep(wait_sec)

    # Step 7: Close Mini Program window cleanly
    if bool(rpa_cfg.get("close_after_done", True)):
        _win_focus_window(mini_hwnd)
        _win_key_combo(VK_MENU, VK_F4)

    detail = uia_msg if uia_ok else f"已自动打开「{mini_title}」并执行 {len(click_steps)} 步自动点击"
    return True, f"微信 RPA 无人值守打卡完成（{detail}）"


# ---------------------------------------------------------------------------
# macOS AppleScript RPA fallback
# ---------------------------------------------------------------------------

def _run_macos_wechat_rpa(link: str, rpa_cfg: Dict[str, Any]) -> Tuple[bool, str]:
    target_chat = str(rpa_cfg.get("chat_target", "文件传输助手")).strip() or "文件传输助手"
    copy_to_clipboard(target_chat)
    script_open = '''
    tell application "WeChat" to activate
    delay 0.8
    tell application "System Events"
        keystroke "f" using command down
        delay 0.4
        keystroke "v" using command down
        delay 0.7
        key code 36
    end tell
    '''
    try:
        subprocess.run(["osascript", "-e", script_open], check=True, timeout=10)
        time.sleep(0.6)
        copy_to_clipboard(link)
        script_send = '''
        tell application "System Events"
            keystroke "v" using command down
            delay 0.3
            key code 36
        end tell
        '''
        subprocess.run(["osascript", "-e", script_send], check=True, timeout=10)
        return True, "macOS 微信已自动发送小程序链接至文件传输助手（请在辅助功能权限中允许终端控制以启用全自动点击）"
    except Exception as exc:
        return False, f"macOS AppleScript 执行失败（请确认已授予辅助功能权限）: {exc}"


def run_wechat_rpa_checkin(link: str, rpa_cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """Execute zero-touch WeChat Mini Program check-in on Windows or macOS."""
    if not link:
        return False, "打卡链接为空"
    system = platform.system()
    logger.info("Starting zero-touch WeChat RPA check-in on %s", system)
    if system == "Windows":
        return _run_windows_wechat_rpa(link, rpa_cfg)
    if system == "Darwin":
        return _run_macos_wechat_rpa(link, rpa_cfg)
    return False, "当前系统不支持 PC 微信 RPA，请改用 HTTP API 自动打卡模式"
