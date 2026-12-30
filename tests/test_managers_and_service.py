from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from src.app_manager import AppManager
from src.config import Config
from src.enable_controller import enable_clash_verge, enable_flclash
from src.profile_manager import ProfileError, ProfileManager
from src.service import ProxyService


def _build_fixture_env(root: Path) -> tuple[Config, Path, Path]:
    cv_dir = root / "clash_verge_cfg"
    fc_dir = root / "flclash_cfg"
    cv_dir.mkdir(parents=True)
    fc_dir.mkdir(parents=True)

    cv_exe = root / "clash-verge.exe"
    fc_exe = root / "FlClash.exe"
    cv_exe.write_bytes(b"MZ")
    fc_exe.write_bytes(b"MZ")

    # Clash Verge 配置文件（同时含 remote 与 local 订阅）
    (cv_dir / "verge.yaml").write_text("enable_external_controller: false\n", encoding="utf-8")
    (cv_dir / "config.yaml").write_text(
        "external-controller: 127.0.0.1:9097\nsecret: cv_real_secret_token\n",
        encoding="utf-8",
    )
    (cv_dir / "profiles.yaml").write_text(
        "current: uid_kuailei\n"
        "items:\n"
        "  - uid: uid_kuailei\n"
        "    type: remote\n"
        "    name: 快雷GO\n"
        "  - uid: uid_local_custom\n"
        "    type: local\n"
        "    name: 本地自建节点\n",
        encoding="utf-8",
    )

    # FlClash SQLite 与 shared_preferences.json（含 patchClashConfig: null 边界情况）
    db_path = fc_dir / "database.sqlite"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute('CREATE TABLE profiles (id INTEGER PRIMARY KEY, label TEXT, "order" INTEGER)')
        con.execute('INSERT INTO profiles VALUES (1001, "CuteCloud", 1)')
        con.execute('INSERT INTO profiles VALUES (1002, "FSCloud", 2)')
        con.commit()
    finally:
        con.close()

    inner_cfg = {"currentProfileId": 1001, "patchClashConfig": None}
    (fc_dir / "shared_preferences.json").write_text(
        json.dumps({"flutter.config": json.dumps(inner_cfg)}),
        encoding="utf-8",
    )

    cfg = Config({
        "apps": {
            "clash-verge": {
                "name": "Clash Verge",
                "controller": "http://127.0.0.1:9097",
                "secret": "cv_real_secret_token",
                "exe_path": str(cv_exe),
                "process_name": "clash-verge",
                "config_dir": str(cv_dir),
            },
            "flclash": {
                "name": "FlClash",
                "controller": "http://127.0.0.1:9090",
                "secret": "fc_secret_token",
                "exe_path": str(fc_exe),
                "process_name": "FlClash",
                "config_dir": str(fc_dir),
            },
        },
        "subscriptions": {
            "快雷GO": {"app": "clash-verge", "profile": "uid_kuailei"},
            "已删旧套餐": {"app": "flclash", "profile": "9999"},
            "CuteCloud": {"app": "flclash", "profile": "1001"},
        },
        "default_group": "PROXY",
    })
    return cfg, cv_dir, fc_dir


