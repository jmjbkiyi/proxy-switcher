from __future__ import annotations

import os
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from src.controller import ControllerError, MihomoController


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text or ("" if json_data is None else str(json_data))
        self.content = b"" if (json_data is None and not text) else b"1"

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("No JSON")
        return self._json


class TestMihomoController(unittest.TestCase):
    def test_session_ignores_env_socks_proxy(self) -> None:
        # 若 trust_env=True，设置非法或无依赖的 socks5 环境变量会导致 requests 直接抛 InvalidSchema
        with patch.dict(os.environ, {
            "ALL_PROXY": "socks5://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
        }):
            ctrl = MihomoController("0.0.0.0:9097", secret="sec")
            self.assertFalse(ctrl._session.trust_env)
            self.assertEqual(ctrl.base_url, "http://127.0.0.1:9097")
            ctrl.close()

    def test_resolve_main_group_airport_and_acl4ssr_and_global(self) -> None:
        ctrl = MihomoController("http://127.0.0.1:9097", "sec")
        try:
            # 模拟 Go map 按字母序返回 AI / Auto(URLTest) 排在中文主组『快雷GO』前面，且配置误写了 default_group=GLOBAL
            proxies = {
                "AI": {"type": "Selector", "now": "🇺🇸 US-01", "all": ["🇺🇸 US-01"]},
                "Auto": {"type": "URLTest", "now": "🇭🇰 HK-01", "all": ["🇭🇰 HK-01", "🇺🇸 US-01"]},
                "GLOBAL": {
                    "type": "Selector",
                    "now": "DIRECT",
                    # GLOBAL.all 保留 config.yaml 原始顺序：快雷GO 在最前
                    "all": ["快雷GO", "Auto", "AI", "🇭🇰 HK-01", "🇺🇸 US-01"],
                },
                "快雷GO": {
                    "type": "Selector",
                    "now": "Auto",
                    "all": ["剩余流量：100GB", "Auto", "🇭🇰 HK-01", "🇺🇸 US-01"],
                },
                "🇭🇰 HK-01": {"type": "Shadowsocks"},
                "🇺🇸 US-01": {"type": "Trojan"},
            }
            with patch.object(ctrl, "get_rules", return_value=[
                {"type": "DomainSuffix", "payload": "openai.com", "proxy": "AI"},
                {"type": "Match", "payload": "", "proxy": "快雷GO"},
            ]):
                # 1. rule 模式下即使 default_group="GLOBAL"，也绝不返回 GLOBAL，而是精准命中『快雷GO』
                g_rule = ctrl.resolve_main_group(default_group="GLOBAL", mode="rule", proxies=proxies)
                self.assertEqual(g_rule, "快雷GO")

                # 2. global 模式下返回 GLOBAL
                g_global = ctrl.resolve_main_group(default_group="PROXY", mode="global", proxies=proxies)
                self.assertEqual(g_global, "GLOBAL")

                # 3. 显式模糊组名解析
                g_explicit = ctrl.resolve_main_group(explicit_group="快雷", mode="rule", proxies=proxies)
                self.assertEqual(g_explicit, "快雷GO")

            # 4. 模拟 ACL4SSR：Match -> 🐟 漏网之鱼（仅包裹其它组，now 指向 🚀 节点选择）
            acl_proxies = {
                "🐟 漏网之鱼": {
                    "type": "Selector",
                    "now": "🚀 节点选择",
                    "all": ["🚀 节点选择", "♻️ 自动选择", "DIRECT"],
                },
                "🚀 节点选择": {
                    "type": "Selector",
                    "now": "🇯🇵 JP-01",
                    "all": ["♻️ 自动选择", "🇯🇵 JP-01"],
                },
                "♻️ 自动选择": {"type": "URLTest", "now": "🇯🇵 JP-01", "all": ["🇯🇵 JP-01"]},
                "🇯🇵 JP-01": {"type": "VMess"},
                "GLOBAL": {
                    "type": "Selector",
                    "now": "DIRECT",
                    "all": ["🚀 节点选择", "♻️ 自动选择", "🐟 漏网之鱼", "🇯🇵 JP-01"],
                },
            }
            with patch.object(ctrl, "get_rules", return_value=[
                {"type": "Match", "payload": "", "proxy": "🐟 漏网之鱼"},
            ]):
                self.assertEqual(
                    ctrl.resolve_main_group(default_group="GLOBAL", mode="rule", proxies=acl_proxies),
                    "🚀 节点选择",
                )

            # 5. 多跳落地节点解析 + 防环保护
            eff, chain = ctrl.resolve_effective_node("快雷GO", proxies=proxies)
            self.assertEqual(eff, "🇭🇰 HK-01")
            self.assertEqual(chain, ["快雷GO", "Auto", "🇭🇰 HK-01"])

            cyclic = {
                "A": {"type": "Selector", "now": "B", "all": ["B"]},
                "B": {"type": "Selector", "now": "A", "all": ["A"]},
            }
            eff_c, chain_c = ctrl.resolve_effective_node("A", proxies=cyclic)
            self.assertEqual(eff_c, "B")
            self.assertEqual(chain_c, ["A", "B"])
        finally:
            ctrl.close()

    def test_switch_closes_connections_and_tun_defaults(self) -> None:
        ctrl = MihomoController("http://127.0.0.1:9090", "sec")
        calls: list[tuple[str, str, Any]] = []

        def fake_req(method: str, path: str, *, json_body: Any = None, params: Any = None, timeout: Any = None) -> Any:
            calls.append((method, path, json_body))
            if method == "GET" and path == "/configs":
                return FakeResponse(200, {"mode": "rule", "tun": {"enable": False}}).json()
            return None

        try:
            with patch.object(ctrl, "_request", side_effect=fake_req):
                closed = ctrl.select_proxy("PROXY", "🇺🇸 US-01", close_connections=True)
                self.assertTrue(closed)
                self.assertEqual(calls[0], ("PUT", "/proxies/PROXY", {"name": "🇺🇸 US-01"}))
                self.assertEqual(calls[1], ("DELETE", "/connections", None))

                calls.clear()
                ctrl.set_tun(True)
                patch_call = next(c for c in calls if c[0] == "PATCH")
                tun_payload = patch_call[2]["tun"]
                self.assertTrue(tun_payload["enable"])
                self.assertEqual(tun_payload["stack"], "mixed")
                self.assertTrue(tun_payload["auto-route"])
                self.assertTrue(tun_payload["auto-detect-interface"])
                self.assertEqual(tun_payload["dns-hijack"], ["any:53"])
        finally:
            ctrl.close()

    def test_concurrent_delay_testing_speed_and_order(self) -> None:
        ctrl = MihomoController("http://127.0.0.1:9090", "sec")
        nodes = [f"Node-{i:02d}" for i in range(16)]

        def slow_delay(name: str, *, url: str = "", timeout: int = 5000) -> dict[str, Any]:
            time.sleep(0.08)
            idx = int(name.split("-")[1])
            if idx % 5 == 0:
                return {"node": name, "delay": None, "ok": False, "error": "timeout"}
            return {"node": name, "delay": 100 + idx, "ok": True}

        try:
            with patch.object(ctrl, "test_delay", side_effect=slow_delay):
                t0 = time.perf_counter()
                res = ctrl.test_nodes_concurrent(nodes, max_workers=16)
                elapsed = time.perf_counter() - t0
                # 16 个各耗时 80ms 的节点若串行需 1.28s+，并发应在 0.45s 内完成且严格保序
                self.assertLess(elapsed, 0.55)
                self.assertEqual([r["node"] for r in res], nodes)
                self.assertFalse(res[0]["ok"])
                self.assertEqual(res[1]["delay"], 101)
        finally:
            ctrl.close()

    def test_extract_proxy_ports(self) -> None:
        ports = MihomoController.extract_proxy_ports({"mixed-port": 7897, "port": 0, "socks-port": 0, "allow-lan": False})
        self.assertEqual(ports["proxy_url"], "http://127.0.0.1:7897")
        self.assertEqual(ports["proxy_env"]["HTTP_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(ports["proxy_env"]["ALL_PROXY"], "socks5://127.0.0.1:7897")


if __name__ == "__main__":
    unittest.main()
