"""Cross-platform campus network monitor & seamless auto-login engine.

Supports:
- Automatic physical IPv4 detection (ignores VPN/TUN/VMware/Docker virtual NICs)
- Automatic captive portal redirect discovery
- Multi-protocol adapters: CSU Dr.COM ePortal, Generic Dr.COM, Ruijie ePortal, Srun, Custom HTTP
- Fast disconnect detection with safe backoff to prevent account lockout
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import platform
import random
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import psutil
import requests

from .config import ConfigManager
from .vault import SecretVault, mask_account

logger = logging.getLogger("campus_guard.campus_net")

VIRTUAL_NIC_KEYWORDS = (
    "meta",
    "clash",
    "mihomo",
    "tun",
    "tap",
    "wintun",
    "wireguard",
    "tailscale",
    "zerotier",
    "vmware",
    "vmnet",
    "virtualbox",
    "vbox",
    "vethernet",
    "hyper-v",
    "docker",
    "wsl",
    "loopback",
    "bluetooth",
    "teredo",
    "isatap",
    "utun",
    "awdl",
    "llw",
    "bridge",
)

CSU_CARRIER_SUFFIX = {
    "cmcc": "@cmccn",
    "telecom": "@telecomn",
    "unicom": "@unicomn",
    "campus": "",
}

CSU_CARRIER_FALLBACK_SUFFIX = {
    "cmcc": "@cmcc",
    "telecom": "@telecom",
    "unicom": "@unicom",
    "campus": "",
}

CARRIER_LABELS = {
    "cmcc": "中国移动",
    "telecom": "中国电信",
    "unicom": "中国联通",
    "campus": "校园网",
}


def _subprocess_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "timeout": 4,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def get_current_ssid() -> str:
    """Return currently connected Wi-Fi SSID (empty string if wired or unavailable)."""
    system = platform.system()
    try:
        if system == "Windows":
            proc = subprocess.run(["netsh", "wlan", "show", "interfaces"], **_subprocess_kwargs())
            for line in proc.stdout.splitlines():
                m = re.match(r"^\s*SSID\s*:\s*(.+?)\s*$", line)
                if m and not line.strip().startswith("BSSID"):
                    return m.group(1).strip()
        elif system == "Darwin":
            for iface in ("en0", "en1"):
                proc = subprocess.run(
                    ["networksetup", "-getairportnetwork", iface],
                    **_subprocess_kwargs(),
                )
                if proc.returncode == 0 and ":" in proc.stdout:
                    ssid = proc.stdout.split(":", 1)[1].strip()
                    if ssid and "not associated" not in ssid.lower():
                        return ssid
        else:
            proc = subprocess.run(["iwgetid", "-r"], **_subprocess_kwargs())
            if proc.returncode == 0:
                return proc.stdout.strip()
    except Exception:
        pass
    return ""


def get_physical_ipv4() -> str:
    """Return the active physical WLAN/Ethernet IPv4 address, ignoring VPN/TUN/VM NICs."""
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    candidates: List[Tuple[int, str]] = []

    for nic, addr_list in addrs.items():
        st = stats.get(nic)
        if not st or not st.isup:
            continue
        nic_lower = nic.lower()
        if any(kw in nic_lower for kw in VIRTUAL_NIC_KEYWORDS):
            continue

        for a in addr_list:
            if a.family != socket.AF_INET:
                continue
            ip = a.address
            if ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
                continue
            priority = 10
            if any(k in nic_lower for k in ("wlan", "wi-fi", "wifi", "en0", "wireless")):
                priority = 1
            elif any(k in nic_lower for k in ("ethernet", "eth", "以太网", "en1", "en2")):
                priority = 2
            candidates.append((priority, ip))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]

    # Fallback via UDP socket trick
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


@dataclass
class CampusStatus:
    state: str = "checking"  # online | reconnecting | offline | paused | auth_error
    message: str = "初始化中..."
    ssid: str = ""
    local_ip: str = ""
    portal_url: str = ""
    reconnect_count: int = 0
    last_check_ts: float = 0.0
    last_reconnect_ts: float = 0.0


def _direct_session() -> requests.Session:
    """Create a requests Session that ignores OS HTTP proxy environment variables."""
    s = requests.Session()
    s.trust_env = False
    s.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        }
    )
    return s


def probe_connectivity(probe_urls: List[str], timeout: float = 1.8) -> Tuple[bool, str]:
    """Check direct internet connectivity and capture captive portal redirect URL if offline.

    Returns:
        (is_online, discovered_portal_url)
    """
    session = _direct_session()
    discovered_portal = ""

    for url in probe_urls:
        try:
            resp = session.get(url, timeout=timeout, allow_redirects=False)
            # Standard 204 captive portal checks
            if "generate_204" in url and resp.status_code == 204:
                return True, ""
            if "connecttest.txt" in url and resp.status_code == 200 and "Microsoft Connect Test" in resp.text:
                return True, ""
            # Redirect indicates captive portal interception!
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "")
                if loc:
                    discovered_portal = urljoin(url, loc)
                return False, discovered_portal
            if resp.status_code == 200:
                body = resp.text[:2000]
                m = re.search(r"""(?:location\.href|window\.location|top\.location)\s*=\s*['"]([^'"]+)['"]""", body, re.I)
                if m:
                    discovered_portal = urljoin(url, m.group(1))
                    return False, discovered_portal
                m2 = re.search(r"""content=["']\d+;\s*url=([^"']+)["']""", body, re.I)
                if m2:
                    discovered_portal = urljoin(url, m2.group(1))
                    return False, discovered_portal
                # Unexpected 200 on generate_204 means hijacked by portal
                if "generate_204" in url:
                    return False, discovered_portal
                return True, ""
        except requests.RequestException:
            continue

    return False, discovered_portal


# ---------------------------------------------------------------------------
# Multi-protocol Login Adapters
# ---------------------------------------------------------------------------

def _parse_jsonp(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _login_csu_drcom(
    username: str,
    password: str,
    carrier: str,
    local_ip: str,
    portal_urls: List[str],
) -> Tuple[bool, str]:
    """Central South University (中南大学) Dr.COM / ePortal login."""
    primary_suffix = CSU_CARRIER_SUFFIX.get(carrier, "@cmccn")
    fallback_suffix = CSU_CARRIER_FALLBACK_SUFFIX.get(carrier, "")
    suffix_candidates = list(dict.fromkeys([primary_suffix, fallback_suffix]))
    session = _direct_session()
    last_err = "未连接到认证网关"

    for suffix in suffix_candidates:
        user_account = f",0,{username}{suffix}"
        got_server_reply = False
        for url in portal_urls:
            if not url:
                continue
            try:
                params = {
                    "callback": "dr1003",
                    "login_method": "1",
                    "user_account": user_account,
                    "user_password": password,
                    "wlan_user_ip": local_ip,
                    "wlan_user_ipv6": "",
                    "wlan_user_mac": "000000000000",
                    "wlan_ac_ip": "",
                    "wlan_ac_name": "",
                    "jsVersion": "4.1.3",
                    "terminal_type": "1",
                    "lang": "zh-cn",
                    "v": str(random.randint(1000, 9999)),
                }
                resp = session.get(url, params=params, timeout=1.8)
                got_server_reply = True
                text = resp.text
                data = _parse_jsonp(text)
                if data:
                    result = str(data.get("result", ""))
                    msg = str(data.get("msg", "") or data.get("ret_code", ""))
                    if result == "1" or "已经在线" in msg or "成功" in msg or "already" in msg.lower():
                        return True, f"认证成功 ({CARRIER_LABELS.get(carrier, carrier)})"
                    last_err = f"网关返回: {msg or text[:120]}"
                    if any(k in msg for k in ("密码错误", "欠费", "停机")):
                        return False, f"AUTH_FATAL:{last_err}"
                elif any(k in text.lower() for k in ("认证成功", "login success", "already online")):
                    return True, "认证成功"
                else:
                    last_err = f"HTTP {resp.status_code}: {text[:100]}"
            except Exception as exc:
                last_err = f"{url} -> {exc}"
        # Only try fallback suffix if the gateway actually replied (avoid wasting timeouts on unreachable hosts)
        if not got_server_reply:
            break

    return False, last_err


def _login_generic_drcom(
    username: str,
    password: str,
    carrier: str,
    local_ip: str,
    portal_url: str,
) -> Tuple[bool, str]:
    """Generic Dr.COM web portal (supports eportal GET & classic /drcom/login)."""
    session = _direct_session()
    parsed = urlparse(portal_url or "http://10.1.1.1")
    origin = f"{parsed.scheme or 'http'}://{parsed.netloc}"

    # Try eportal style first
    if "eportal" in portal_url:
        ok, msg = _login_csu_drcom(username, password, carrier, local_ip, [portal_url])
        if ok:
            return True, msg

    # Classic Dr.COM /drcom/login GET/POST
    try:
        login_url = f"{origin}/drcom/login"
        r3_map = {"campus": "0", "telecom": "1", "cmcc": "2", "unicom": "3"}
        params = {
            "callback": "dr1003",
            "DDDDD": username,
            "upass": password,
            "0MKKey": "123456",
            "R1": "0",
            "R2": "",
            "R3": r3_map.get(carrier, "0"),
            "R6": "0",
            "para": "00",
            "v6ip": "",
            "v": str(random.randint(1000, 9999)),
        }
        resp = session.get(login_url, params=params, timeout=5)
        data = _parse_jsonp(resp.text)
        if data and str(data.get("result", "")) == "1":
            return True, "Dr.COM 认证成功"
        if "成功" in resp.text or "UID" in resp.text:
            return True, "Dr.COM 认证成功"
        return False, f"Dr.COM 返回: {resp.text[:120]}"
    except Exception as exc:
        return False, str(exc)


def _login_ruijie_eportal(
    username: str,
    password: str,
    carrier: str,
    portal_url: str,
) -> Tuple[bool, str]:
    """Generic Ruijie ePortal (eportal/InterFace.do?method=login)."""
    if not portal_url:
        return False, "未发现锐捷认证地址"
    session = _direct_session()
    parsed = urlparse(portal_url)
    origin = f"{parsed.scheme or 'http'}://{parsed.netloc}"
    query_string = parsed.query
    service_map = {"cmcc": "移动", "telecom": "电信", "unicom": "联通", "campus": ""}

    try:
        login_api = f"{origin}/eportal/InterFace.do?method=login"
        payload = {
            "userId": username,
            "password": password,
            "service": service_map.get(carrier, ""),
            "queryString": query_string,
            "operatorPwd": "",
            "operatorUserId": "",
            "validcode": "",
            "passwordEncrypt": "false",
        }
        resp = session.post(login_api, data=payload, timeout=5)
        try:
            data = resp.json()
            if data.get("result") == "success":
                return True, "锐捷 ePortal 认证成功"
            return False, f"锐捷返回: {data.get('message', resp.text[:120])}"
        except Exception:
            if "success" in resp.text.lower() or "成功" in resp.text:
                return True, "锐捷 ePortal 认证成功"
            return False, resp.text[:120]
    except Exception as exc:
        return False, str(exc)


def _login_srun(
    username: str,
    password: str,
    local_ip: str,
    portal_url: str,
) -> Tuple[bool, str]:
    """Generic Srun (深澜) portal basic auth attempt."""
    if not portal_url:
        return False, "未发现深澜认证地址"
    session = _direct_session()
    parsed = urlparse(portal_url)
    origin = f"{parsed.scheme or 'http'}://{parsed.netloc}"
    qs = parse_qs(parsed.query)
    ac_id = qs.get("ac_id", ["1"])[0]
    ip = local_ip or qs.get("ip", [""])[0]

    try:
        cb = f"jQuery1124_{int(time.time() * 1000)}"
        ch = session.get(
            f"{origin}/cgi-bin/get_challenge",
            params={"callback": cb, "username": username, "ip": ip},
            timeout=5,
        )
        ch_data = _parse_jsonp(ch.text) or {}
        token = ch_data.get("challenge", "")
        hmd5 = hmac.new(token.encode(), password.encode(), hashlib.md5).hexdigest() if token else password

        resp = session.get(
            f"{origin}/cgi-bin/srun_portal",
            params={
                "callback": cb,
                "action": "login",
                "username": username,
                "password": f"{{MD5}}{hmd5}" if token else password,
                "ac_id": ac_id,
                "ip": ip,
                "n": "200",
                "type": "1",
            },
            timeout=5,
        )
        data = _parse_jsonp(resp.text) or {}
        if data.get("ecode") == 0 or data.get("res") == "ok" or "ok" in str(data.get("error", "")):
            return True, "深澜认证成功"
        return False, f"深澜返回: {data.get('error_msg') or data.get('error') or resp.text[:120]}"
    except Exception as exc:
        return False, str(exc)


def _render_template(obj: Any, ctx: Dict[str, str]) -> Any:
    if isinstance(obj, str):
        for k, v in ctx.items():
            obj = obj.replace(f"{{{k}}}", v)
        return obj
    if isinstance(obj, dict):
        return {k: _render_template(v, ctx) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_render_template(v, ctx) for v in obj]
    return obj


def _login_custom_http(
    username: str,
    password: str,
    carrier: str,
    local_ip: str,
    portal_url: str,
    custom_cfg: Dict[str, Any],
) -> Tuple[bool, str]:
    url_tpl = custom_cfg.get("url", "").strip()
    if not url_tpl:
        return False, "自定义 HTTP 认证 URL 为空"
    ctx = {
        "username": username,
        "password": password,
        "carrier": carrier,
        "ip": local_ip,
        "portal_url": portal_url,
    }
    url = _render_template(url_tpl, ctx)
    method = str(custom_cfg.get("method", "GET")).upper()
    headers = _render_template(custom_cfg.get("headers", {}), ctx)
    params = _render_template(custom_cfg.get("params_template", {}), ctx)
    body = _render_template(custom_cfg.get("body_template", {}), ctx)
    keywords = custom_cfg.get("success_keywords", ["成功", "success"])

    session = _direct_session()
    try:
        resp = session.request(method, url, headers=headers, params=params, data=body or None, timeout=6)
        text_lower = resp.text.lower()
        if any(str(kw).lower() in text_lower for kw in keywords):
            return True, "自定义认证成功"
        return False, f"HTTP {resp.status_code}: {resp.text[:120]}"
    except Exception as exc:
        return False, str(exc)


class CampusNetworkDaemon:
    """Background watcher that keeps campus network seamlessly connected."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        vault: SecretVault,
        on_status: Optional[Callable[[CampusStatus], None]] = None,
    ) -> None:
        self.config_mgr = config_mgr
        self.vault = vault
        self.on_status = on_status
        self.status = CampusStatus()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._consecutive_auth_failures = 0
        self._consecutive_offline_probes = 0
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="CampusNetDaemon", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def trigger_reconnect_now(self) -> None:
        self._consecutive_auth_failures = 0
        self._wake_event.set()

    def _emit(self) -> None:
        if self.on_status:
            try:
                self.on_status(self.status)
            except Exception:
                pass

    def attempt_login(self, discovered_portal: str = "") -> Tuple[bool, str]:
        cfg = self.config_mgr.get()["campus"]
        username, password = self.vault.get_campus_credentials()
        if not username or not password:
            return False, "未配置校园网账号或密码（请点击设置填写）"

        adapter = cfg.get("adapter", "auto")
        carrier = cfg.get("carrier", "cmcc")
        local_ip = get_physical_ipv4()
        ssid = get_current_ssid()
        portal_url = discovered_portal or cfg.get("portal_url", "")

        self.status.local_ip = local_ip
        self.status.ssid = ssid
        if discovered_portal:
            self.status.portal_url = discovered_portal

        logger.info(
            "Attempting campus login | adapter=%s carrier=%s user=%s ip=%s ssid=%s",
            adapter,
            carrier,
            mask_account(username),
            local_ip,
            ssid or "<wired>",
        )

        # Auto-select best adapter
        chosen = adapter
        if adapter == "auto":
            low_portal = portal_url.lower()
            if "eportal/interface.do" in low_portal or "ruijie" in low_portal:
                chosen = "ruijie_eportal"
            elif "srun_portal" in low_portal or "srun" in low_portal:
                chosen = "srun"
            elif "csu.edu.cn" in low_portal or ssid.upper().startswith("CSU"):
                chosen = "csu_drcom"
            elif "drcom" in low_portal or "eportal" in low_portal:
                chosen = "generic_drcom"
            else:
                chosen = "csu_drcom"

        if chosen == "csu_drcom":
            urls: List[str] = []
            if discovered_portal and "eportal" in discovered_portal:
                p = urlparse(discovered_portal)
                urls.append(f"{p.scheme or 'http'}://{p.netloc}/eportal/portal/login")
            cfg_portal = str(cfg.get("portal_url", "")).strip()
            if cfg_portal:
                # If a user pasted the web page URL (e.g. https://portal.csu.edu.cn/a79.htm),
                # automatically map it to the backend Dr.COM login API (:802 / :801).
                if "a79.htm" in cfg_portal.lower() or "eportal/portal/login" not in cfg_portal.lower():
                    p = urlparse(cfg_portal)
                    host = p.hostname or "portal.csu.edu.cn"
                    urls.append(f"http://{host}:802/eportal/portal/login")
                    urls.append(f"http://{host}:801/eportal/portal/login")
                else:
                    urls.append(cfg_portal)
            urls.extend(cfg.get("portal_fallback_urls", []))
            # Deduplicate preserving order
            dedup_urls = list(dict.fromkeys(urls))
            return _login_csu_drcom(username, password, carrier, local_ip, dedup_urls)

        if chosen == "generic_drcom":
            return _login_generic_drcom(username, password, carrier, local_ip, portal_url)
        if chosen == "ruijie_eportal":
            return _login_ruijie_eportal(username, password, carrier, portal_url)
        if chosen == "srun":
            return _login_srun(username, password, local_ip, portal_url)
        if chosen == "custom_http":
            return _login_custom_http(username, password, carrier, local_ip, portal_url, cfg.get("custom_http", {}))

        return False, f"未知适配器: {chosen}"

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self.config_mgr.get()["campus"]
            interval = max(1.5, float(cfg.get("check_interval_sec", 3.0)))

            if not cfg.get("enabled", True):
                self.status.state = "paused"
                self.status.message = "校园网守护已暂停"
                self._emit()
                self._wake_event.wait(timeout=interval)
                self._wake_event.clear()
                continue

            self.status.last_check_ts = time.time()
            self.status.ssid = get_current_ssid()
            self.status.local_ip = get_physical_ipv4()

            probes = cfg.get("connectivity_probes") or ["http://connect.rom.miui.com/generate_204"]
            online, portal = probe_connectivity(probes)

            if online:
                self._consecutive_auth_failures = 0
                self._consecutive_offline_probes = 0
                self.status.state = "online"
                self.status.message = f"校园网在线 ({self.status.ssid or '有线'})"
                self._emit()
            else:
                self._consecutive_offline_probes += 1
                # If a captive portal redirect was detected, reconnect IMMEDIATELY (0 delay).
                # Only debounce 1s on silent timeout to ignore transient packet jitter.
                if not portal and self._consecutive_offline_probes < 2:
                    self._wake_event.wait(timeout=1.0)
                    self._wake_event.clear()
                    continue

                if self._consecutive_auth_failures >= 5:
                    self.status.state = "auth_error"
                    self.status.message = "账号密码错误，已暂停自动重试（请检查设置）"
                    self._emit()
                    self._wake_event.wait(timeout=60.0)
                    self._wake_event.clear()
                    self._consecutive_auth_failures = 0
                    continue

                self.status.state = "reconnecting"
                self.status.message = "检测到断网，正在秒级重连..."
                self._emit()

                ok, msg = self.attempt_login(discovered_portal=portal)
                if ok:
                    self._consecutive_auth_failures = 0
                    self._consecutive_offline_probes = 0
                    self.status.reconnect_count += 1
                    self.status.last_reconnect_ts = time.time()
                    self.status.state = "online"
                    self.status.message = f"{msg} (累计重连 {self.status.reconnect_count} 次)"
                    logger.info("Campus reconnect succeeded: %s", msg)
                    self._emit()
                else:
                    is_fatal_auth = msg.startswith("AUTH_FATAL:")
                    clean_msg = msg.replace("AUTH_FATAL:", "", 1)
                    if is_fatal_auth:
                        self._consecutive_auth_failures += 1
                    self.status.state = "offline"
                    self.status.message = f"重连重试中: {clean_msg[:44]}"
                    logger.warning("Campus reconnect retry (%s): %s", "auth" if is_fatal_auth else "net", clean_msg)
                    self._emit()
                    # Fast 2s retry on transient network timeout; longer cooldown only on fatal auth error
                    cooldown = 10.0 if is_fatal_auth else 2.0
                    self._wake_event.wait(timeout=cooldown)
                    self._wake_event.clear()
                    continue

            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