class TestManagersAndService(unittest.TestCase):
    def test_switch_app_preflight_does_not_kill_working_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _build_fixture_env(Path(tmp))
            # 故意把 flclash 的 exe_path 指向不存在的文件
            cfg.apps["flclash"].exe_path = str(Path(tmp) / "missing.exe")
            mgr = AppManager(cfg)

            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_gui_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_reachable", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "stop_app") as mock_stop:
                res = mgr.switch_app("flclash")
                self.assertFalse(res["ready"])
                self.assertIn("不存在", res["error"])
                # 核心保障：前置校验拦截后，绝不能误杀正在工作的 clash-verge！
                mock_stop.assert_not_called()

    def test_switch_app_aborts_if_admin_process_cannot_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _build_fixture_env(Path(tmp))
            mgr = AppManager(cfg)

            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_gui_running", return_value=False), \
                 patch.object(mgr, "is_reachable", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "stop_app", return_value={
                     "stopped": False,
                     "permission_denied": True,
                     "error": "拒绝访问：管理员权限运行",
                 }), \
                 patch.object(mgr, "start_app") as mock_start:
                res = mgr.switch_app("flclash")
                self.assertFalse(res["ready"])
                self.assertIn("拒绝访问", res["error"])
                # 停止旧软件失败时，绝不能强行拉起第二个软件造成双核冲突
                mock_start.assert_not_called()

    def test_switch_app_cleans_dual_conflict_and_rolls_back_on_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _build_fixture_env(Path(tmp))
            mgr = AppManager(cfg)

            # 场景 A：两个软件都在跑，调用 switch_app("flclash") 必须清掉冲突的 clash-verge
            with patch.object(mgr, "is_running", return_value=True), \
                 patch.object(mgr, "is_gui_running", return_value=True), \
                 patch.object(mgr, "is_reachable", return_value=True), \
                 patch.object(mgr, "stop_app", return_value={"stopped": True}) as mock_stop:
                res = mgr.switch_app("flclash")
                self.assertTrue(res["ready"])
                mock_stop.assert_called_once_with("clash-verge", clean_system_proxy=False)

            # 场景 B：切换目标崩溃未存活（running=False），自动回滚拉起原软件 clash-verge
            start_calls: list[str] = []

            def fake_start(key: str, timeout: float = 25.0, *, minimized: bool = True) -> dict[str, Any]:
                start_calls.append(key)
                if key == "flclash":
                    return {"started": False, "ready": False, "running": False, "error": "DLL missing"}
                return {"started": True, "ready": True, "running": True}

            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_gui_running", return_value=False), \
                 patch.object(mgr, "is_reachable", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "stop_app", return_value={"stopped": True}), \
                 patch.object(mgr, "start_app", side_effect=fake_start):
                res_rb = mgr.switch_app("flclash")
                self.assertFalse(res_rb["ready"])
                self.assertEqual(start_calls, ["flclash", "clash-verge"])
                self.assertEqual(res_rb["rollback"]["app"], "clash-verge")

    def test_start_app_cleans_orphan_service_core(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _build_fixture_env(Path(tmp))
            mgr = AppManager(cfg)

            # GUI 未运行，但服务模式的 verge-mihomo 仍占着端口 -> 必须先清理孤儿内核再启动 GUI，不能误判为 already_running
            with patch.object(mgr, "is_gui_running", return_value=False), \
                 patch.object(mgr, "is_core_running", return_value=True), \
                 patch.object(mgr, "is_reachable", return_value=True), \
                 patch.object(mgr, "stop_app", return_value={"stopped": True}) as mock_stop, \
                 patch.object(mgr, "_launch_wmi", return_value=(True, None)) as mock_wmi, \
                 patch.object(mgr, "wait_ready", return_value=True), \
                 patch.object(mgr, "is_api_ready", return_value=(True, None)), \
                 patch.object(mgr, "is_running", return_value=True):
                res = mgr.start_app("clash-verge", timeout=1.0)
                self.assertTrue(res["started"])
                mock_stop.assert_called_once()
                mock_wmi.assert_called_once()

    def test_profile_manager_live_sync_idempotency_and_single_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, cv_dir, fc_dir = _build_fixture_env(Path(tmp))
            mgr = AppManager(cfg)
            pm = ProfileManager(cfg, mgr)

            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "get_active_app", return_value="clash-verge"):
                subs = pm.list_subs()
                by_name = {s["name"]: s for s in subs}
                # 自动同步客户端新增的 local 订阅与 SQLite 里的 FSCloud
                self.assertIn("本地自建节点", by_name)
                self.assertEqual(by_name["本地自建节点"]["source"], "live")
                self.assertIn("FSCloud", by_name)
                # 已在客户端删除的订阅准确标记 exists=False
                self.assertFalse(by_name["已删旧套餐"]["exists"])
                self.assertTrue(by_name["快雷GO"]["active"])

            # 1. 尝试切换到已删除的订阅 -> 前置拦截报错，绝不杀进程
            with patch.object(mgr, "stop_app") as mock_stop:
                with self.assertRaises(ProfileError):
                    pm.switch_sub("已删旧套餐")
                mock_stop.assert_not_called()

            # 2. 零重启幂等短路：当前已经是『快雷GO』且运行正常，直接秒回不重启！
            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_gui_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_reachable", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "stop_app") as mock_stop, \
                 patch.object(mgr, "start_app") as mock_start:
                r_idem = pm.switch_sub("快雷")  # 同时验证模糊匹配
                self.assertTrue(r_idem["ok"])
                self.assertTrue(r_idem["already_active"])
                mock_stop.assert_not_called()
                mock_start.assert_not_called()

            # 3. 跨软件从 FlClash 切到 Clash Verge『本地自建节点』：仅单次启动 Clash Verge（修复旧版二次重启 Bug）
            with patch.object(mgr, "is_running", side_effect=lambda k: k == "flclash"), \
                 patch.object(mgr, "is_gui_running", side_effect=lambda k: k == "flclash"), \
                 patch.object(mgr, "is_reachable", return_value=False), \
                 patch.object(mgr, "stop_app", return_value={"stopped": True}) as mock_stop, \
                 patch.object(mgr, "start_app", return_value={"started": True, "ready": True}) as mock_start:
                r_sw = pm.switch_sub("自建节点")
                self.assertTrue(r_sw["ok"])
                self.assertEqual(pm._read_cv_current(cv_dir), "uid_local_custom")
                mock_stop.assert_called_once_with("flclash", clean_system_proxy=False)
                mock_start.assert_called_once_with("clash-verge", timeout=40.0, minimized=True)

            # 4. FlClash SQLite 套餐切换验证（currentProfileId 保持 int 类型）
            with patch.object(mgr, "is_running", return_value=True), \
                 patch.object(mgr, "is_gui_running", return_value=False), \
                 patch.object(mgr, "is_reachable", return_value=False), \
                 patch.object(mgr, "stop_app", return_value={"stopped": True}), \
                 patch.object(mgr, "start_app", return_value={"started": True, "ready": True}):
                r_fc = pm.switch_sub("FSCloud")
                self.assertTrue(r_fc["ok"])
                sp_raw = json.loads((fc_dir / "shared_preferences.json").read_text(encoding="utf-8"))
                inner_obj = json.loads(sp_raw["flutter.config"])
                self.assertEqual(inner_obj["currentProfileId"], 1002)
                self.assertIsInstance(inner_obj["currentProfileId"], int)

    def test_enable_controller_null_patch_and_mutual_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, cv_dir, fc_dir = _build_fixture_env(Path(tmp))
            mgr = AppManager(cfg)

            # 当 Clash Verge 正在运行而 FlClash 未运行时：enable_flclash 修复 patchClashConfig=null 且绝不强行双开 FlClash
            with patch.object(mgr, "is_running", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "is_reachable", side_effect=lambda k: k == "clash-verge"), \
                 patch.object(mgr, "start_app") as mock_start:
                r_fc = enable_flclash(cfg, mgr, secret="new_fc_sec", port=9091)
                self.assertTrue(r_fc["ok"])
                self.assertTrue(r_fc["deferred_until_start"])
                mock_start.assert_not_called()
                sp_data = json.loads((fc_dir / "shared_preferences.json").read_text(encoding="utf-8"))
                patch_cfg = json.loads(sp_data["flutter.config"])["patchClashConfig"]
                self.assertEqual(patch_cfg["external-controller"], "127.0.0.1:9091")
                self.assertEqual(patch_cfg["secret"], "new_fc_sec")

            # enable_clash_verge 支持自定义端口写入且保留真实 secret
            with patch.object(mgr, "is_running", return_value=False), \
                 patch.object(mgr, "is_reachable", return_value=False):
                r_cv = enable_clash_verge(cfg, mgr, port=9098)
                self.assertTrue(r_cv["ok"])
                self.assertEqual(r_cv["secret"], "cv_real_secret_token")
                self.assertIn("enable_external_controller: true", (cv_dir / "verge.yaml").read_text(encoding="utf-8"))
                self.assertIn("external-controller: 127.0.0.1:9098", (cv_dir / "config.yaml").read_text(encoding="utf-8"))

    def test_service_best_node_switch_verify_and_mcp_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _build_fixture_env(Path(tmp))
            cfg_file = Path(tmp) / "config.json"
            cfg.save(cfg_file)
            svc = ProxyService(cfg, cfg_file)

            fake_ctrl = MagicMock()
            fake_ctrl.get_proxies.return_value = {
                "快雷GO": {
                    "type": "Selector",
                    "now": "🇭🇰 香港 01",
                    "all": ["剩余流量：500GB", "DIRECT", "🇭🇰 香港 01", "🇯🇵 日本 01", "🇯🇵 日本 02"],
                },
                "Auto": {
                    "type": "URLTest",
                    "now": "🇭🇰 香港 01",
                    "all": ["🇭🇰 香港 01", "🇯🇵 日本 01"],
                },
                "GLOBAL": {
                    "type": "Selector",
                    "now": "DIRECT",
                    "all": ["快雷GO", "Auto", "🇭🇰 香港 01", "🇯🇵 日本 01", "🇯🇵 日本 02"],
                },
                "🇭🇰 香港 01": {"type": "Trojan"},
                "🇯🇵 日本 01": {"type": "Trojan"},
                "🇯🇵 日本 02": {"type": "Trojan"},
            }
            fake_ctrl.resolve_main_group.side_effect = lambda _dg, explicit_group=None, proxies=None: (
                explicit_group or "快雷GO"
            )
            fake_ctrl.filter_selectable_nodes.return_value = ["🇯🇵 日本 01", "🇯🇵 日本 02"]
            fake_ctrl.test_nodes_concurrent.return_value = [
                {"node": "🇯🇵 日本 01", "delay": 180, "ok": True},
                {"node": "🇯🇵 日本 02", "delay": 65, "ok": True},
            ]
            fake_ctrl.select_proxy.return_value = True
            fake_ctrl.current_node.return_value = "🇯🇵 日本 02"
            fake_ctrl.resolve_effective_node.return_value = ("🇯🇵 日本 02", ["快雷GO", "🇯🇵 日本 02"])
            fake_ctrl.full_status.return_value = {
                "version": {"version": "v1.19.0"},
                "mode": "rule",
                "tun_enabled": False,
                "mixed_port": 7897,
                "http_port": 0,
                "socks_port": 0,
                "allow_lan": False,
                "proxy_url": "http://127.0.0.1:7897",
                "proxy_env": {"HTTP_PROXY": "http://127.0.0.1:7897"},
                "main_group": "快雷GO",
                "current_node": "🇯🇵 日本 02",
                "effective_node": "🇯🇵 日本 02",
                "node_chain": ["快雷GO", "🇯🇵 日本 02"],
                "groups": [],
            }

            with patch.object(svc.apps, "require_active_controller", return_value=("clash-verge", fake_ctrl)):
                # 1. 一键智能择优切到最低延迟日本节点（65ms 的 日本 02）
                best = svc.select_best_node(region="日本", url="https://api.openai.com")
                self.assertTrue(best["ok"])
                self.assertEqual(best["selected"], "🇯🇵 日本 02")
                self.assertEqual(best["delay_ms"], 65)
                self.assertTrue(best["connections_closed"])
                fake_ctrl.select_proxy.assert_called_with("快雷GO", "🇯🇵 日本 02", close_connections=True)

                # 2. URLTest 组禁止手动切换节点（Service / MCP / CLI 一致拦截）
                bad_group = svc.switch_node("🇯🇵 日本 01", group="Auto")
                self.assertFalse(bad_group["ok"])
                self.assertIn("URLTest", bad_group["error"])

                # 3. 模糊匹配节点名：唯一命中成功，歧义返回候选
                ok_fuzzy = svc.switch_node("香港")
                self.assertTrue(ok_fuzzy["ok"])
                self.assertEqual(ok_fuzzy["node"], "🇭🇰 香港 01")

                amb_fuzzy = svc.switch_node("日本")
                self.assertFalse(amb_fuzzy["ok"])
                self.assertEqual(amb_fuzzy["candidates"], ["🇯🇵 日本 01", "🇯🇵 日本 02"])

                # 4. 端到端连通性与出口 IP 解析验证
                mock_resp_target = MagicMock(status_code=204, text="")
                mock_resp_trace = MagicMock(status_code=200, text="ip=203.0.113.88\nloc=JP\ncolo=NRT\n")
                with patch("requests.Session.get", side_effect=[mock_resp_target, mock_resp_trace]):
                    ver = svc.verify_connectivity("https://www.gstatic.com/generate_204")
                    self.assertTrue(ver["ok"])
                    self.assertEqual(ver["via_proxy"], "http://127.0.0.1:7897")
                    self.assertEqual(ver["exit_ip"], "203.0.113.88")
                    self.assertEqual(ver["exit_country"], "JP")
                    self.assertEqual(ver["exit_colo"], "NRT")

            # 5. 验证 detect 输出中绝不包含任何明文 secret
            with patch("src.service.probe_environment", return_value=[]), \
                 patch("src.service.auto_discover", return_value={
                     "apps": {"clash-verge": {"secret": "raw_discovered_secret_999"}},
                     "subscriptions": {},
                 }):
                det = svc.detect()
                det_json = json.dumps(det, ensure_ascii=False)
                self.assertNotIn("cv_real_secret_token", det_json)
                self.assertNotIn("fc_secret_token", det_json)
                self.assertNotIn("raw_discovered_secret_999", det_json)

            # 6. 验证 MCP Server 工具封装正常返回合法 JSON
            import src.mcp_server as mcp_mod

            with patch.object(mcp_mod, "ProxyService", return_value=svc), \
                 patch.object(svc.apps, "require_active_controller", return_value=("clash-verge", fake_ctrl)):
                st_out = json.loads(mcp_mod.proxy_status())
                self.assertTrue(st_out["ok"])
                self.assertEqual(st_out["proxy_url"], "http://127.0.0.1:7897")
                best_out = json.loads(mcp_mod.select_best_node(region="JP", dry_run=True))
                self.assertTrue(best_out["ok"])
                self.assertTrue(best_out["dry_run"])

    def test_init_config_keeps_live_subs_dynamic_and_prunes_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, cv_dir, fc_dir = _build_fixture_env(Path(tmp))
            cfg.subscriptions["手动本地订阅"] = {
                "app": "clash-verge",
                "config_path": str(Path(tmp) / "custom.yaml"),
            }
            cfg_file = Path(tmp) / "config.json"
            cfg.save(cfg_file)
            svc = ProxyService(cfg, cfg_file)

            fake_discovered = {
                "apps": {
                    "clash-verge": {"config_dir": str(cv_dir)},
                    "flclash": {"config_dir": str(fc_dir)},
                },
                "subscriptions": {
                    "快雷GO": {"app": "clash-verge", "profile": "uid_kuailei"},
                    "CuteCloud": {"app": "flclash", "profile": "1001"},
                    "新增实时订阅": {"app": "flclash", "profile": "2002"},
                },
                "default_group": "PROXY",
            }
            with patch("src.service.auto_discover", return_value=fake_discovered):
                res = svc.init_config()

            self.assertTrue(res["ok"])
            self.assertEqual(res["live_subscriptions_count"], 3)
            self.assertIn("已删旧套餐", res["pruned_subscriptions"])
            saved_subs = res["config"]["subscriptions"]
            # 已删除的僵尸记录被移除
            self.assertNotIn("已删旧套餐", saved_subs)
            # 手动 config_path 订阅被保留
            self.assertIn("手动本地订阅", saved_subs)
            # 新发现的客户端实时订阅不再固化写入 config.json
            self.assertNotIn("新增实时订阅", saved_subs)


if __name__ == "__main__":
    unittest.main()
