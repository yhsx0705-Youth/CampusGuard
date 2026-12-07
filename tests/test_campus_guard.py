"""Comprehensive unit & integration tests for CampusGuard."""

from __future__ import annotations

import datetime
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from campus_guard.campus_net import (
    CampusNetworkDaemon,
    _login_csu_drcom,
    _login_custom_http,
    _login_generic_drcom,
    _login_ruijie_eportal,
    _parse_jsonp,
    probe_connectivity,
)
from campus_guard.config import ConfigManager
from campus_guard.dorm_checkin import DormCheckinDaemon, is_in_window, resolve_checkin_mode
from campus_guard.logger import RedactingFilter
from campus_guard.net_monitor import _select_nics, format_speed
from campus_guard.vault import SecretVault, _fernet_decrypt, _fernet_encrypt, mask_account


class TestSecretVault(unittest.TestCase):
    def test_vault_roundtrip_and_no_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = SecretVault(data_dir=Path(tmp))
            vault.set_campus_credentials("2026000001", "SuperSecret!99")
            u, p = vault.get_campus_credentials()
            self.assertEqual(u, "2026000001")
            self.assertEqual(p, "SuperSecret!99")
            raw = vault.vault_file.read_bytes()
            self.assertNotIn(b"SuperSecret!99", raw)
            self.assertNotIn(b"2026000001", raw)

    def test_fernet_fallback_roundtrip(self) -> None:
        pt = b'{"campus_password": "secret123"}'
        ct = _fernet_encrypt(pt)
        self.assertNotIn(b"secret123", ct)
        self.assertEqual(_fernet_decrypt(ct), pt)

    def test_mask_account(self) -> None:
        self.assertEqual(mask_account("2026123456"), "202*****56")
        self.assertEqual(mask_account("123"), "***")
        self.assertEqual(mask_account(""), "<empty>")


class TestConfigAndLogger(unittest.TestCase):
    def test_config_deep_merge_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cm = ConfigManager(data_dir=Path(tmp))
            cm.update({"campus": {"carrier": "telecom"}, "checkin": {"window_start": "20:30"}})
            cm2 = ConfigManager(data_dir=Path(tmp))
            cfg = cm2.get()
            self.assertEqual(cfg["campus"]["carrier"], "telecom")
            self.assertEqual(cfg["campus"]["adapter"], "auto")
            self.assertEqual(cfg["checkin"]["window_start"], "20:30")
            self.assertEqual(cfg["checkin"]["window_end"], "23:30")

    def test_log_redacting_filter(self) -> None:
        flt = RedactingFilter()
        rec = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="GET /login?user_password=myPass123&token=abcXYZ",
            args=(),
            exc_info=None,
        )
        flt.filter(rec)
        self.assertNotIn("myPass123", rec.msg)
        self.assertNotIn("abcXYZ", rec.msg)
        self.assertIn("user_password=***", rec.msg)
        self.assertIn("token=***", rec.msg)


class TestCampusNet(unittest.TestCase):
    def test_parse_jsonp(self) -> None:
        data = _parse_jsonp('dr1003({"result":1,"msg":"Portal协议认证成功！"})')
        self.assertIsNotNone(data)
        self.assertEqual(data["result"], 1)

    @patch("campus_guard.campus_net._direct_session")
    def test_probe_connectivity_online_204(self, mock_sess_fn: MagicMock) -> None:
        resp = MagicMock(status_code=204, headers={}, text="")
        mock_sess_fn.return_value.get.return_value = resp
        online, portal = probe_connectivity(["http://connect.rom.miui.com/generate_204"])
        self.assertTrue(online)
        self.assertEqual(portal, "")

    @patch("campus_guard.campus_net._direct_session")
    def test_probe_connectivity_captive_redirect(self, mock_sess_fn: MagicMock) -> None:
        resp = MagicMock(
            status_code=302,
            headers={"Location": "http://portal.csu.edu.cn/eportal/index.jsp"},
            text="",
        )
        mock_sess_fn.return_value.get.return_value = resp
        online, portal = probe_connectivity(["http://connect.rom.miui.com/generate_204"])
        self.assertFalse(online)
        self.assertEqual(portal, "http://portal.csu.edu.cn/eportal/index.jsp")

    @patch("campus_guard.campus_net._direct_session")
    def test_csu_drcom_login_success(self, mock_sess_fn: MagicMock) -> None:
        resp = MagicMock(status_code=200, text='dr1003({"result":1,"msg":"Portal协议认证成功！"})')
        mock_sess_fn.return_value.get.return_value = resp
        ok, msg = _login_csu_drcom("20260001", "pwd", "cmcc", "100.65.1.10", ["http://portal.csu.edu.cn:802/eportal/portal/login"])
        self.assertTrue(ok)
        self.assertIn("中国移动", msg)
        call_kwargs = mock_sess_fn.return_value.get.call_args.kwargs
        self.assertEqual(call_kwargs["params"]["user_account"], ",0,20260001@cmccn")

    @patch("campus_guard.campus_net._direct_session")
    def test_ruijie_and_custom_http_adapters(self, mock_sess_fn: MagicMock) -> None:
        resp_rj = MagicMock(status_code=200, text='{"result":"success"}')
        resp_rj.json.return_value = {"result": "success"}
        mock_sess_fn.return_value.post.return_value = resp_rj
        ok, _ = _login_ruijie_eportal("u", "p", "cmcc", "http://10.0.0.1/eportal/index.jsp?wlanuserip=1.2.3.4")
        self.assertTrue(ok)

        resp_custom = MagicMock(status_code=200, text="login success ok")
        mock_sess_fn.return_value.request.return_value = resp_custom
        ok2, _ = _login_custom_http(
            "u",
            "p",
            "cmcc",
            "1.2.3.4",
            "",
            {"method": "POST", "url": "http://10.1.1.1/login", "body_template": {"u": "{username}"}},
        )
        self.assertTrue(ok2)

    def test_generic_drcom_no_crash_on_unreachable(self) -> None:
        with patch("campus_guard.campus_net._direct_session") as mock_sess_fn:
            mock_sess_fn.return_value.get.side_effect = ConnectionError("unreachable")
            ok, msg = _login_generic_drcom("u", "p", "campus", "10.0.0.2", "http://10.0.0.1")
            self.assertFalse(ok)
            self.assertIn("unreachable", msg)


