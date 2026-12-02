"""完整 HTTP 协议栈与 CLI 端到端集成测试（通过内存级 requests BaseAdapter 驱动真实请求流水线，兼容无网络沙箱与 CI）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import unquote, urlparse

import requests
from requests.adapters import BaseAdapter

from src import cli
from src.config import Config, probe_environment
from src.controller import MihomoController


class _MihomoState:
    def __init__(self, secret: str = "e2e_super_secret_key") -> None:
        self.secret = secret
        self.mode = "rule"
        self.tun: dict[str, Any] = {"enable": False}
        self.connections_deleted = 0
        self.proxies: dict[str, dict[str, Any]] = {
            "快雷GO": {
                "type": "Selector",
                "now": "🇭🇰 香港 01",
                "all": [
                    "剩余流量：999 GB",
                    "套餐到期：2028-01-01",
                    "DIRECT",
                    "🇭🇰 香港 01",
                    "🇸🇬 新加坡 01",
                    "🇸🇬 新加坡 02",
                    "🇺🇸 DMIT-美国1 | x2",
                ],
            },
            "GLOBAL": {
                "type": "Selector",
                "now": "DIRECT",
                "all": [
                    "快雷GO",
                    "🇭🇰 香港 01",
                    "🇸🇬 新加坡 01",
                    "🇸🇬 新加坡 02",
                    "🇺🇸 DMIT-美国1 | x2",
                ],
            },
            "🇭🇰 香港 01": {"type": "Shadowsocks"},
            "🇸🇬 新加坡 01": {"type": "Trojan"},
            "🇸🇬 新加坡 02": {"type": "Trojan"},
            "🇺🇸 DMIT-美国1 | x2": {"type": "VMess"},
        }
        self.delays: dict[str, int | None] = {
            "🇭🇰 香港 01": 45,
            "🇸🇬 新加坡 01": 190,
            "🇸🇬 新加坡 02": 58,
            "🇺🇸 DMIT-美国1 | x2": None,
        }


class _InMemoryMihomoAdapter(BaseAdapter):
    """直接挂接在 requests.Session 上的真实 HTTP 路由适配器（完整覆盖 URL 编码、Header 鉴权、JSON 编解码与状态码）。"""

    def __init__(self, mihomo_port: int, state: _MihomoState, conflict_port: int) -> None:
        super().__init__()
        self.mihomo_port = mihomo_port
        self.state = state
        self.conflict_port = conflict_port

    def _resp(self, req: requests.PreparedRequest, status: int, payload: Any = None) -> requests.Response:
        r = requests.Response()
        r.status_code = status
        r.request = req
        r.url = req.url or ""
        r.encoding = "utf-8"
        if payload is None:
            r._content = b""
        elif isinstance(payload, bytes):
            r._content = payload
        else:
            r._content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            r.headers["Content-Type"] = "application/json"
        return r

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        # 严格断言 Session 没有把请求转发给外部 HTTP_PROXY / ALL_PROXY！
        if proxies:
            raise AssertionError(f"MihomoController 请求被环境代理劫持：{proxies}")

        parsed = urlparse(request.url or "")
        port = parsed.port
        path = parsed.path
        method = (request.method or "GET").upper()

        if port == self.conflict_port:
            return self._resp(request, 404, b"404 page not found")
        if port != self.mihomo_port:
            raise requests.ConnectionError(f"Connection refused on port {port}")

        # Bearer 鉴权检查
        if self.state.secret:
            auth = request.headers.get("Authorization", "")
            if auth != f"Bearer {self.state.secret}":
                return self._resp(request, 401, {"message": "Unauthorized"})

        body: dict[str, Any] = {}
        if request.body:
            raw_b = request.body.decode("utf-8") if isinstance(request.body, bytes) else str(request.body)
            if raw_b:
                body = json.loads(raw_b)

        if method == "GET" and path == "/version":
            return self._resp(request, 200, {"meta": True, "version": "Mihomo-v1.19.2"})
        if method == "GET" and path == "/configs":
            return self._resp(request, 200, {
                "mode": self.state.mode,
                "mixed-port": 7897,
                "port": 0,
                "socks-port": 0,
                "allow-lan": False,
                "tun": self.state.tun,
            })
        if method == "GET" and path == "/rules":
            return self._resp(request, 200, {
                "rules": [{"type": "Match", "payload": "", "proxy": "快雷GO"}]
            })
        if method == "GET" and path == "/proxies":
            return self._resp(request, 200, {"proxies": self.state.proxies})
        if method == "GET" and path.startswith("/proxies/") and path.endswith("/delay"):
            node_name = unquote(path[len("/proxies/"):-len("/delay")])
            d = self.state.delays.get(node_name)
            if d is None:
                return self._resp(request, 504, {"message": "Timeout"})
            return self._resp(request, 200, {"delay": d})
        if method == "GET" and path.startswith("/proxies/"):
            node_name = unquote(path[len("/proxies/"):])
            if node_name in self.state.proxies:
                return self._resp(request, 200, self.state.proxies[node_name])
            return self._resp(request, 404, {"message": "Not found"})
        if method == "PATCH" and path == "/configs":
            if "mode" in body:
                self.state.mode = str(body["mode"])
            if "tun" in body and isinstance(body["tun"], dict):
                self.state.tun.update(body["tun"])
            return self._resp(request, 204)
        if method == "PUT" and path.startswith("/proxies/"):
            group = unquote(path[len("/proxies/"):])
            if group in self.state.proxies and self.state.proxies[group].get("type") == "Selector":
                self.state.proxies[group]["now"] = body.get("name")
                return self._resp(request, 204)
            return self._resp(request, 400, {"message": "Invalid selector"})
        if method == "DELETE" and path == "/connections":
            self.state.connections_deleted += 1
            return self._resp(request, 204)
        return self._resp(request, 404, {"message": "Unknown route"})

    def close(self) -> None:
        pass


class TestEndToEndCliAndHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.mihomo_port = 19097
        self.conflict_port = 19090
        self.state = _MihomoState()
        self.adapter = _InMemoryMihomoAdapter(self.mihomo_port, self.state, self.conflict_port)

        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp_dir.name) / "config.json"
        self.cfg = Config({
            "apps": {
                "clash-verge": {
                    "name": "Clash Verge",
                    "controller": f"http://127.0.0.1:{self.mihomo_port}",
                    "secret": "e2e_super_secret_key",
                    "process_name": "clash-verge",
                },
                "flclash": {
                    "name": "FlClash",
                    "controller": f"http://127.0.0.1:{self.conflict_port}",
                    "secret": "wrong_or_unused",
                    "process_name": "FlClash",
                },
            },
            # 故意配置 GLOBAL，验证端到端在 rule 模式下依然精准操作『快雷GO』
            "default_group": "GLOBAL",
        })
        self.cfg.save(self.cfg_path)

        orig_init = MihomoController.__init__

        def patched_init(ctrl_self: MihomoController, base_url: str, secret: str = "", timeout: float = 6.0) -> None:
            orig_init(ctrl_self, base_url, secret, timeout)
            ctrl_self._session.mount("http://", self.adapter)
            ctrl_self._session.mount("https://", self.adapter)

        self._patch_ctrl = patch.object(MihomoController, "__init__", patched_init)
        self._patch_probe_detail = patch(
            "src.config.probe_port_detail",
            side_effect=lambda _h, p, timeout=0.5: (p in (self.mihomo_port, self.conflict_port), None),
        )
        self._patch_ctrl.start()
        self._patch_probe_detail.start()

    def tearDown(self) -> None:
        self._patch_probe_detail.stop()
        self._patch_ctrl.stop()
        self.tmp_dir.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        code = 0
        with patch("src.service.config_path", return_value=self.cfg_path), \
             patch("src.config.config_path", return_value=self.cfg_path), \
             patch("src.config.find_processes", return_value=[]), \
             contextlib.redirect_stdout(buf):
            try:
                cli.main(argv)
            except SystemExit as e:
                code = int(e.code or 0)
        return code, buf.getvalue()

    def test_probe_distinguishes_auth_ok_wrong_secret_port_conflict_and_sandbox(self) -> None:
        with patch("src.config.find_processes", return_value=[]):
            env = probe_environment(self.cfg)
            by_app = {a["app"]: a for a in env}

            # 1. Mihomo 鉴权通过
            self.assertTrue(by_app["clash-verge"]["auth_ok"])
            self.assertTrue(by_app["clash-verge"]["is_mihomo"])

            # 2. 非 Mihomo 服务占用端口（返回 404）：绝不能误报为 auth_ok=False（secret 错误）
            self.assertIsNone(by_app["flclash"]["auth_ok"])
            self.assertFalse(by_app["flclash"]["is_mihomo"])

            # 3. 错误 secret：准确识别为 Mihomo 鉴权失败（auth_ok=False, is_mihomo=True）
            bad_cfg = Config(self.cfg.to_dict())
            bad_cfg.apps["clash-verge"].secret = "wrong_secret"
            env_bad = probe_environment(bad_cfg)
            cv_bad = next(a for a in env_bad if a["app"] == "clash-verge")
            self.assertFalse(cv_bad["auth_ok"])
            self.assertTrue(cv_bad["is_mihomo"])

            # 4. 沙箱拦截 WinError 10013 准确标记 sandbox_blocked=True
            with patch("src.config.probe_port_detail", return_value=(False, "WinError 10013")):
                env_sb = probe_environment(self.cfg)
                self.assertTrue(env_sb[0]["sandbox_blocked"])

    def test_full_cli_workflow_under_hostile_proxy_env(self) -> None:
        # 故意注入失效的 HTTP_PROXY 与未装依赖的 socks5 ALL_PROXY，验证全程免疫环境代理劫持
        with patch.dict(os.environ, {
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "socks5://127.0.0.1:9",
        }):
            # 1. status --json（放在子命令后）
            code, out = self._run_cli(["status", "--app", "clash-verge", "--json"])
            self.assertEqual(code, 0)
            st = json.loads(out)
            self.assertTrue(st["ok"])
            self.assertEqual(st["main_group"], "快雷GO")
            self.assertEqual(st["current_node"], "🇭🇰 香港 01")
            self.assertEqual(st["mixed_port"], 7897)
            self.assertEqual(st["proxy_url"], "http://127.0.0.1:7897")

            # 2. list-nodes 默认过滤掉『剩余流量 / 套餐到期 / DIRECT』伪节点
            code, out = self._run_cli(["--json", "list-nodes", "--app", "clash-verge"])
            self.assertEqual(code, 0)
            ln = json.loads(out)
            self.assertEqual(
                ln["nodes"],
                ["🇭🇰 香港 01", "🇸🇬 新加坡 01", "🇸🇬 新加坡 02", "🇺🇸 DMIT-美国1 | x2"],
            )
            self.assertEqual(ln["filtered_info_count"], 3)

            # 3. best-node 按地区 SG 并发测速并自动切换到 58ms 的『🇸🇬 新加坡 02』，且自动打断旧连接
            code, out = self._run_cli(["best-node", "--app", "clash-verge", "--region", "SG", "--json"])
            self.assertEqual(code, 0)
            bn = json.loads(out)
            self.assertTrue(bn["ok"])
            self.assertEqual(bn["selected"], "🇸🇬 新加坡 02")
            self.assertEqual(bn["delay_ms"], 58)
            self.assertEqual(self.state.proxies["快雷GO"]["now"], "🇸🇬 新加坡 02")
            self.assertEqual(self.state.connections_deleted, 1)

            # 4. switch-node 模糊关键词匹配（"美国 x2" -> "🇺🇸 DMIT-美国1 | x2"）
            code, out = self._run_cli(["switch-node", "美国 x2", "--app", "clash-verge", "--json"])
            self.assertEqual(code, 0)
            sn = json.loads(out)
            self.assertTrue(sn["ok"])
            self.assertEqual(sn["current"], "🇺🇸 DMIT-美国1 | x2")
            self.assertEqual(self.state.connections_deleted, 2)

            # 5. set-mode global + set-tun on + test-node 整组并发测速
            code, _ = self._run_cli(["set-mode", "global", "--app", "clash-verge", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(self.state.mode, "global")
            self.assertEqual(self.state.connections_deleted, 3)

            code, _ = self._run_cli(["set-tun", "on", "--app", "clash-verge", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(self.state.tun["enable"])
            self.assertEqual(self.state.tun["stack"], "mixed")

            code, out = self._run_cli(["test-node", "--app", "clash-verge", "--group", "快雷GO", "--json"])
            self.assertEqual(code, 0)
            tn = json.loads(out)
            self.assertEqual(tn["tested_count"], 4)
            self.assertEqual(tn["alive_count"], 3)
            self.assertEqual(tn["fastest"]["node"], "🇭🇰 香港 01")

            # 6. config-show 与人类可读 status（含 Emoji 输出无编码崩溃，且无明文 secret 泄露）
            code, out_cfg = self._run_cli(["config-show", "--json"])
            self.assertEqual(code, 0)
            self.assertNotIn("e2e_super_secret_key", out_cfg)

            code, out_human = self._run_cli(["status", "--app", "clash-verge"])
            self.assertEqual(code, 0)
            self.assertIn("Clash Verge", out_human)


if __name__ == "__main__":
    unittest.main()
