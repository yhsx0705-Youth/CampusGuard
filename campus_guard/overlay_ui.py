"""Lightweight cross-platform desktop floating speed widget & settings center (Tkinter)."""

from __future__ import annotations

import platform
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional

from .campus_net import CARRIER_LABELS, CampusNetworkDaemon, CampusStatus
from .config import ConfigManager
from .dorm_checkin import (
    CheckinStatus,
    DormCheckinDaemon,
    copy_to_clipboard,
    launch_wechat,
)
from .net_monitor import NetworkMetrics, NetworkMonitorDaemon, list_active_nics
from .vault import SecretVault

# Palette: calm dark slate floating pill
BG_CARD = "#141820"
BG_PANEL = "#1B212C"
BORDER_COLOR = "#2B3445"
FG_PRIMARY = "#F1F5F9"
FG_MUTED = "#94A3B8"
ACCENT_GREEN = "#22C55E"
ACCENT_AMBER = "#F59E0B"
ACCENT_RED = "#EF4444"
ACCENT_BLUE = "#38BDF8"


def _mono_font(size: int, bold: bool = False) -> tuple:
    system = platform.system()
    family = "Consolas" if system == "Windows" else ("Menlo" if system == "Darwin" else "DejaVu Sans Mono")
    return (family, size, "bold" if bold else "normal")


def _ui_font(size: int, bold: bool = False) -> tuple:
    system = platform.system()
    family = "Microsoft YaHei UI" if system == "Windows" else ("PingFang SC" if system == "Darwin" else "Sans")
    return (family, size, "bold" if bold else "normal")