class TestDormCheckin(unittest.TestCase):
    def test_window_boundaries(self) -> None:
        self.assertFalse(is_in_window(datetime.datetime(2026, 12, 7, 19, 59), "20:00", "23:30"))
        self.assertTrue(is_in_window(datetime.datetime(2026, 12, 7, 20, 0), "20:00", "23:30"))
        self.assertTrue(is_in_window(datetime.datetime(2026, 12, 7, 23, 30), "20:00", "23:30"))
        self.assertFalse(is_in_window(datetime.datetime(2026, 12, 7, 23, 31), "20:00", "23:30"))
        # Cross-midnight window test
        self.assertTrue(is_in_window(datetime.datetime(2026, 12, 7, 0, 15), "23:00", "01:00"))

    def test_mode_resolution(self) -> None:
        self.assertEqual(
            resolve_checkin_mode({"mode": "auto", "link": "#小程序://智慧学工/uni-app/xxx", "http_api": {"url": ""}}),
            "wechat_rpa",
        )
        self.assertEqual(
            resolve_checkin_mode({"mode": "auto", "link": "https://example.com/checkin", "http_api": {"url": ""}}),
            "browser_open",
        )
        self.assertEqual(
            resolve_checkin_mode({"mode": "auto", "link": "", "http_api": {"url": "https://api.example.com/punch"}}),
            "http_api",
        )

    @patch("campus_guard.dorm_checkin.requests.request")
    def test_http_api_checkin_marks_done_today(self, mock_req: MagicMock) -> None:
        mock_req.return_value = MagicMock(status_code=200, text='{"code":0,"msg":"打卡成功"}')
        with tempfile.TemporaryDirectory() as tmp:
            cm = ConfigManager(data_dir=Path(tmp))
            cm.update({"checkin": {"mode": "http_api", "http_api": {"url": "https://api.example.com/checkin"}}})
            vault = SecretVault(data_dir=Path(tmp))
            daemon = DormCheckinDaemon(cm, vault)
            self.assertFalse(daemon.is_done_today())
            ok, _ = daemon.trigger_now(manual=True)
            self.assertTrue(ok)
            self.assertTrue(daemon.is_done_today())


class TestNetMonitor(unittest.TestCase):
    def test_format_speed(self) -> None:
        self.assertIn("B/s", format_speed(512))
        self.assertIn("KB/s", format_speed(2048))
        self.assertIn("MB/s", format_speed(5 * 1024 * 1024))

    def test_anti_double_count_nic_selection(self) -> None:
        fake_stats = {
            "WLAN": MagicMock(isup=True),
            "Meta": MagicMock(isup=True),
            "VMware Network Adapter VMnet8": MagicMock(isup=True),
        }
        fake_counters = {k: MagicMock() for k in fake_stats}
        with patch("campus_guard.net_monitor.psutil.net_if_stats", return_value=fake_stats):
            self.assertEqual(_select_nics("auto", fake_counters), ["WLAN"])
            self.assertEqual(_select_nics("proxy_tun", fake_counters), ["Meta"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
