from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import src.watchdog as wd
from src.config import Config
from src.controller import ControllerUnreachable, MihomoController
from src.watchdog import ProxyWatchdog, SingleInstanceLock, read_watchdog_state


def _make_config() -> Config:
    return Config({
        "apps": {
            "clash-verge": {
                "name": "Clash Verge",
                "controller": "http://127.0.0.1:9097",
                "secret": "watchdog_test_secret",
                "process_name": "clash-verge",
            },
        },
        "subscriptions": {
            "快雷GO": {"app": "clash-verge", "profile": "uid_main"},
            "FSCloud": {"app": "clash-verge", "profile": "uid_backup"},
        },
        "default_group": "PROXY",
        "watchdog": {
            "fail_threshold": 3,
            "cooldown_sec": 180,
            "enable_sub_sync": False,
            "sync_all_on_recovery": False,
        },
    })


def _make_controller(*, node_ok: bool = False, direct_ok: bool = True) -> MagicMock:
    ctrl = MagicMock()
    ctrl.get_version.return_value = {"version": "v1.19.0", "meta": True}
    ctrl.get_configs.return_value = {
        "mode": "global",
        "tun": {"enable": True},
    }
    ctrl.get_proxies.return_value = {
        "GLOBAL": {"type": "Selector", "now": "PROXY", "all": ["PROXY"]},
        "PROXY": {
            "type": "Selector",
            "now": "🇯🇵 JP-DEAD",
            "all": ["🇯🇵 JP-DEAD", "🇯🇵 JP-02", "🇺🇸 US-01"],
        },
        "🇯🇵 JP-DEAD": {"type": "Trojan"},
        "🇯🇵 JP-02": {"type": "Trojan"},
        "🇺🇸 US-01": {"type": "Trojan"},
    }
    ctrl.resolve_main_group.return_value = "PROXY"
    ctrl.resolve_effective_node.return_value = ("🇯🇵 JP-DEAD", ["GLOBAL", "PROXY", "🇯🇵 JP-DEAD"])

    def test_delay(
        name: str,
        *,
        url: str,
        timeout: int,
        http_timeout: float | None = None,
    ) -> dict[str, Any]:
        if name == "DIRECT":
            return {
                "node": name,
                "delay": 35 if direct_ok else None,
                "ok": direct_ok,
            }
        return {
            "node": name,
            "delay": 88 if node_ok else None,
            "ok": node_ok,
        }

    ctrl.test_delay.side_effect = test_delay
    return ctrl


def _make_service(config: Config, ctrl: MagicMock) -> MagicMock:
    service = MagicMock()
    service.cfg = config
    service.apps.is_running.side_effect = lambda key: key == "clash-verge"
    service.apps.get_active_app.return_value = "clash-verge"
    service.apps.controller_for.return_value = ctrl
    service.profiles.active_subscription_name.return_value = "快雷GO"
    service.profiles.list_subs.return_value = []
    service.sync_sub.return_value = {"ok": False, "error": "no remote url in fixture"}
    return service


def _make_cross_app_config() -> Config:
    data = _make_config().to_dict()
    data["apps"]["flclash"] = {
        "name": "FlClash",
        "controller": "http://127.0.0.1:9090",
        "process_name": "FlClash",
    }
    data["subscriptions"]["CloudFisher"] = {
        "app": "flclash",
        "profile": "uid_flclash",
    }
    return Config(data)


