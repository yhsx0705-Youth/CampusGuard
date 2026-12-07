"""Thread-safe configuration and daily check-in state management."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .vault import get_app_data_dir

DEFAULT_CONFIG: Dict[str, Any] = {
    "campus": {
        "enabled": True,
        "adapter": "auto",  # auto | csu_drcom | generic_drcom | ruijie_eportal | srun | custom_http
        "carrier": "cmcc",  # cmcc (中国移动) | telecom (中国电信) | unicom (中国联通) | campus (校园网)
        "portal_url": "http://portal.csu.edu.cn:802/eportal/portal/login",
        "portal_fallback_urls": [
            "http://portal.csu.edu.cn:801/eportal/portal/login",
            "http://10.1.1.1/drcom/login",
        ],
        "target_ssids": ["CSU-Student", "CSU-Guest"],
        "check_interval_sec": 3.0,
        "reconnect_cooldown_sec": 5.0,
        "connectivity_probes": [
            "http://connect.rom.miui.com/generate_204",
            "http://connectivitycheck.platform.hicloud.com/generate_204",
            "http://www.msftconnecttest.com/connecttest.txt",
        ],
        "custom_http": {
            "method": "GET",
            "url": "",
            "headers": {},
            "params_template": {},
            "body_template": {},
            "success_keywords": ["成功", "success", "already", "result\":1"],
        },
    },
    "checkin": {
        "enabled": True,
        "title": "智慧学工平安打卡",
        "link": "#小程序://智慧学工/uni-app/BBPZ4QUIoy9zNZq",
        "mode": "auto",  # auto | wechat_rpa | http_api | browser_open | wechat_assist
        "window_start": "20:00",
        "window_end": "23:30",
        "remind_interval_min": 15,
        "auto_random_delay_min": 8,
        "wechat_rpa": {
            "chat_target": "文件传输助手",
            "miniapp_title": "智慧学工",
            "miniapp_load_wait_sec": 6.0,
            "chat_link_rx": 0.78,
            "chat_link_ry": 0.68,
            "button_keywords": ["平安打卡", "立即打卡", "一键打卡", "确认打卡", "提交", "打卡", "签到"],
            "relative_clicks": [
                {"rx": 0.50, "ry": 0.85, "wait_sec": 2.0, "label": "底部主打卡按钮"},
                {"rx": 0.50, "ry": 0.62, "wait_sec": 1.5, "label": "二次确认按钮"},
            ],
            "close_after_done": True,
        },
        "http_api": {
            "method": "POST",
            "url": "",
            "headers": {},
            "json_body": {},
            "success_keywords": ["success", "成功", "已打卡", "\"code\":0", "\"code\":200"],
        },
        "webhook_url": "",
    },
    "monitor": {
        "enabled": True,
        "nic_mode": "auto",  # auto | physical | proxy_tun | <specific NIC name>
        "speed_interval_sec": 1.0,
        "proxy_probe_url": "http://www.gstatic.com/generate_204",
        "proxy_probe_interval_sec": 15.0,
        "overlay_alpha": 0.88,
        "overlay_x": None,
        "overlay_y": None,
        "topmost": True,
        "auto_dock": True,
        "compact_mode": False,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


class ConfigManager:
    """Persists non-secret configuration and daily state safely."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir or get_app_data_dir()
        self.config_file = self.data_dir / "config.local.json"
        self.state_file = self.data_dir / "state.json"
        self._lock = threading.RLock()
        self._config = self._load_config()
        self._state = self._load_state()

    def _load_config(self) -> Dict[str, Any]:
        if not self.config_file.exists():
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            self._write_json(self.config_file, cfg)
            return cfg
        try:
            loaded = json.loads(self.config_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return _deep_merge(DEFAULT_CONFIG, loaded)
        except Exception:
            pass
        return copy.deepcopy(DEFAULT_CONFIG)

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_file.exists():
            return {"last_checkin_date": "", "last_checkin_time": "", "last_checkin_mode": ""}
        try:
            loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
        return {"last_checkin_date": "", "last_checkin_time": "", "last_checkin_mode": ""}

    @staticmethod
    def _write_json(path: Path, data: Dict[str, Any]) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def get(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._config = _deep_merge(self._config, patch)
            self._write_json(self.config_file, self._config)
            return copy.deepcopy(self._config)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def update_state(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._state.update(patch)
            self._write_json(self.state_file, self._state)
            return copy.deepcopy(self._state)
