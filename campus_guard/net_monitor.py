"""Lightweight real-time network speed & proxy latency monitor.

Avoids double-counting traffic when a TUN/VPN interface (e.g. Meta/Clash/utun) is active.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import psutil
import requests

from .campus_net import VIRTUAL_NIC_KEYWORDS
from .config import ConfigManager

logger = logging.getLogger("campus_guard.net_monitor")

PROXY_TUN_KEYWORDS = ("meta", "clash", "mihomo", "tun", "utun", "wintun", "wireguard", "tap")


def format_speed(bytes_per_sec: float) -> str:
    val = max(0.0, bytes_per_sec)
    if val < 1024:
        return f"{val:5.0f} B/s"
    kb = val / 1024.0
    if kb < 1024:
        return f"{kb:5.1f} KB/s"
    mb = kb / 1024.0
    if mb < 1024:
        return f"{mb:5.2f} MB/s"
    gb = mb / 1024.0
    return f"{gb:5.2f} GB/s"


def list_active_nics() -> List[str]:
    stats = psutil.net_if_stats()
    return [nic for nic, st in stats.items() if st.isup and "loopback" not in nic.lower()]


def _select_nics(nic_mode: str, per_nic_counters: dict) -> List[str]:
    stats = psutil.net_if_stats()
    up_nics = [n for n in per_nic_counters if stats.get(n) and stats[n].isup]

    if nic_mode not in ("auto", "physical", "proxy_tun") and nic_mode in per_nic_counters:
        return [nic_mode]

    if nic_mode == "proxy_tun":
        tun = [n for n in up_nics if any(k in n.lower() for k in PROXY_TUN_KEYWORDS)]
        if tun:
            return tun

    # Default 'auto' / 'physical': sum only physical NICs to avoid TUN + WLAN double counting
    physical = [n for n in up_nics if not any(k in n.lower() for k in VIRTUAL_NIC_KEYWORDS)]
    if physical:
        return physical

    return [n for n in up_nics if "loopback" not in n.lower()]


@dataclass
class NetworkMetrics:
    down_bps: float = 0.0
    up_bps: float = 0.0
    down_text: str = "  0.0 KB/s"
    up_text: str = "  0.0 KB/s"
    proxy_latency_ms: Optional[int] = None  # None = probing, -1 = timeout/unreachable
    proxy_label: str = "代理 检测中"
    active_nics: str = ""


class NetworkMonitorDaemon:
    """Samples NIC throughput every 1s and probes proxy latency periodically."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        on_metrics: Optional[Callable[[NetworkMetrics], None]] = None,
    ) -> None:
        self.config_mgr = config_mgr
        self.on_metrics = on_metrics
        self.metrics = NetworkMetrics()
        self._stop_event = threading.Event()
        self._probe_wake = threading.Event()
        self._speed_thread: Optional[threading.Thread] = None
        self._probe_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop_event.clear()
        if not (self._speed_thread and self._speed_thread.is_alive()):
            self._speed_thread = threading.Thread(target=self._speed_loop, name="SpeedMonitor", daemon=True)
            self._speed_thread.start()
        if not (self._probe_thread and self._probe_thread.is_alive()):
            self._probe_thread = threading.Thread(target=self._probe_loop, name="ProxyProbe", daemon=True)
            self._probe_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._probe_wake.set()

    def trigger_proxy_probe_now(self) -> None:
        self._probe_wake.set()

    def _emit(self) -> None:
        if self.on_metrics:
            try:
                self.on_metrics(self.metrics)
            except Exception:
                pass

    def _sum_bytes(self, counters: dict, nics: List[str]) -> Tuple[int, int]:
        recv = 0
        sent = 0
        for nic in nics:
            c = counters.get(nic)
            if c:
                recv += c.bytes_recv
                sent += c.bytes_sent
        return recv, sent

    def _speed_loop(self) -> None:
        prev_counters = psutil.net_io_counters(pernic=True)
        prev_ts = time.monotonic()

        while not self._stop_event.is_set():
            cfg = self.config_mgr.get()["monitor"]
            interval = max(0.5, float(cfg.get("speed_interval_sec", 1.0)))
            self._stop_event.wait(timeout=interval)
            if self._stop_event.is_set():
                break

            now_ts = time.monotonic()
            dt = max(0.2, now_ts - prev_ts)
            curr_counters = psutil.net_io_counters(pernic=True)

            nic_mode = str(cfg.get("nic_mode", "auto"))
            selected = _select_nics(nic_mode, curr_counters)
            # Only compare NICs present in both snapshots
            common = [n for n in selected if n in prev_counters]

            prev_recv, prev_sent = self._sum_bytes(prev_counters, common)
            curr_recv, curr_sent = self._sum_bytes(curr_counters, common)

            down_bps = max(0.0, (curr_recv - prev_recv) / dt)
            up_bps = max(0.0, (curr_sent - prev_sent) / dt)

            self.metrics.down_bps = down_bps
            self.metrics.up_bps = up_bps
            self.metrics.down_text = format_speed(down_bps)
            self.metrics.up_text = format_speed(up_bps)
            self.metrics.active_nics = ", ".join(common) if common else "无"

            prev_counters = curr_counters
            prev_ts = now_ts
            self._emit()

    def _probe_loop(self) -> None:
        session = requests.Session()
        session.trust_env = True  # Intentionally follow system/TUN proxy to measure proxy latency

        while not self._stop_event.is_set():
            cfg = self.config_mgr.get()["monitor"]
            probe_url = str(cfg.get("proxy_probe_url", "http://www.gstatic.com/generate_204")).strip()
            interval = max(5.0, float(cfg.get("proxy_probe_interval_sec", 15.0)))

            if probe_url:
                t0 = time.monotonic()
                try:
                    resp = session.get(probe_url, timeout=4.0, allow_redirects=False)
                    ms = int((time.monotonic() - t0) * 1000)
                    if resp.status_code in (200, 204, 301, 302):
                        self.metrics.proxy_latency_ms = ms
                        self.metrics.proxy_label = f"代理 {ms}ms"
                    else:
                        self.metrics.proxy_latency_ms = -1
                        self.metrics.proxy_label = f"代理 HTTP {resp.status_code}"
                except Exception:
                    self.metrics.proxy_latency_ms = -1
                    self.metrics.proxy_label = "代理 超时"
                self._emit()

            self._probe_wake.wait(timeout=interval)
            self._probe_wake.clear()