class TestProxyWatchdog(unittest.TestCase):
    def _watchdog(
        self,
        tmp: str,
        service: MagicMock,
        *,
        idle_sec: float | None = 600.0,
    ) -> ProxyWatchdog:
        watchdog = ProxyWatchdog(
            service=service,
            data_dir=Path(tmp),
            sleep=lambda _seconds: None,
            get_idle_seconds=lambda: idle_sec,
        )
        self.addCleanup(watchdog.close)
        return watchdog

    def test_scenario1_healthy_node_does_not_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=True)
            service = _make_service(_make_config(), ctrl)
            watchdog = self._watchdog(tmp, service)

            result = watchdog.run_once()

            self.assertEqual(result["action"], "healthy")
            self.assertEqual(result["health_state"], "healthy")
            self.assertEqual(result["consecutive_failures"], 0)
            service.select_best_node.assert_not_called()
            service.switch_sub.assert_not_called()
            ctrl.set_tun.assert_not_called()
            ctrl.set_mode.assert_not_called()

    def test_scenario2_isp_offline_never_changes_proxy_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=False)
            service = _make_service(_make_config(), ctrl)
            watchdog = self._watchdog(tmp, service)

            first = watchdog.run_once()
            second = watchdog.run_once()
            third = watchdog.run_once()

            self.assertEqual(first["health_state"], "degraded")
            self.assertEqual(second["health_state"], "degraded")
            self.assertEqual(third["health_state"], "isp_offline")
            self.assertEqual(third["action"], "isp_offline")
            service.select_best_node.assert_not_called()
            service.switch_sub.assert_not_called()
            service.apps.stop_all.assert_not_called()
            ctrl.set_tun.assert_not_called()
            ctrl.set_mode.assert_not_called()

    def test_scenario3_stage1_recovers_same_region_and_closes_connections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            service = _make_service(_make_config(), ctrl)
            service.select_best_node.return_value = {
                "ok": True,
                "selected": "🇯🇵 JP-02",
                "delay_ms": 66,
            }
            watchdog = self._watchdog(tmp, service)

            watchdog.run_once()
            watchdog.run_once()
            result = watchdog.run_once()

            self.assertEqual(result["action"], "stage1_recovered")
            self.assertEqual(result["health_state"], "healthy")
            self.assertEqual(result["node"], "🇯🇵 JP-02")
            service.select_best_node.assert_called_once()
            kwargs = service.select_best_node.call_args.kwargs
            self.assertEqual(kwargs["region"], "JP")
            self.assertEqual(kwargs["group"], "GLOBAL")
            self.assertTrue(kwargs["close_connections"])
            ctrl.close_all_connections.assert_called()
            service.switch_sub.assert_not_called()
            state = read_watchdog_state(tmp)
            self.assertEqual(state["recent_events"][-1]["action"], "stage1_node_recovered")

    def test_scenario4_stage2_switches_to_backup_subscription(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            service = _make_service(_make_config(), ctrl)
            service.select_best_node.side_effect = [
                {"ok": False, "error": "同地区无可用节点"},
                {"ok": False, "error": "当前套餐全组不可用"},
                {"ok": True, "selected": "🇺🇸 US-01", "delay_ms": 120},
            ]
            service.profiles.list_subs.return_value = [
                {"name": "快雷GO", "app": "clash-verge", "exists": True, "active": True},
                {"name": "FSCloud", "app": "clash-verge", "exists": True, "active": False},
            ]
            service.switch_sub.return_value = {"ok": True, "subscription": "FSCloud"}
            watchdog = self._watchdog(tmp, service)

            for _ in range(2):
                watchdog.run_once()
            result = watchdog.run_once()

            self.assertEqual(result["action"], "stage2_recovered")
            self.assertEqual(result["subscription"], "FSCloud")
            self.assertEqual(result["health_state"], "healthy")
            service.switch_sub.assert_called_once_with("FSCloud")
            service.set_mode.assert_called_once_with("global", app="clash-verge")
            service.set_tun.assert_called_once_with(True, app="clash-verge")
            self.assertEqual(service.select_best_node.call_count, 3)
            self.assertGreater(watchdog._cooldown_until, time.time())

    def test_scenario5_stage3_escape_hatch_does_not_reopen_global_tun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            service = _make_service(_make_config(), ctrl)
            service.select_best_node.return_value = {"ok": False, "error": "全部节点不可用"}
            service.profiles.list_subs.return_value = [
                {"name": "FSCloud", "app": "clash-verge", "exists": True, "active": False},
            ]
            service.switch_sub.return_value = {"ok": False, "error": "备用套餐也不可用"}
            watchdog = self._watchdog(tmp, service)

            for _ in range(2):
                watchdog.run_once()
            result = watchdog.run_once()

            self.assertEqual(result["action"], "stage3_escape_hatch")
            self.assertEqual(result["health_state"], "emergency")
            self.assertTrue(result["in_emergency_mode"])
            ctrl.set_mode.assert_called_once_with("rule", close_connections=False)
            ctrl.set_tun.assert_called_once_with(False)
            ctrl.close_all_connections.assert_called()

            # 冷却期内下一轮只允许等待，绝不能立刻盲目重开 Global+TUN。
            next_round = watchdog.run_once()
            self.assertEqual(next_round["action"], "emergency_cooldown")
            ctrl.set_mode.assert_called_once()
            ctrl.set_tun.assert_called_once()
            state = read_watchdog_state(tmp)
            self.assertTrue(state["in_emergency_mode"])
            self.assertEqual(state["health_state"], "emergency")

    def test_scenario5_kernel_deadlock_stops_all_and_reports_permission_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=False)
            ctrl.get_version.side_effect = ControllerUnreachable("内核卡死")
            service = _make_service(_make_config(), ctrl)
            service.apps.stop_all.return_value = {
                "ok": False,
                "actions": [{"app": "clash-verge", "permission_denied": True}],
                "error": "拒绝访问",
            }
            watchdog = self._watchdog(tmp, service)
            with patch.object(watchdog, "_direct_domestic_online", return_value=False):
                watchdog.run_once()
                watchdog.run_once()
                result = watchdog.run_once()

            self.assertEqual(result["action"], "stage3_escape_hatch")
            self.assertEqual(result["reason"], "kernel_deadlock")
            self.assertTrue(result["permission_denied"])
            service.apps.stop_all.assert_called_once_with(clean_system_proxy=True)
            self.assertTrue(read_watchdog_state(tmp)["permission_denied"])

    def test_scenario6_single_instance_lock_rejects_duplicate_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "watchdog.lock"
            first = SingleInstanceLock(lock_path)
            second = SingleInstanceLock(lock_path)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()

    def test_scenario6_set_tun_merges_lifeboat_cidrs_without_losing_fields(self) -> None:
        ctrl = MihomoController("http://127.0.0.1:9090", "sec")
        calls: list[tuple[str, str, Any]] = []
        original_tun = {
            "enable": False,
            "stack": "system",
            "route-exclude-address": ["10.0.0.0/8", "100.64.0.0/10"],
            "inet4-route-exclude-address": ["192.168.0.0/16"],
        }

        def fake_request(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path, kwargs.get("json_body")))
            if method == "GET" and path == "/configs":
                return {"tun": original_tun}
            return None

        try:
            with patch.object(ctrl, "_request", side_effect=fake_request):
                ctrl.set_tun(
                    True,
                    exclude_cidrs=["100.64.0.0/10", "172.16.0.0/12"],
                )
            patch_call = next(call for call in calls if call[0] == "PATCH")
            tun = patch_call[2]["tun"]
            self.assertEqual(tun["stack"], "system")
            self.assertEqual(
                tun["route-exclude-address"],
                ["10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12"],
            )
            self.assertEqual(
                tun["inet4-route-exclude-address"],
                ["192.168.0.0/16", "100.64.0.0/10", "172.16.0.0/12"],
            )
            self.assertNotIn("exclude-package", tun)
        finally:
            ctrl.close()

    def test_emergency_recovers_other_node_before_global_and_tun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config()
            config.watchdog["restore_global_after_emergency"] = True
            ctrl = _make_controller(node_ok=False)
            ctrl.get_configs.return_value = {"mode": "rule", "tun": {"enable": False}}
            service = _make_service(config, ctrl)
            service.select_best_node.return_value = {
                "ok": True,
                "selected": "🇯🇵 JP-02",
                "delay_ms": 120,
            }
            watchdog = self._watchdog(tmp, service)
            watchdog._in_emergency = True
            watchdog._pre_emergency_mode = "global"
            watchdog._pre_emergency_tun = True
            watchdog._cooldown_until = 0.0
            events: list[tuple[Any, ...]] = []
            ctrl.select_proxy.side_effect = (
                lambda group, node, *, close_connections=True: events.append(
                    ("select", group, node, close_connections)
                )
            )
            ctrl.set_mode.side_effect = lambda mode, **kwargs: events.append(("mode", mode))
            ctrl.set_tun.side_effect = lambda enable, **kwargs: events.append(("tun", enable))
            ctrl.close_all_connections.side_effect = lambda: events.append(("close_all",))

            first = watchdog._run_emergency_check()
            second = watchdog._run_emergency_check()

            self.assertEqual(first["action"], "emergency_probing")
            self.assertEqual(first["recovery_streak"], 1)
            self.assertEqual(second["action"], "emergency_recovered")
            self.assertEqual(second["node"], "🇯🇵 JP-02")
            self.assertEqual(service.select_best_node.call_count, 2)
            for call in service.select_best_node.call_args_list:
                self.assertEqual(call.kwargs["group"], "PROXY")
                self.assertEqual(call.kwargs["timeout"], 3500)
                self.assertTrue(call.kwargs["dry_run"])
            global_select = events.index(("select", "GLOBAL", "🇯🇵 JP-02", False))
            restore_mode = events.index(("mode", "global"))
            restore_tun = events.index(("tun", True))
            close_all = events.index(("close_all",))
            self.assertLess(global_select, restore_mode)
            self.assertLess(restore_mode, restore_tun)
            self.assertLess(restore_tun, close_all)

    def test_stage2_cross_app_failure_uses_new_controller_for_stage3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_ctrl = _make_controller(node_ok=False)
            new_ctrl = _make_controller(node_ok=False)
            service = _make_service(_make_cross_app_config(), old_ctrl)
            service.apps.get_active_app.return_value = "flclash"
            service.apps.controller_for.side_effect = (
                lambda key, timeout: new_ctrl if key == "flclash" else old_ctrl
            )
            service.select_best_node.side_effect = [
                {"ok": False},
                {"ok": False},
                {"ok": False},
            ]
            service.profiles.list_subs.return_value = [
                {"name": "CloudFisher", "app": "flclash", "exists": True, "active": False},
            ]
            service.switch_sub.return_value = {"ok": True}
            watchdog = self._watchdog(tmp, service)

            with patch.object(wd, "cleanup_dead_local_system_proxy"):
                result = watchdog._escalate(
                    "clash-verge", old_ctrl, "global", True, "PROXY", "🇯🇵 JP-DEAD"
                )

            self.assertEqual(result["action"], "stage3_escape_hatch")
            old_ctrl.close.assert_called_once()
            old_ctrl.set_mode.assert_not_called()
            new_ctrl.set_mode.assert_called_once_with("rule", close_connections=False)
            new_ctrl.set_tun.assert_called_once_with(False)
            new_ctrl.close.assert_called_once()
            service.apps.controller_for.assert_called_with("flclash", timeout=5.0)

    def test_stage2_keeps_recovered_subscription_when_tun_permission_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False)
            service = _make_service(_make_cross_app_config(), ctrl)
            service.profiles.list_subs.return_value = [
                {"name": "CloudFisher", "app": "flclash", "exists": True, "active": False},
            ]
            service.switch_sub.return_value = {"ok": True}
            service.select_best_node.return_value = {
                "ok": True,
                "selected": "🇺🇸 US-01",
                "delay_ms": 100,
            }
            service.set_tun.side_effect = PermissionError(5, "拒绝访问")
            watchdog = self._watchdog(tmp, service)

            result = watchdog._stage2_failover("clash-verge", "rule", True)

            self.assertEqual(result["action"], "stage2_recovered")
            self.assertEqual(result["subscription"], "CloudFisher")
            self.assertEqual(result["health_state"], "healthy")
            service.set_mode.assert_called_once_with("rule", app="flclash")
            service.set_tun.assert_called_once_with(True, app="flclash")
            service.select_best_node.assert_called_once()

    def test_stale_pid_reuse_is_corrected_and_never_killed(self) -> None:
        for lock_held, is_python in ((False, True), (True, False)):
            with self.subTest(lock_held=lock_held, is_python=is_python):
                with tempfile.TemporaryDirectory() as tmp:
                    state = wd._default_state()
                    state.update({"running": True, "pid": 9999})
                    wd._write_watchdog_state(Path(tmp), state)
                    with patch.object(wd, "_is_lock_held", return_value=lock_held), \
                         patch.object(wd, "_pid_alive", return_value=True), \
                         patch.object(wd, "_is_python_process", return_value=is_python), \
                         patch.object(wd.subprocess, "run") as run:
                        corrected = read_watchdog_state(tmp)
                        result = wd.stop_watchdog(tmp, grace=0)

                    self.assertFalse(corrected["running"])
                    self.assertTrue(corrected["stale"])
                    self.assertTrue(result["already_stopped"])
                    run.assert_not_called()

    def test_stop_rechecks_python_identity_before_force_kill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = wd._default_state()
            state.update({"running": True, "pid": 9999})
            wd._write_watchdog_state(Path(tmp), state)
            with patch.object(wd.os, "name", "nt"), \
                 patch.object(wd, "_is_lock_held", return_value=True), \
                 patch.object(wd, "_pid_alive", return_value=True), \
                 patch.object(
                     wd, "_is_python_process", side_effect=[True, False, False]
                 ), \
                 patch.object(wd.subprocess, "run") as run:
                result = wd.stop_watchdog(tmp, grace=0)

            self.assertTrue(result["ok"])
            self.assertFalse(result["forced"])
            run.assert_not_called()

    def test_start_watchdog_falls_back_after_breakaway_access_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = ["python.exe", "cli.py", "watchdog", "run"]
            with patch.object(wd.os, "name", "nt"), \
                 patch.object(wd, "_cli_launch_command", return_value=command), \
                 patch.object(wd, "_launch_watchdog_wmi", return_value=(False, RuntimeError("WMI failed"))), \
                 patch.object(wd, "_is_lock_held", return_value=True), \
                 patch.object(
                     wd,
                     "read_watchdog_state",
                     side_effect=[{"running": False}, {"running": True, "pid": 4321}],
                 ), \
                 patch.object(wd.subprocess, "Popen") as popen:
                popen.side_effect = [PermissionError(5, "拒绝访问"), MagicMock(pid=4321)]
                result = wd.start_watchdog(tmp)

            self.assertTrue(result["ok"])
            self.assertEqual(result["pid"], 4321)
            self.assertEqual(popen.call_count, 2)
            flags = [call.kwargs["creationflags"] for call in popen.call_args_list]
            self.assertEqual(
                flags,
                [0x08000000 | 0x00000200 | 0x01000000, 0x08000000 | 0x00000200],
            )
            self.assertTrue(all(not value & 0x00000008 for value in flags))

    def test_schtasks_gbk_error_is_decoded_without_text_mode(self) -> None:
        completed = MagicMock(
            returncode=1,
            stderr=b"\xb4\xed\xce\xf3: \xbe\xdc\xbe\xf8\xb7\xc3\xce\xca",
            stdout=b"",
        )
        with patch.object(wd.os, "name", "nt"), \
             patch.object(wd, "_is_admin", return_value=False), \
             patch.object(wd.subprocess, "run", return_value=completed) as run:
            result = wd.install_watchdog_autostart()

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "错误: 拒绝访问")
        self.assertNotIn("text", run.call_args.kwargs)

    def test_ipv6_exclude_never_enters_inet4_field(self) -> None:
        tun = {
            "route-exclude-address": ["10.0.0.0/8"],
            "inet4-route-exclude-address": ["192.168.0.0/16"],
        }
        MihomoController._merge_route_excludes(
            tun, ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
        )

        self.assertEqual(
            tun["route-exclude-address"],
            ["10.0.0.0/8", "100.64.0.0/10", "fd7a:115c:a1e0::/48"],
        )
        self.assertEqual(
            tun["inet4-route-exclude-address"],
            ["192.168.0.0/16", "100.64.0.0/10"],
        )
        disabled_inet4: dict[str, Any] = {"inet4-route-exclude-address": []}
        MihomoController._merge_route_excludes(
            disabled_inet4, ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
        )
        self.assertEqual(disabled_inet4["inet4-route-exclude-address"], [])

    def test_run_watchdog_check_coexists_with_background_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = SingleInstanceLock(Path(tmp) / wd.LOCK_FILENAME)
            self.assertTrue(lock.acquire())
            try:
                state = wd._default_state()
                state.update({
                    "running": True,
                    "pid": 9999,
                    "started_at": "2026-01-02T03:04:05+00:00",
                })
                wd._write_watchdog_state(Path(tmp), state)
                ctrl = _make_controller(node_ok=True)
                service = _make_service(_make_config(), ctrl)
                with patch.object(wd, "_pid_alive", return_value=True), \
                     patch.object(wd, "_is_python_process", return_value=True):
                    watchdog = self._watchdog(tmp, service)
                    with patch.object(wd, "ProxyWatchdog", return_value=watchdog), \
                         patch.object(
                             watchdog,
                             "_check_normal",
                             return_value={"ok": True, "action": "healthy"},
                         ):
                        result = wd.run_watchdog_check(tmp)

                self.assertTrue(result["ok"])
                saved = json.loads(
                    (Path(tmp) / wd.STATE_FILENAME).read_text(encoding="utf-8")
                )
                self.assertTrue(saved["running"])
                self.assertEqual(saved["pid"], 9999)
                self.assertEqual(saved["started_at"], "2026-01-02T03:04:05+00:00")
            finally:
                lock.release()

    def test_test_delay_timeout_override_does_not_clamp_default(self) -> None:
        ctrl = MihomoController("http://127.0.0.1:9090", "sec")
        try:
            with patch.object(ctrl, "_request", return_value={"delay": 20}) as request:
                ctrl.test_delay("node", timeout=8000)
                self.assertEqual(request.call_args.kwargs["timeout"], 11.0)
                ctrl.test_delay("node", timeout=3500, http_timeout=5.0)
                self.assertEqual(request.call_args.kwargs["timeout"], 5.0)
        finally:
            ctrl.close()

    def test_user_active_skips_auto_failover_and_idle_takes_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            service = _make_service(_make_config(), ctrl)
            # 模拟用户 15 秒前还在操作键鼠（< 默认 180 秒）：绝不自动切节点或切套餐
            watchdog = self._watchdog(tmp, service, idle_sec=15.0)
            watchdog.run_once()
            watchdog.run_once()
            skipped = watchdog.run_once()

            self.assertEqual(skipped["action"], "user_active_skip")
            self.assertEqual(skipped["idle_sec"], 15.0)
            self.assertEqual(skipped["required_idle_sec"], 180)
            service.select_best_node.assert_not_called()
            service.sync_sub.assert_not_called()
            service.switch_sub.assert_not_called()

            # 主动调用 ignore_idle=True（如 MCP run_watchdog_check）则立即执行自愈
            service.select_best_node.return_value = {"ok": True, "selected": "🇯🇵 JP-02", "delay_ms": 55}
            forced = watchdog.run_once(ignore_idle=True)
            self.assertEqual(forced["action"], "stage1_recovered")
            self.assertEqual(forced["node"], "🇯🇵 JP-02")

    def test_stage1_5_sync_subscription_recovers_and_respects_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            cfg = _make_config()
            cfg.watchdog["enable_sub_sync"] = True
            service = _make_service(cfg, ctrl)
            # Stage 1 同地区/全组均超时，Stage 1.5 同步订阅后测出新活节点
            service.select_best_node.side_effect = [
                {"ok": False, "error": "同地区超时"},
                {"ok": False, "error": "全组超时"},
                {"ok": True, "selected": "🇸🇬 SG-NEW-01", "delay_ms": 48},
            ]
            service.sync_sub.return_value = {
                "ok": True,
                "subscription": "快雷GO",
                "proxy_count": 20,
                "reloaded": True,
            }
            watchdog = self._watchdog(tmp, service)
            watchdog.run_once()
            watchdog.run_once()
            res = watchdog.run_once()

            self.assertEqual(res["action"], "stage1_5_recovered")
            self.assertEqual(res["node"], "🇸🇬 SG-NEW-01")
            service.sync_sub.assert_called_once_with("快雷GO", via="direct", reload_client=True)
            ctrl.select_proxy.assert_called_with("GLOBAL", "🇸🇬 SG-NEW-01", close_connections=False)
            service.set_mode.assert_called_once_with("global", app="clash-verge")
            service.switch_sub.assert_not_called()

            # 10 分钟同步冷却期内再次全挂时，不再重复调用 sync_sub
            service.select_best_node.side_effect = None
            service.select_best_node.return_value = {"ok": False, "error": "仍超时"}
            service.sync_sub.reset_mock()
            watchdog.run_once()
            watchdog.run_once()
            watchdog.run_once()
            service.sync_sub.assert_not_called()

    def test_profile_manager_sync_sub_flclash_cv_and_rejects_html(self) -> None:
        import sqlite3
        from src.app_manager import AppManager
        from src.profile_manager import ProfileError, ProfileManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fc_dir = root / "flclash"
            (fc_dir / "profiles").mkdir(parents=True)
            db = fc_dir / "database.sqlite"
            con = sqlite3.connect(str(db))
            try:
                con.execute('CREATE TABLE profiles (id INTEGER PRIMARY KEY, label TEXT, url TEXT, "order" INTEGER)')
                con.execute('INSERT INTO profiles VALUES (1001, "CuteCloud", "https://sub.example/fc", 1)')
                con.commit()
            finally:
                con.close()
            yaml_file = fc_dir / "profiles" / "1001.yaml"
            yaml_file.write_text("proxies:\n  - name: OLD\n    type: ss\n", encoding="utf-8")

            cfg = Config({
                "apps": {
                    "flclash": {
                        "name": "FlClash",
                        "controller": "http://127.0.0.1:9090",
                        "process_name": "FlClash",
                        "config_dir": str(fc_dir),
                    }
                },
                "subscriptions": {"CuteCloud": {"app": "flclash", "profile": "1001"}},
            })
            mgr = AppManager(cfg)
            pm = ProfileManager(cfg, mgr)

            # 1. 机场返回 502 HTML 页面时严禁覆盖本地配置
            bad_resp = MagicMock(status_code=200, content=b"<!DOCTYPE html><html>502 Bad Gateway</html>")
            with patch.object(mgr, "is_running", return_value=False), \
                 patch("requests.Session.get", return_value=bad_resp):
                with self.assertRaises(ProfileError):
                    pm.sync_sub("CuteCloud", via="direct", reload_client=False)
            self.assertIn("OLD", yaml_file.read_text(encoding="utf-8"))

            # 2. 返回合法 Clash YAML 时原子覆盖并保留 .bak 备份
            good_yaml = b"proxies:\n  - name: NEW-SG-01\n    type: trojan\n  - name: NEW-JP-01\n    type: trojan\n"
            good_resp = MagicMock(status_code=200, content=good_yaml)
            with patch.object(mgr, "is_running", return_value=False), \
                 patch("requests.Session.get", return_value=good_resp):
                res = pm.sync_sub("CuteCloud", via="direct", reload_client=False)
            self.assertTrue(res["ok"])
            self.assertEqual(res["proxy_count"], 2)
            self.assertEqual(res["via"], "direct")
            self.assertIn("NEW-SG-01", yaml_file.read_text(encoding="utf-8"))
            self.assertTrue(yaml_file.with_name("1001.yaml.bak").exists())

    def test_install_watchdog_autostart_also_starts_daemon(self) -> None:
        from src.watchdog import _build_watchdog_task_xml, install_watchdog_autostart

        captured_xml: list[str] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            xml_idx = cmd.index("/XML") + 1
            captured_xml.append(Path(cmd[xml_idx]).read_text(encoding="utf-16"))
            return MagicMock(returncode=0, stdout=b"SUCCESS", stderr=b"")

        with patch("src.watchdog.os.name", "nt"), \
             patch("src.watchdog._is_admin", return_value=True), \
             patch("src.watchdog.subprocess.run", side_effect=fake_run), \
             patch("src.watchdog.start_watchdog", return_value={"ok": True, "started": True, "pid": 4321}) as mock_start:
            res = install_watchdog_autostart()
            self.assertTrue(res["ok"])
            self.assertTrue(res["installed"])
            self.assertTrue(res["running"])
            self.assertEqual(res["pid"], 4321)
            self.assertEqual(res["execution_time_limit"], "PT0S")
            mock_start.assert_called_once()

        self.assertEqual(len(captured_xml), 1)
        xml_text = captured_xml[0]
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", xml_text)
        self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", xml_text)
        self.assertIn("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", xml_text)
        self.assertIn("<RunLevel>HighestAvailable</RunLevel>", xml_text)
        self.assertIn("<RestartOnFailure>", xml_text)

        normal_xml = _build_watchdog_task_xml(
            [r"C:\Program Files\Python & Tools\pythonw.exe", r"D:\repo\src\cli.py", "watchdog", "run"],
            Path(r"D:\repo"),
            highest=False,
        )
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", normal_xml)
        self.assertIn("Python &amp; Tools", normal_xml)

    def test_check_normal_routes_get_configs_unreachable_to_controller_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=True)
            ctrl.get_configs.side_effect = ControllerUnreachable("连接 http://127.0.0.1:9090 超时")
            service = _make_service(_make_config(), ctrl)
            watchdog = self._watchdog(tmp, service)
            res = watchdog.run_once()
            self.assertEqual(res["action"], "controller_degraded")
            self.assertEqual(res["health_state"], "degraded")
            self.assertEqual(watchdog._controller_failures, 1)

    def test_post_recovery_syncs_all_subscriptions_without_restarting_client(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = _make_controller(node_ok=False, direct_ok=True)
            cfg = _make_config()
            cfg.watchdog["sync_all_on_recovery"] = True
            service = _make_service(cfg, ctrl)
            service.select_best_node.return_value = {"ok": True, "selected": "🇯🇵 JP-02", "delay_ms": 62}
            service.profiles.list_subs.return_value = [
                {"name": "快雷GO", "app": "clash-verge", "exists": True, "active": True},
                {"name": "FSCloud", "app": "flclash", "exists": True, "active": False},
                {"name": "本地自建", "app": "clash-verge", "exists": True, "active": False},
                {"name": "已删订阅", "app": "flclash", "exists": False, "active": False},
            ]

            def fake_sync(name: str, *, via: str = "auto", reload_client: bool = True) -> dict[str, Any]:
                self.assertEqual(via, "auto")
                self.assertFalse(reload_client)
                if name == "本地自建":
                    return {"ok": False, "error": "套餐 本地自建 没有远程订阅 URL（可能为本地配置）"}
                return {"ok": True, "subscription": name, "proxy_count": 15, "reloaded": False}

            service.sync_sub.side_effect = fake_sync
            watchdog = self._watchdog(tmp, service)
            watchdog._last_sync_at["已删除历史别名"] = 12345.0
            watchdog.run_once()
            watchdog.run_once()
            res = watchdog.run_once()

            self.assertEqual(res["action"], "stage1_recovered")
            post = res["post_recovery_sync"]
            self.assertEqual(post["trigger"], "stage1")
            self.assertEqual(post["synced"], ["快雷GO", "FSCloud"])
            self.assertEqual(post["skipped"], ["本地自建"])
            self.assertEqual(post["failed"], [])
            self.assertNotIn("已删除历史别名", watchdog._last_sync_at)

            # 冷却期内再次恢复不会重复同步
            service.sync_sub.reset_mock()
            watchdog.run_once()
            watchdog.run_once()
            res2 = watchdog.run_once()
            self.assertEqual(res2["action"], "stage1_recovered")
            self.assertNotIn("post_recovery_sync", res2)
            service.sync_sub.assert_not_called()


if __name__ == "__main__":
    unittest.main()
