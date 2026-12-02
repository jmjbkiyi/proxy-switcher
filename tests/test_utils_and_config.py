from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import Config, ConfigError
from src.utils import (
    atomic_write_text,
    check_file_accessible,
    fuzzy_resolve,
    is_info_node,
    mask_secret,
    matches_region,
    normalize_controller_url,
    read_text_utf8,
    redact_secrets,
    safe_exists,
    safe_is_file,
    split_controller_url,
)
from src.win_system import cleanup_dead_local_system_proxy, parse_loopback_proxy_endpoints


class TestUtilsAndConfig(unittest.TestCase):
    def test_utf8_bom_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.json"
            # 模拟 Windows 记事本写入带 BOM 的 UTF-8 文件
            p.write_bytes(b"\xef\xbb\xbf" + '{"hello": "世界"}'.encode("utf-8"))
            txt = read_text_utf8(p)
            self.assertEqual(txt, '{"hello": "世界"}')
            self.assertEqual(json.loads(txt), {"hello": "世界"})

            atomic_write_text(p, '{"hello": "updated"}\n', backup_suffix=".bak")
            self.assertTrue(p.with_name("sample.json.bak").exists())
            self.assertEqual(json.loads(read_text_utf8(p) or ""), {"hello": "updated"})

        # Python 3.12+ Path.exists / is_file 遇 PermissionError 不再崩溃
        with patch.object(Path, "exists", side_effect=PermissionError("[WinError 5] 拒绝访问")), \
             patch.object(Path, "is_file", side_effect=PermissionError("[WinError 5] 拒绝访问")):
            self.assertFalse(safe_exists("C:/restricted/file.txt"))
            self.assertFalse(safe_is_file("C:/restricted/file.txt"))
            ok, reason = check_file_accessible("C:/restricted/file.txt")
            self.assertFalse(ok)
            self.assertIn("无权限访问", reason or "")

    def test_secret_redaction(self) -> None:
        self.assertEqual(mask_secret(""), "(空)")
        self.assertEqual(mask_secret("1234"), "***")
        self.assertEqual(mask_secret("abcdef123456"), "ab***56")

        payload = {
            "apps": {
                "clash-verge": {"secret": "cv_super_secret_token_99", "controller": "http://127.0.0.1:9097"},
                "flclash": {"secret": ""},
            },
            "nested": [{"secret": "short"}, {"name": "keep"}],
        }
        redacted = redact_secrets(payload)
        self.assertEqual(redacted["apps"]["clash-verge"]["secret"], "cv***99")
        self.assertEqual(redacted["apps"]["flclash"]["secret"], "")
        self.assertEqual(redacted["nested"][0]["secret"], "***")
        # 原始字典未被原地篡改
        self.assertEqual(payload["apps"]["clash-verge"]["secret"], "cv_super_secret_token_99")

    def test_controller_url_normalization(self) -> None:
        self.assertEqual(normalize_controller_url(":9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("0.0.0.0:9097"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller_url("http://0.0.0.0:9090/"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("127.0.0.1:9091"), "http://127.0.0.1:9091")
        self.assertEqual(normalize_controller_url("[::]:9090"), "http://[::1]:9090")
        self.assertEqual(split_controller_url("http://[::1]:9090"), ("::1", 9090))
        self.assertEqual(split_controller_url("0.0.0.0:9097"), ("127.0.0.1", 9097))

    def test_info_node_and_region_matching(self) -> None:
        self.assertTrue(is_info_node("剩余流量：512.4 GB"))
        self.assertTrue(is_info_node("距离下次重置剩余：15天"))
        self.assertTrue(is_info_node("套餐到期：2027-12-31"))
        self.assertTrue(is_info_node("官网：https://example.com"))
        self.assertTrue(is_info_node("DIRECT"))
        self.assertTrue(is_info_node("REJECT"))

        self.assertFalse(is_info_node("🇺🇸 DMIT-美国1 | x2"))
        self.assertFalse(is_info_node("🇯🇵 东京 IPLC-01"))

        # 地区匹配准确性与防误判（'US' 绝不能误匹配 Plus / Australia / Russia）
        self.assertTrue(matches_region("🇺🇸 DMIT-美国1 | x2", "US"))
        self.assertTrue(matches_region("LAX-Premium-01", "美国"))
        self.assertFalse(matches_region("🇭🇰 香港 Plus 01", "US"))
        self.assertFalse(matches_region("🇦🇺 Australia Sydney", "US"))
        self.assertFalse(matches_region("🇷🇺 Russia Moscow", "US"))

        self.assertTrue(matches_region("🇯🇵 大阪 BGP 02", "JP"))
        self.assertTrue(matches_region("NRT-01", "日本"))
        self.assertTrue(matches_region("🇸🇬 狮城 IEPL", "SG"))
        self.assertTrue(matches_region("🇸🇬 狮城 IEPL", "新加坡"))

    def test_fuzzy_resolve(self) -> None:
        nodes = [
            "🇭🇰 香港 01",
            "🇭🇰 香港 02",
            "🇯🇵 日本 东京 01",
            "🇺🇸\ufe0f DMIT-美国1 | x2",
        ]
        # 忽略 Emoji 变体选择符 \ufe0f
        m1, _ = fuzzy_resolve("🇺🇸 DMIT-美国1 | x2", nodes)
        self.assertEqual(m1, "🇺🇸\ufe0f DMIT-美国1 | x2")

        # 唯一子串命中
        m2, _ = fuzzy_resolve("东京", nodes)
        self.assertEqual(m2, "🇯🇵 日本 东京 01")

        # 多分词组合命中
        m3, _ = fuzzy_resolve("美国 x2", nodes)
        self.assertEqual(m3, "🇺🇸\ufe0f DMIT-美国1 | x2")

        # 歧义返回候选列表
        m4, cands = fuzzy_resolve("香港", nodes)
        self.assertIsNone(m4)
        self.assertEqual(cands, ["🇭🇰 香港 01", "🇭🇰 香港 02"])

    def test_config_defaults_and_bom_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            raw = {
                "apps": {
                    "clash-verge": {
                        "name": "Clash Verge",
                        "controller": "0.0.0.0:9097",
                        "secret": "my_secret_12345",
                    }
                },
                "default_group": "GLOBAL",
            }
            cfg_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(raw).encode("utf-8"))
            cfg = Config.load(cfg_file)
            self.assertEqual(cfg.apps["clash-verge"].controller, "http://127.0.0.1:9097")
            self.assertIn("verge-mihomo", cfg.apps["clash-verge"].extra_processes)
            self.assertTrue(any("GLOBAL" in w for w in cfg.warnings()))
            self.assertEqual(cfg.to_redacted_dict()["apps"]["clash-verge"]["secret"], "my***45")

            bad_file = Path(tmp) / "bad.json"
            bad_file.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                Config.load(bad_file)

    def test_system_proxy_cleanup_safety(self) -> None:
        self.assertEqual(
            parse_loopback_proxy_endpoints("127.0.0.1:7890"),
            [("127.0.0.1", 7890)],
        )
        self.assertEqual(
            parse_loopback_proxy_endpoints("http=127.0.0.1:7897;https=localhost:7897"),
            [("127.0.0.1", 7897), ("localhost", 7897)],
        )
        # 企业远程代理绝不能识别为本地回环清理对象
        self.assertEqual(parse_loopback_proxy_endpoints("proxy.corp.internal:8080"), [])

        with patch("src.win_system.get_system_proxy", return_value={
            "supported": True, "enabled": True, "server": "127.0.0.1:7897",
        }), patch("src.win_system.disable_system_proxy", return_value=True) as mock_disable:
            # 端口仍在监听 -> 不清理
            r_alive = cleanup_dead_local_system_proxy(lambda _h, _p: True)
            self.assertFalse(r_alive["cleaned"])
            mock_disable.assert_not_called()

            # 端口已死 -> 自动清理
            r_dead = cleanup_dead_local_system_proxy(lambda _h, _p: False)
            self.assertTrue(r_dead["cleaned"])
            mock_disable.assert_called_once()


if __name__ == "__main__":
    unittest.main()