class CampusGuardApp:
    """Main Tkinter desktop overlay + settings center + reminder popup."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        vault: SecretVault,
        campus_daemon: CampusNetworkDaemon,
        checkin_daemon: DormCheckinDaemon,
        net_monitor: NetworkMonitorDaemon,
    ) -> None:
        self.config_mgr = config_mgr
        self.vault = vault
        self.campus_daemon = campus_daemon
        self.checkin_daemon = checkin_daemon
        self.net_monitor = net_monitor

        self.root = tk.Tk()
        self.root.title("CampusGuard")
        self.root.overrideredirect(True)
        self.root.configure(bg=BORDER_COLOR)

        cfg_mon = self.config_mgr.get()["monitor"]
        self._apply_window_attrs(
            topmost=bool(cfg_mon.get("topmost", True)),
            alpha=float(cfg_mon.get("overlay_alpha", 0.90)),
        )

        self._drag_x = 0
        self._drag_y = 0
        self._dragging = False
        self._settings_win: Optional[tk.Toplevel] = None
        self._reminder_win: Optional[tk.Toplevel] = None
        self._auto_dock = bool(cfg_mon.get("auto_dock", True))
        self._compact_mode = bool(cfg_mon.get("compact_mode", False))
        self._topmost = bool(cfg_mon.get("topmost", True))
        self._docked_edge: Optional[str] = None  # None | 'top' | 'left' | 'right'
        self._is_hidden_in_edge = False
        self._expanded_pos: tuple[int, int] = (0, 0)
        self._dock_after_id: Optional[str] = None

        self._build_overlay()
        self._position_window(cfg_mon.get("overlay_x"), cfg_mon.get("overlay_y"))
        self._build_context_menu()
        self._apply_compact_mode(self._compact_mode, save=False)
        self.root.after(1800, self._maybe_dock_to_edge)

        # Wire daemon callbacks via root.after for thread-safe UI updates
        self.campus_daemon.on_status = lambda st: self.root.after(0, self._update_campus_ui, st)
        self.checkin_daemon.on_status = lambda st: self.root.after(0, self._update_checkin_ui, st)
        self.checkin_daemon.on_reminder = lambda t, l, h: self.root.after(0, self._show_reminder_popup, t, l, h)
        self.net_monitor.on_metrics = lambda m: self.root.after(0, self._update_speed_ui, m)

    def _apply_window_attrs(self, topmost: bool, alpha: float) -> None:
        try:
            self.root.attributes("-topmost", topmost)
        except Exception:
            pass
        try:
            self.root.attributes("-alpha", max(0.45, min(1.0, alpha)))
        except Exception:
            pass

    def _position_window(self, x: Optional[int], y: Optional[int]) -> None:
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()

        if isinstance(x, int) and isinstance(y, int) and 0 <= x < sw - 40 and 0 <= y < sh - 40:
            pos_x, pos_y = x, y
        else:
            # Default to top-right edge so auto-dock hides cleanly without blocking desktop icons/taskbar
            pos_x = max(20, sw - w - 16)
            pos_y = 0 if self._auto_dock else max(40, sh - h - 72)
        self._expanded_pos = (pos_x, pos_y)
        self.root.geometry(f"+{pos_x}+{pos_y}")

    def _build_overlay(self) -> None:
        card = tk.Frame(self.root, bg=BG_CARD, padx=10, pady=7)
        card.pack(padx=1, pady=1)

        # Row 1: Status dot + Speed + Settings button
        row1 = tk.Frame(card, bg=BG_CARD)
        row1.pack(fill="x")

        self.dot_canvas = tk.Canvas(row1, width=10, height=10, bg=BG_CARD, highlightthickness=0)
        self.dot_id = self.dot_canvas.create_oval(1, 1, 9, 9, fill=ACCENT_AMBER, outline="")
        self.dot_canvas.pack(side="left", padx=(0, 6))

        self.lbl_down = tk.Label(
            row1, text="↓   0.0 KB/s", fg=ACCENT_BLUE, bg=BG_CARD, font=_mono_font(10, bold=True)
        )
        self.lbl_down.pack(side="left")

        self.lbl_up = tk.Label(
            row1, text="  ↑   0.0 KB/s", fg=FG_PRIMARY, bg=BG_CARD, font=_mono_font(10)
        )
        self.lbl_up.pack(side="left")

        btn_cfg = tk.Label(
            row1, text=" ⚙ ", fg=FG_MUTED, bg=BG_CARD, font=_ui_font(10), cursor="hand2"
        )
        btn_cfg.pack(side="right", padx=(8, 0))
        btn_cfg.bind("<Button-1>", lambda _e: self.open_settings())

        # Row 2: Campus status | Proxy latency | Check-in status
        self.row2 = tk.Frame(card, bg=BG_CARD)
        self.row2.pack(fill="x", pady=(4, 0))
        row2 = self.row2

        self.lbl_campus = tk.Label(
            row2, text="校园网检测中", fg=FG_MUTED, bg=BG_CARD, font=_ui_font(8)
        )
        self.lbl_campus.pack(side="left")

        tk.Label(row2, text=" · ", fg=BORDER_COLOR, bg=BG_CARD, font=_ui_font(8)).pack(side="left")

        self.lbl_proxy = tk.Label(
            row2, text="代理 检测中", fg=FG_MUTED, bg=BG_CARD, font=_ui_font(8), cursor="hand2"
        )
        self.lbl_proxy.pack(side="left")
        self.lbl_proxy.bind("<Button-1>", lambda _e: self.net_monitor.trigger_proxy_probe_now())

        tk.Label(row2, text=" · ", fg=BORDER_COLOR, bg=BG_CARD, font=_ui_font(8)).pack(side="left")

        self.lbl_checkin = tk.Label(
            row2, text="打卡 待办", fg=ACCENT_AMBER, bg=BG_CARD, font=_ui_font(8), cursor="hand2"
        )
        self.lbl_checkin.pack(side="left")
        self.lbl_checkin.bind("<Button-1>", lambda _e: self._on_checkin_badge_click())

        # Bind drag, hover peek/dock, double-click compact toggle, & right-click
        self.root.bind("<Enter>", self._on_mouse_enter)
        self.root.bind("<Leave>", self._on_mouse_leave)
        for w in (self.root, card, row1, row2, self.dot_canvas, self.lbl_down, self.lbl_up, self.lbl_campus):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._do_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)
            w.bind("<Double-Button-1>", lambda _e: self._toggle_compact_mode())
            w.bind("<Button-3>", self._show_context_menu)
            if platform.system() == "Darwin":
                w.bind("<Button-2>", self._show_context_menu)

    def _build_context_menu(self) -> None:
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="🔄 立即重连校园网", command=self.campus_daemon.trigger_reconnect_now)
        self.menu.add_command(label="⚡ 立即检测代理延迟", command=self.net_monitor.trigger_proxy_probe_now)
        self.menu.add_separator()
        self.menu.add_command(label="📋 立即触发宿舍打卡", command=lambda: self.checkin_daemon.trigger_now(manual=True))
        self.menu.add_command(label="✅ 标记今日已打卡", command=lambda: self.checkin_daemon.mark_done_today("manual"))
        self.menu.add_command(label="↩️ 重置今日打卡状态", command=self.checkin_daemon.reset_today)
        self.menu.add_separator()
        self.menu.add_command(label="🔹 切换极简迷你条 (双击)", command=self._toggle_compact_mode)
        self.menu.add_command(label="🧲 开启/关闭自动贴边隐藏", command=self._toggle_auto_dock)
        self.menu.add_command(label="📌 切换始终置顶 / 不遮挡窗口", command=self._toggle_topmost)
        self.menu.add_separator()
        self.menu.add_command(label="⚙ 打开设置中心", command=self.open_settings)
        self.menu.add_command(label="❌ 退出 CampusGuard", command=self.quit_app)

    def _show_context_menu(self, event: tk.Event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _start_drag(self, event: tk.Event) -> None:
        self._dragging = True
        self._cancel_dock_timer()
        self._expand_from_edge()
        self._drag_x = event.x
        self._drag_y = event.y

    def _do_drag(self, event: tk.Event) -> None:
        x = self.root.winfo_x() + (event.x - self._drag_x)
        y = self.root.winfo_y() + (event.y - self._drag_y)
        self.root.geometry(f"+{x}+{y}")

    def _end_drag(self, _event: tk.Event) -> None:
        self._dragging = False
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self._expanded_pos = (x, y)
        self.config_mgr.update({"monitor": {"overlay_x": x, "overlay_y": y}})
        self._schedule_dock_check()

    # ------------------------------------------------------------------
    # Auto Edge-Dock & Compact Mini-Bar (Zero Desktop Obstruction)
    # ------------------------------------------------------------------

    def _detect_near_edge(self, x: int, y: int) -> Optional[str]:
        sw = self.root.winfo_screenwidth()
        w = max(1, self.root.winfo_width())
        margin = 28
        if y <= margin:
            return "top"
        if x <= margin:
            return "left"
        if x + w >= sw - margin:
            return "right"
        return None

    def _cancel_dock_timer(self) -> None:
        if self._dock_after_id is not None:
            try:
                self.root.after_cancel(self._dock_after_id)
            except Exception:
                pass
            self._dock_after_id = None

    def _schedule_dock_check(self, delay_ms: int = 1200) -> None:
        self._cancel_dock_timer()
        if self._auto_dock:
            self._dock_after_id = self.root.after(delay_ms, self._maybe_dock_to_edge)

    def _maybe_dock_to_edge(self) -> None:
        self._dock_after_id = None
        if not self._auto_dock or self._dragging or self._is_hidden_in_edge:
            return
        # Don't hide if pointer is still inside the window
        px, py = self.root.winfo_pointerx(), self.root.winfo_pointery()
        wx, wy = self.root.winfo_x(), self.root.winfo_y()
        ww, wh = self.root.winfo_width(), self.root.winfo_height()
        if wx <= px <= wx + ww and wy <= py <= wy + wh:
            return

        edge = self._detect_near_edge(wx, wy)
        if not edge:
            return
        self._docked_edge = edge
        self._expanded_pos = (wx, wy)
        sw = self.root.winfo_screenwidth()
        peek = 6  # Leave a tiny 6px edge handle
        if edge == "top":
            self.root.geometry(f"+{wx}+{-wh + peek}")
        elif edge == "left":
            self.root.geometry(f"+{-ww + peek}+{wy}")
        elif edge == "right":
            self.root.geometry(f"+{sw - peek}+{wy}")
        self._is_hidden_in_edge = True

    def _expand_from_edge(self) -> None:
        if not self._is_hidden_in_edge:
            return
        x, y = self._expanded_pos
        sw = self.root.winfo_screenwidth()
        w = max(1, self.root.winfo_width())
        if self._docked_edge == "top":
            y = 0
        elif self._docked_edge == "left":
            x = 0
        elif self._docked_edge == "right":
            x = max(0, sw - w)
        self.root.geometry(f"+{x}+{y}")
        self._is_hidden_in_edge = False

    def _on_mouse_enter(self, _event: tk.Event) -> None:
        self._cancel_dock_timer()
        self._expand_from_edge()

    def _on_mouse_leave(self, _event: tk.Event) -> None:
        if not self._dragging:
            self._schedule_dock_check(1000)

    def _apply_compact_mode(self, compact: bool, save: bool = True) -> None:
        self._compact_mode = compact
        if compact:
            self.row2.pack_forget()
        else:
            self.row2.pack(fill="x", pady=(4, 0))
        if save:
            self.config_mgr.update({"monitor": {"compact_mode": compact}})

    def _toggle_compact_mode(self) -> None:
        self._expand_from_edge()
        self._apply_compact_mode(not self._compact_mode, save=True)

    def _toggle_auto_dock(self) -> None:
        self._auto_dock = not self._auto_dock
        self.config_mgr.update({"monitor": {"auto_dock": self._auto_dock}})
        if not self._auto_dock:
            self._cancel_dock_timer()
            self._expand_from_edge()
        else:
            self._schedule_dock_check(500)

    def _toggle_topmost(self) -> None:
        self._topmost = not self._topmost
        self.config_mgr.update({"monitor": {"topmost": self._topmost}})
        self._apply_window_attrs(self._topmost, float(self.config_mgr.get()["monitor"].get("overlay_alpha", 0.88)))

    def _on_checkin_badge_click(self) -> None:
        if self.checkin_daemon.is_done_today():
            messagebox.showinfo("宿舍打卡", f"今日已完成打卡 ({self.checkin_daemon.status.last_done_time})！")
        else:
            self.checkin_daemon.trigger_now(manual=True)

    # ------------------------------------------------------------------
    # Live UI Updates
    # ------------------------------------------------------------------

    def _update_speed_ui(self, m: NetworkMetrics) -> None:
        self.lbl_down.config(text=f"↓ {m.down_text}")
        self.lbl_up.config(text=f"  ↑ {m.up_text}")
        self.lbl_proxy.config(text=m.proxy_label)
        if m.proxy_latency_ms is None:
            color = FG_MUTED
        elif m.proxy_latency_ms < 0 or m.proxy_latency_ms > 450:
            color = ACCENT_RED
        elif m.proxy_latency_ms > 180:
            color = ACCENT_AMBER
        else:
            color = ACCENT_GREEN
        self.lbl_proxy.config(fg=color)

    def _update_campus_ui(self, st: CampusStatus) -> None:
        color_map = {
            "online": ACCENT_GREEN,
            "reconnecting": ACCENT_AMBER,
            "offline": ACCENT_RED,
            "auth_error": ACCENT_RED,
            "paused": FG_MUTED,
            "checking": ACCENT_AMBER,
        }
        c = color_map.get(st.state, FG_MUTED)
        self.dot_canvas.itemconfig(self.dot_id, fill=c)
        short_map = {
            "online": f"在线({st.ssid[:10]})" if st.ssid else "校园网在线",
            "reconnecting": "重连中...",
            "offline": "已断网",
            "auth_error": "认证异常",
            "paused": "守护暂停",
            "checking": "检测中",
        }
        self.lbl_campus.config(text=short_map.get(st.state, st.message[:12]), fg=c if st.state != "online" else FG_MUTED)

    def _update_checkin_ui(self, st: CheckinStatus) -> None:
        if st.done_today:
            self.lbl_checkin.config(text="✓ 已打卡", fg=ACCENT_GREEN)
        elif st.in_window:
            self.lbl_checkin.config(text="⏰ 需打卡!", fg=ACCENT_RED)
        else:
            self.lbl_checkin.config(text=f"打卡 {st.window_text.split('-')[0]}", fg=ACCENT_AMBER)

    # ------------------------------------------------------------------
    # Dorm Check-in Reminder Popup
    # ------------------------------------------------------------------

    def _show_reminder_popup(self, title: str, link: str, hint: str) -> None:
        if self._reminder_win and self._reminder_win.winfo_exists():
            self._reminder_win.lift()
            return

        win = tk.Toplevel(self.root)
        self._reminder_win = win
        win.title(f"⏰ {title}")
        win.attributes("-topmost", True)
        win.configure(bg=BG_PANEL)
        win.resizable(False, False)

        frame = tk.Frame(win, bg=BG_PANEL, padx=18, pady=16)
        frame.pack(fill="both", expand=True)

        tk.Label(frame, text=f"⏰ {title}", fg=FG_PRIMARY, bg=BG_PANEL, font=_ui_font(12, bold=True)).pack(anchor="w")
        tk.Label(
            frame,
            text=hint,
            fg=FG_MUTED,
            bg=BG_PANEL,
            font=_ui_font(9),
            justify="left",
            wraplength=420,
        ).pack(anchor="w", pady=(8, 10))

        if link:
            link_box = tk.Entry(frame, width=54, font=_mono_font(9))
            link_box.insert(0, link)
            link_box.configure(state="readonly")
            link_box.pack(fill="x", pady=(0, 12))

        btns = tk.Frame(frame, bg=BG_PANEL)
        btns.pack(fill="x")

        tk.Button(
            btns,
            text="📋 复制链接",
            command=lambda: copy_to_clipboard(link),
            bg="#2563EB",
            fg="white",
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            btns,
            text="💬 打开微信",
            command=launch_wechat,
            bg="#059669",
            fg="white",
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side="left", padx=(0, 6))

        def _mark_done() -> None:
            self.checkin_daemon.mark_done_today("manual_confirmed")
            win.destroy()

        tk.Button(
            btns,
            text="✅ 今日已打卡",
            command=_mark_done,
            bg="#16A34A",
            fg="white",
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            btns,
            text="稍后提醒",
            command=win.destroy,
            bg="#334155",
            fg="white",
            relief="flat",
            padx=10,
            pady=5,
        ).pack(side="right")

        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        win.geometry(f"+{(sw - ww) // 2}+{(sh - wh) // 3}")

    # ------------------------------------------------------------------
    # Settings Center
    # ------------------------------------------------------------------

    def open_settings(self) -> None:
        if self._settings_win and self._settings_win.winfo_exists():
            self._settings_win.lift()
            return

        cfg = self.config_mgr.get()
        cur_user, cur_pwd = self.vault.get_campus_credentials()
        cur_token = self.vault.get_checkin_token()

        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("CampusGuard 设置中心")
        win.geometry("540x470")
        win.attributes("-topmost", True)
        win.resizable(False, False)

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=10, pady=(10, 6))

        # --- Tab 1: Campus Network ---
        tab_net = ttk.Frame(nb, padding=12)
        nb.add(tab_net, text=" 校园网自动重连 ")

        v_net_en = tk.BooleanVar(value=cfg["campus"]["enabled"])
        v_user = tk.StringVar(value=cur_user)
        v_pwd = tk.StringVar(value=cur_pwd)
        v_carrier = tk.StringVar(value=cfg["campus"]["carrier"])
        v_adapter = tk.StringVar(value=cfg["campus"]["adapter"])
        v_portal = tk.StringVar(value=cfg["campus"]["portal_url"])
        v_interval = tk.StringVar(value=str(cfg["campus"]["check_interval_sec"]))

        ttk.Checkbutton(tab_net, text="启用校园网断线自动无缝重连", variable=v_net_en).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        ttk.Label(tab_net, text="校园网账号：").grid(row=1, column=0, sticky="e", pady=4)
        ttk.Entry(tab_net, textvariable=v_user, width=36).grid(row=1, column=1, sticky="w", pady=4)

        ttk.Label(tab_net, text="校园网密码：").grid(row=2, column=0, sticky="e", pady=4)
        ttk.Entry(tab_net, textvariable=v_pwd, show="•", width=36).grid(row=2, column=1, sticky="w", pady=4)

        ttk.Label(tab_net, text="运营商选项：").grid(row=3, column=0, sticky="e", pady=4)
        carrier_cb = ttk.Combobox(tab_net, textvariable=v_carrier, values=list(CARRIER_LABELS.keys()), state="readonly", width=33)
        carrier_cb.grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(tab_net, text="cmcc=中国移动 | telecom=电信 | unicom=联通 | campus=校园网", foreground="#64748B").grid(row=4, column=1, sticky="w")

        ttk.Label(tab_net, text="认证协议：").grid(row=5, column=0, sticky="e", pady=4)
        ttk.Combobox(
            tab_net,
            textvariable=v_adapter,
            values=["auto", "csu_drcom", "generic_drcom", "ruijie_eportal", "srun", "custom_http"],
            state="readonly",
            width=33,
        ).grid(row=5, column=1, sticky="w", pady=4)

        ttk.Label(tab_net, text="认证网关地址：").grid(row=6, column=0, sticky="e", pady=4)
        ttk.Entry(tab_net, textvariable=v_portal, width=36).grid(row=6, column=1, sticky="w", pady=4)
        ttk.Label(tab_net, text="中南大学保持默认即可（对应 portal.csu.edu.cn/a79.htm 后台接口）", foreground="#64748B").grid(row=7, column=1, sticky="w")

        ttk.Label(tab_net, text="检测间隔(秒)：").grid(row=8, column=0, sticky="e", pady=4)
        ttk.Entry(tab_net, textvariable=v_interval, width=12).grid(row=8, column=1, sticky="w", pady=4)

        ttk.Label(
            tab_net,
            text=f"🔒 加密后端：{self.vault.backend_name}（密码加密存放，不写入明文配置）",
            foreground="#059669",
        ).grid(row=9, column=0, columnspan=2, sticky="w", pady=(10, 4))

        # --- Tab 2: Dorm Check-in ---
        tab_chk = ttk.Frame(nb, padding=12)
        nb.add(tab_chk, text=" 宿舍定时打卡 ")

        v_chk_en = tk.BooleanVar(value=cfg["checkin"]["enabled"])
        v_chk_link = tk.StringVar(value=cfg["checkin"]["link"])
        v_chk_mode = tk.StringVar(value=cfg["checkin"]["mode"])
        v_win_s = tk.StringVar(value=cfg["checkin"]["window_start"])
        v_win_e = tk.StringVar(value=cfg["checkin"]["window_end"])
        v_remind = tk.StringVar(value=str(cfg["checkin"]["remind_interval_min"]))
        v_api_url = tk.StringVar(value=cfg["checkin"]["http_api"]["url"])
        v_token = tk.StringVar(value=cur_token)
        v_webhook = tk.StringVar(value=cfg["checkin"]["webhook_url"])

        ttk.Checkbutton(tab_chk, text="启用每晚宿舍定时打卡", variable=v_chk_en).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

        ttk.Label(tab_chk, text="打卡链接：").grid(row=1, column=0, sticky="e", pady=4)
        ttk.Entry(tab_chk, textvariable=v_chk_link, width=38).grid(row=1, column=1, sticky="w", pady=4)

        ttk.Label(tab_chk, text="打卡模式：").grid(row=2, column=0, sticky="e", pady=4)
        ttk.Combobox(
            tab_chk,
            textvariable=v_chk_mode,
            values=["auto", "wechat_rpa", "http_api", "browser_open", "wechat_assist"],
            state="readonly",
            width=35,
        ).grid(row=2, column=1, sticky="w", pady=4)

        win_row = ttk.Frame(tab_chk)
        win_row.grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(tab_chk, text="打卡时段：").grid(row=3, column=0, sticky="e", pady=4)
        ttk.Entry(win_row, textvariable=v_win_s, width=8).pack(side="left")
        ttk.Label(win_row, text=" 至 ").pack(side="left")
        ttk.Entry(win_row, textvariable=v_win_e, width=8).pack(side="left")
        ttk.Label(win_row, text="  失败重试(分)：").pack(side="left")
        ttk.Entry(win_row, textvariable=v_remind, width=5).pack(side="left")

        ttk.Label(
            tab_chk,
            text="── 以下 3 项为高级可选（普通同学全部留空即可，不用填！）──",
            foreground="#059669",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 4))

        ttk.Label(tab_chk, text="HTTP接口(留空即可)：").grid(row=5, column=0, sticky="e", pady=4)
        ttk.Entry(tab_chk, textvariable=v_api_url, width=36).grid(row=5, column=1, sticky="w", pady=4)

        ttk.Label(tab_chk, text="接口Token(留空即可)：").grid(row=6, column=0, sticky="e", pady=4)
        ttk.Entry(tab_chk, textvariable=v_token, show="•", width=36).grid(row=6, column=1, sticky="w", pady=4)

        ttk.Label(tab_chk, text="手机推送(留空即可)：").grid(row=7, column=0, sticky="e", pady=4)
        ttk.Entry(tab_chk, textvariable=v_webhook, width=36).grid(row=7, column=1, sticky="w", pady=4)

        btn_test_chk = ttk.Button(
            tab_chk,
            text="立即测试打卡",
            command=lambda: self.checkin_daemon.trigger_now(manual=True),
        )
        btn_test_chk.grid(row=8, column=1, sticky="w", pady=(10, 0))

        # --- Tab 3: Speed Overlay & Proxy ---
        tab_mon = ttk.Frame(nb, padding=12)
        nb.add(tab_mon, text=" 网速悬浮窗与代理 ")

        nic_choices = ["auto", "physical", "proxy_tun"] + list_active_nics()
        v_nic = tk.StringVar(value=cfg["monitor"]["nic_mode"])
        v_probe = tk.StringVar(value=cfg["monitor"]["proxy_probe_url"])
        v_alpha = tk.DoubleVar(value=float(cfg["monitor"]["overlay_alpha"]))
        v_topmost = tk.BooleanVar(value=bool(cfg["monitor"]["topmost"]))
        v_autodock = tk.BooleanVar(value=bool(cfg["monitor"].get("auto_dock", True)))
        v_compact = tk.BooleanVar(value=bool(cfg["monitor"].get("compact_mode", False)))

        ttk.Label(tab_mon, text="监测网卡模式：").grid(row=0, column=0, sticky="e", pady=5)
        ttk.Combobox(tab_mon, textvariable=v_nic, values=nic_choices, state="readonly", width=33).grid(row=0, column=1, sticky="w", pady=5)
        ttk.Label(tab_mon, text="auto=自动过滤虚拟网卡防双计 | proxy_tun=仅看VPN隧道", foreground="#64748B").grid(row=1, column=1, sticky="w")

        ttk.Label(tab_mon, text="代理测速地址：").grid(row=2, column=0, sticky="e", pady=5)
        ttk.Entry(tab_mon, textvariable=v_probe, width=36).grid(row=2, column=1, sticky="w", pady=5)

        ttk.Label(tab_mon, text="悬浮窗透明度：").grid(row=3, column=0, sticky="e", pady=5)
        ttk.Scale(tab_mon, from_=0.55, to=1.0, variable=v_alpha, length=240).grid(row=3, column=1, sticky="w", pady=5)

        ttk.Checkbutton(tab_mon, text="靠边自动隐藏（鼠标移到边缘时滑出，零遮挡）", variable=v_autodock).grid(row=4, column=1, sticky="w", pady=3)
        ttk.Checkbutton(tab_mon, text="极简超薄单行迷你条（双击悬浮窗也可切换）", variable=v_compact).grid(row=5, column=1, sticky="w", pady=3)
        ttk.Checkbutton(tab_mon, text="悬浮窗始终置顶（取消后不遮挡浏览器/游戏）", variable=v_topmost).grid(row=6, column=1, sticky="w", pady=3)

        ttk.Label(tab_mon, text=f"数据目录：{self.config_mgr.data_dir}", foreground="#64748B").grid(row=7, column=0, columnspan=2, sticky="w", pady=(10, 0))

        # Bottom Save / Cancel bar
        bar = ttk.Frame(win, padding=(10, 4, 10, 10))
        bar.pack(fill="x")

        def _save_all() -> None:
            try:
                chk_interval = max(1.5, float(v_interval.get()))
            except ValueError:
                chk_interval = 3.0
            try:
                rem_min = max(1, int(v_remind.get()))
            except ValueError:
                rem_min = 15

            self.vault.set_campus_credentials(v_user.get(), v_pwd.get())
            if v_token.get():
                self.vault.set_checkin_token(v_token.get())

            self.config_mgr.update(
                {
                    "campus": {
                        "enabled": v_net_en.get(),
                        "carrier": v_carrier.get(),
                        "adapter": v_adapter.get(),
                        "portal_url": v_portal.get().strip(),
                        "check_interval_sec": chk_interval,
                    },
                    "checkin": {
                        "enabled": v_chk_en.get(),
                        "link": v_chk_link.get().strip(),
                        "mode": v_chk_mode.get(),
                        "window_start": v_win_s.get().strip(),
                        "window_end": v_win_e.get().strip(),
                        "remind_interval_min": rem_min,
                        "http_api": {"url": v_api_url.get().strip()},
                        "webhook_url": v_webhook.get().strip(),
                    },
                    "monitor": {
                        "nic_mode": v_nic.get(),
                        "proxy_probe_url": v_probe.get().strip(),
                        "overlay_alpha": round(float(v_alpha.get()), 2),
                        "topmost": v_topmost.get(),
                        "auto_dock": v_autodock.get(),
                        "compact_mode": v_compact.get(),
                    },
                }
            )
            self._topmost = v_topmost.get()
            self._auto_dock = v_autodock.get()
            self._apply_window_attrs(self._topmost, float(v_alpha.get()))
            self._apply_compact_mode(v_compact.get(), save=False)
            if not self._auto_dock:
                self._expand_from_edge()
            else:
                self._schedule_dock_check(500)
            self.campus_daemon.trigger_reconnect_now()
            self.net_monitor.trigger_proxy_probe_now()
            messagebox.showinfo("已保存", "所有配置已加密保存并即时生效！", parent=win)
            win.destroy()

        ttk.Button(bar, text="保存并生效", command=_save_all).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")

    def run(self) -> None:
        self.campus_daemon.start()
        self.checkin_daemon.start()
        self.net_monitor.start()
        try:
            self.root.mainloop()
        finally:
            self.stop_all()

    def stop_all(self) -> None:
        self.campus_daemon.stop()
        self.checkin_daemon.stop()
        self.net_monitor.stop()

    def quit_app(self) -> None:
        self.stop_all()
        self.root.quit()
        self.root.destroy()
