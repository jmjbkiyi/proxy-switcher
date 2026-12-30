"""无人值守断网自愈守护进程。

通过 Mihomo API 区分「物理宽带断网」与「代理节点/内核失效」，并按
同订阅换节点 -> 跨订阅故障转移 -> 关闭 TUN、退回 rule 的逃生舱顺序自愈。
守护进程使用单实例锁、轮转日志与原子状态快照，所有网络探测均禁用环境代理并设置超时。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING
from xml.sax.saxutils import escape as _xml_escape

import requests

from .app_manager import _decode_console_bytes
from .config import Config, probe_port
from .controller import ControllerUnreachable, MihomoController
from .utils import (
    REGION_RULES,
    atomic_write_text,
    mask_secret,
    matches_region,
    read_text_utf8,
    redact_secrets,
    safe_exists,
    safe_is_file,
)
from .win_system import cleanup_dead_local_system_proxy, get_user_idle_seconds

if TYPE_CHECKING:  # 避免 service -> watchdog -> service 循环导入
    from .service import ProxyService

DEFAULT_DATA_DIR = Path.home() / ".proxy-switcher"
STATE_FILENAME = "watchdog_state.json"
LOCK_FILENAME = "watchdog.lock"
LOG_FILENAME = "watchdog.log"
STOP_FILENAME = "watchdog.stop"
TASK_NAME = "ProxySwitcherWatchdog"
MAX_EVENTS = 20
LOW_LATENCY_RECOVERY_MS = 3000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_state() -> dict[str, Any]:
    return {
        "running": False,
        "pid": None,
        "started_at": None,
        "last_check_at": None,
        "health_state": None,
        "consecutive_failures": 0,
        "in_emergency_mode": False,
        "recent_events": [],
    }


def _pid_alive(pid: Any) -> bool:
    """跨平台检查 PID 是否存活，非法或已退出 PID 均返回 False。"""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            process = kernel32.OpenProcess(0x1000, False, pid_int)
            if not process:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(process)
        except Exception:
            return False
    try:
        os.kill(pid_int, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _is_python_process(pid: Any) -> bool:
    """核验 PID 当前对应的可执行文件确为 Python，避免 PID 复用导致误杀。"""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            query = kernel32.QueryFullProcessImageNameW
            query.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            query.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            process = kernel32.OpenProcess(0x1000, False, pid_int)
            if not process:
                return False
            try:
                size = wintypes.DWORD(32768)
                buffer = ctypes.create_unicode_buffer(size.value)
                if not query(process, 0, buffer, ctypes.byref(size)):
                    return False
                executable = buffer.value
            finally:
                kernel32.CloseHandle(process)
        else:
            completed = subprocess.run(
                ["ps", "-p", str(pid_int), "-o", "comm="],
                capture_output=True,
                timeout=5,
            )
            if completed.returncode != 0:
                return False
            executable = _decode_console_bytes(completed.stdout).strip()
        return Path(executable).name.lower().startswith("python")
    except Exception:
        return False


def read_watchdog_state(data_dir: str | Path | None = None) -> dict[str, Any]:
    """读取状态快照；锁已释放、PID 退出或 PID 被复用时自动纠正运行状态。"""
    directory = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
    state = _default_state()
    text = read_text_utf8(directory / STATE_FILENAME)
    if text:
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                state.update(loaded)
        except (ValueError, TypeError):
            pass
    if state.get("running"):
        pid = state.get("pid")
        valid = (
            _is_lock_held(directory / LOCK_FILENAME)
            and _pid_alive(pid)
            and _is_python_process(pid)
        )
        if not valid:
            state["running"] = False
            state["stale"] = True
    return state


def _write_watchdog_state(data_dir: Path, state: dict[str, Any]) -> None:
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        directory / STATE_FILENAME,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


class SingleInstanceLock:
    """基于 OS 文件字节锁的守护进程单实例锁。

    进程异常退出或断电后，操作系统会自动释放锁；残留文件不会形成死锁。
    文件中的 PID 仅用于诊断，不作为存活锁的唯一依据。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._handle: Any = None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()).encode("ascii"))
            handle.flush()
            self._handle = handle
            return True
        except (OSError, PermissionError):
            handle.close()
            return False

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire():
            raise RuntimeError("watchdog 已在运行")
        return self

    def __exit__(self, *_args: Any) -> None:
        self.release()


def _is_lock_held(lock_path: Path) -> bool:
    """通过非阻塞试锁判断是否有存活守护进程持锁，残留锁文件不算持锁。"""
    if not safe_exists(lock_path):
        return False
    probe = SingleInstanceLock(lock_path)
    if probe.acquire():
        probe.release()
        return False
    return True


class ProxyWatchdog:
    """本地循环巡检与三级渐进式自愈状态机。"""

    def __init__(
        self,
        service: "ProxyService | None" = None,
        *,
        config: Config | None = None,
        data_dir: str | Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        get_idle_seconds: Callable[[], float | None] = get_user_idle_seconds,
    ):
        if service is None:
            from .service import ProxyService

            service = ProxyService(config=config)
        self.service = service
        self.cfg = service.cfg
        self.options: dict[str, Any] = dict(self.cfg.watchdog)
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._sleep = sleep
        self._get_idle_seconds = get_idle_seconds
        self._daemon = False
        self._controller_failures = 0
        self._emergency_recovery_streak = 0
        self._cooldown_until = 0.0
        self._emergency_level = 0
        self._pre_emergency_mode = "rule"
        self._pre_emergency_tun = False
        self._permission_denied = False
        self._last_sync_at: dict[str, float] = {}

        previous = read_watchdog_state(self.data_dir)
        self._running = bool(previous.get("running"))
        self._pid = previous.get("pid")
        self._started_at = previous.get("started_at")
        self._health_state = previous.get("health_state") or "idle"
        self._consecutive_failures = int(previous.get("consecutive_failures") or 0)
        self._in_emergency = bool(previous.get("in_emergency_mode"))
        self._recent_events = list(previous.get("recent_events") or [])[-MAX_EVENTS:]
        self._cooldown_until = float(previous.get("cooldown_until") or 0.0)
        self._emergency_level = int(previous.get("emergency_level") or 0)
        raw_sync = previous.get("last_sync_at")
        if isinstance(raw_sync, dict):
            for k, v in raw_sync.items():
                try:
                    self._last_sync_at[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
        context = previous.get("emergency_context") or {}
        self._pre_emergency_mode = str(context.get("mode") or "rule")
        self._pre_emergency_tun = bool(context.get("tun_enabled"))
        self._logger = self._build_logger()

    # ------------------------------------------------------------------ #
    # 日志与状态
    # ------------------------------------------------------------------ #
    def _build_logger(self) -> logging.Logger:
        logger = logging.getLogger(f"proxy_switcher.watchdog.{os.getpid()}.{id(self)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = RotatingFileHandler(
            self.data_dir / LOG_FILENAME,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        return logger

    def close(self) -> None:
        """关闭日志句柄（测试与前台一次性调用后可安全清理临时目录）。"""
        for handler in list(self._logger.handlers):
            handler.close()
            self._logger.removeHandler(handler)

    def _log(self, level: int, message: str) -> None:
        safe_message = str(message)
        for app in self.cfg.apps.values():
            if app.secret:
                safe_message = safe_message.replace(app.secret, mask_secret(app.secret))
        self._logger.log(level, safe_message)
        # 巡检频率低，写后立即释放句柄，避免 Windows 下日志文件长期被占用。
        for handler in self._logger.handlers:
            handler.flush()
            handler.close()

    def _record_event(self, action: str, message: str, **details: Any) -> None:
        event = {"at": _utc_now(), "action": action, "message": message}
        if details:
            event.update(redact_secrets(details))
        self._recent_events.append(event)
        self._recent_events = self._recent_events[-MAX_EVENTS:]
        self._log(logging.INFO, f"{action}: {message}")

    def _write_state(self) -> None:
        state = {
            "running": self._running,
            "pid": self._pid,
            "started_at": self._started_at,
            "last_check_at": _utc_now(),
            "health_state": self._health_state,
            "consecutive_failures": self._consecutive_failures,
            "in_emergency_mode": self._in_emergency,
            "recent_events": self._recent_events[-MAX_EVENTS:],
            "cooldown_until": self._cooldown_until,
            "emergency_level": self._emergency_level,
            "emergency_context": {
                "mode": self._pre_emergency_mode,
                "tun_enabled": self._pre_emergency_tun,
            },
            "last_sync_at": dict(self._last_sync_at),
            "permission_denied": self._permission_denied,
        }
        _write_watchdog_state(self.data_dir, state)

    def _result(self, action: str, **extra: Any) -> dict[str, Any]:
        result = {
            "ok": True,
            "action": action,
            "health_state": self._health_state,
            "consecutive_failures": self._consecutive_failures,
            "in_emergency_mode": self._in_emergency,
        }
        result.update(extra)
        return result

    # ------------------------------------------------------------------ #
    # 网络探测（全部 trust_env=False 或 Mihomo DIRECT，严格超时）
    # ------------------------------------------------------------------ #
    def _direct_domestic_online(self) -> bool:
        """绕过系统代理直连国内探针，用于判定内核是否锁死物理网卡。"""
        for url in self.options["domestic_canary_urls"]:
            session = requests.Session()
            session.trust_env = False
            try:
                response = session.get(str(url), timeout=(2.0, 3.0), allow_redirects=False)
                if 200 <= response.status_code < 400:
                    return True
            except requests.RequestException:
                continue
            finally:
                session.close()
        return False

    def _mihomo_direct_online(self, ctrl: MihomoController) -> bool:
        """通过 Mihomo 内置 DIRECT 出站探测物理宽带，绕过 Global+TUN 节点死锁。"""
        for url in self.options["domestic_canary_urls"]:
            result = ctrl.test_delay(
                "DIRECT", url=str(url), timeout=3500, http_timeout=5.0
            )
            if result.get("ok") and isinstance(result.get("delay"), (int, float)):
                return True
        return False

    def _probe_effective_node(self, ctrl: MihomoController, node: str) -> dict[str, Any]:
        result = ctrl.test_delay(
            node, url=self.options["probe_url"], timeout=3500, http_timeout=5.0
        )
        if result.get("ok"):
            return result
        self._sleep(2)
        return ctrl.test_delay(
            node,
            url=self.options.get("backup_probe_url") or self.options["probe_url"],
            timeout=3500,
            http_timeout=5.0,
        )

    @staticmethod
    def _detect_region(node_name: str | None) -> str:
        if not node_name:
            return ""
        for code in REGION_RULES:
            if matches_region(node_name, code):
                return code
        return ""

    def _should_skip_for_active_user(self, *, ignore_idle: bool = False) -> tuple[bool, float | None, int]:
        """判断用户是否正坐在电脑前操作键鼠：人在电脑旁时不擅自切节点/切订阅，避免打扰。"""
        required = int(self.options.get("only_when_idle_sec", 0) or 0)
        if ignore_idle or required <= 0:
            return False, None, required
        idle_sec = self._get_idle_seconds()
        if idle_sec is None:
            return False, None, required
        return (idle_sec < required), round(idle_sec, 1), required

    # ------------------------------------------------------------------ #
    # 单轮巡检
    # ------------------------------------------------------------------ #
    def run_once(self, *, ignore_idle: bool = False) -> dict[str, Any]:
        try:
            result = (
                self._run_emergency_check()
                if self._in_emergency
                else self._check_normal(ignore_idle=ignore_idle)
            )
        except Exception as exc:  # 守护进程绝不因单轮异常退出
            self._health_state = "degraded"
            self._log(logging.ERROR, f"巡检异常：{exc}")
            result = self._result("check_error", error=str(exc))
        self._write_state()
        return result

    def _running_apps(self) -> list[str]:
        running: list[str] = []
        for key in self.cfg.apps:
            try:
                if self.service.apps.is_running(key):
                    running.append(key)
            except Exception:
                continue
        return running

    def _check_normal(self, *, ignore_idle: bool = False) -> dict[str, Any]:
        running = self._running_apps()
        active_key = self.service.apps.get_active_app()
        if not running and not active_key:
            self._health_state = "idle"
            self._consecutive_failures = 0
            self._controller_failures = 0
            return self._result("idle")
        if not active_key:
            return self._controller_unreachable(None, running, ignore_idle=ignore_idle)

        ctrl = self.service.apps.controller_for(active_key, timeout=5.0)
        try:
            ctrl.get_version()
        except ControllerUnreachable:
            ctrl.close()
            return self._controller_unreachable(active_key, running, ignore_idle=ignore_idle)
        except Exception as exc:
            # 401/403、非 Mihomo 端口等配置错误不等于内核卡死，不能据此强杀代理。
            ctrl.close()
            self._health_state = "degraded"
            self._log(logging.WARNING, f"controller API 返回错误：{exc}")
            return self._result("controller_api_error", app=active_key, error=str(exc))

        self._controller_failures = 0
        try:
            try:
                configs = ctrl.get_configs()
            except ControllerUnreachable:
                return self._controller_unreachable(active_key, running, ignore_idle=ignore_idle)
            mode = str(configs.get("mode") or "rule").lower()
            tun = configs.get("tun") or {}
            tun_enabled = bool(tun.get("enable")) if isinstance(tun, dict) else False
            if mode == "direct":
                self._mark_healthy()
                return self._result("healthy_direct")

            try:
                proxies = ctrl.get_proxies()
            except ControllerUnreachable:
                return self._controller_unreachable(active_key, running, ignore_idle=ignore_idle)
            group = self._main_group(ctrl, mode, proxies)
            effective_node, _ = ctrl.resolve_effective_node(group, proxies=proxies)
            if not effective_node or effective_node == "DIRECT":
                self._mark_healthy()
                return self._result("healthy_direct")

            probe = self._probe_effective_node(ctrl, effective_node)
            if probe.get("ok") and isinstance(probe.get("delay"), (int, float)):
                self._mark_healthy()
                return self._result("healthy", node=effective_node, delay=probe.get("delay"))

            self._consecutive_failures += 1
            self._health_state = "degraded"
            if self._consecutive_failures < int(self.options["fail_threshold"]):
                return self._result("degraded", node=effective_node)
            if time.time() < self._cooldown_until:
                return self._result("cooldown", node=effective_node)

            # 人在电脑旁操作键鼠时不打扰，离开超过 only_when_idle_sec 后自动接管。
            skip_active, idle_sec, required_idle = self._should_skip_for_active_user(
                ignore_idle=ignore_idle
            )
            if skip_active:
                return self._result(
                    "user_active_skip",
                    node=effective_node,
                    idle_sec=idle_sec,
                    required_idle_sec=required_idle,
                )

            # 切节点前必须先用 DIRECT 校验物理宽带，ISP 断网时严禁改配置。
            if not self._mihomo_direct_online(ctrl):
                self._health_state = "isp_offline"
                self._log(logging.WARNING, "DIRECT 国内探针全部失败，判定物理宽带断网，不执行切换")
                return self._result("isp_offline", node=effective_node)

            return self._escalate(active_key, ctrl, mode, tun_enabled, group, effective_node)
        finally:
            ctrl.close()

    def _main_group(
        self,
        ctrl: MihomoController,
        mode: str,
        proxies: dict[str, dict[str, Any]],
    ) -> str:
        if mode == "global" and "GLOBAL" in proxies:
            return "GLOBAL"
        return ctrl.resolve_main_group(self.cfg.default_group, mode=mode, proxies=proxies)

    def _mark_healthy(self) -> None:
        self._health_state = "healthy"
        self._consecutive_failures = 0
        self._controller_failures = 0

    def _controller_unreachable(
        self,
        active_key: str | None,
        running: list[str],
        *,
        ignore_idle: bool = False,
    ) -> dict[str, Any]:
        candidates = [active_key] if active_key else [
            key for key in running if self.cfg.apps[key].controller
        ]
        candidates = [key for key in candidates if key]
        if not candidates:
            self._health_state = "degraded"
            return self._result("controller_unavailable")

        self._controller_failures += 1
        self._health_state = "degraded"
        if self._controller_failures < int(self.options["fail_threshold"]):
            return self._result("controller_degraded", app=candidates[0])
        skip_active, idle_sec, required_idle = self._should_skip_for_active_user(
            ignore_idle=ignore_idle
        )
        if skip_active:
            return self._result(
                "user_active_skip",
                app=candidates[0],
                idle_sec=idle_sec,
                required_idle_sec=required_idle,
            )
        if self._direct_domestic_online():
            # 国内直连正常说明网卡未被锁死，不应因 API 配置错误而强杀客户端。
            return self._result("controller_degraded", app=candidates[0])

        self._record_event(
            "kernel_deadlock",
            "代理进程存活但 controller 连续无响应，且国内直连全部失败，进入逃生舱",
            app=candidates[0],
        )
        return self._stage3(candidates[0], None, "kernel_deadlock")

    # ------------------------------------------------------------------ #
    # 三级自愈阶梯
    # ------------------------------------------------------------------ #
    def _escalate(
        self,
        app_key: str,
        ctrl: MihomoController,
        mode: str,
        tun_enabled: bool,
        group: str,
        failed_node: str,
    ) -> dict[str, Any]:
        # Stage 1：优先保持原出口地区，同地区无可用节点再全组择优。
        region = self._detect_region(failed_node)
        regions = [region, ""] if region else [""]
        for candidate_region in regions:
            try:
                best = self.service.select_best_node(
                    region=candidate_region,
                    group=group,
                    app=app_key,
                    url=self.options["probe_url"],
                    timeout=4000,
                    close_connections=True,
                )
            except Exception as exc:
                self._log(logging.WARNING, f"Stage 1 节点择优异常：{exc}")
                continue
            if best.get("ok"):
                ctrl.close_all_connections()
                self._mark_healthy()
                self._record_event(
                    "stage1_node_recovered",
                    f"已切换到可用节点 {best.get('selected')}",
                    app=app_key,
                    group=group,
                    region=candidate_region or None,
                    node=best.get("selected"),
                    delay=best.get("delay_ms"),
                )
                post_sync = self._sync_all_subscriptions_after_recovery(trigger="stage1")
                return self._result(
                    "stage1_recovered",
                    node=best.get("selected"),
                    **({"post_recovery_sync": post_sync} if post_sync else {}),
                )

        # Stage 1.5：当前订阅节点全挂时，尝试直连同步当前订阅最新配置（应对机场换 IP/端口）。
        stage1_5_attempted = bool(self.options.get("enable_sub_sync", True))
        if stage1_5_attempted:
            stage1_5 = self._stage1_5_sync_sub(app_key, ctrl, mode, tun_enabled)
            if stage1_5 is not None:
                return stage1_5

        # Stage 2：当前套餐无可用节点时才跨订阅，优先同客户端。
        stage2_attempted = bool(self.options.get("enable_sub_failover"))
        if stage2_attempted:
            stage2 = self._stage2_failover(app_key, mode, tun_enabled)
            if stage2 is not None:
                return stage2

        if stage1_5_attempted or stage2_attempted:
            # 同步重启或跨软件切套餐后，旧 controller 可能已指向旧进程，严禁带进 Stage 3。
            ctrl.close()
            active_key = self.service.apps.get_active_app()
            if not active_key:
                return self._stage3(
                    None, None, "all_nodes_and_subscriptions_failed", mode, tun_enabled
                )
            try:
                current_ctrl = self.service.apps.controller_for(active_key, timeout=5.0)
            except Exception as exc:
                self._log(logging.WARNING, f"获取 Stage 3 当前客户端控制器失败：{exc}")
                return self._stage3(
                    active_key, None, "all_nodes_and_subscriptions_failed", mode, tun_enabled
                )
            try:
                return self._stage3(
                    active_key,
                    current_ctrl,
                    "all_nodes_and_subscriptions_failed",
                    mode,
                    tun_enabled,
                )
            finally:
                current_ctrl.close()

        return self._stage3(app_key, ctrl, "all_nodes_and_subscriptions_failed", mode, tun_enabled)

    def _stage1_5_sync_sub(
        self,
        app_key: str,
        ctrl: MihomoController,
        mode: str,
        tun_enabled: bool,
    ) -> dict[str, Any] | None:
        """L1.5：尝试直连拉取当前订阅最新配置并重载选最优节点（带每订阅同步冷却防风控）。"""
        try:
            current_sub = self.service.profiles.active_subscription_name(app_key)
        except Exception:
            current_sub = None
        if not current_sub:
            return None

        sync_cd = int(self.options.get("sync_cooldown_sec", 600) or 0)
        now_ts = time.time()
        last_ts = float(self._last_sync_at.get(current_sub, 0.0))
        if sync_cd > 0 and (now_ts - last_ts) < sync_cd:
            return None

        self._last_sync_at[current_sub] = now_ts
        temporarily_direct = False
        try:
            # 若当前在 Global+TUN 死锁态，先短暂切到 direct 让物理宽带能直连订阅域名。
            if mode == "global":
                try:
                    ctrl.set_mode("direct", close_connections=True)
                    temporarily_direct = True
                except Exception:
                    pass

            synced = self.service.sync_sub(current_sub, via="direct", reload_client=True)
            if not synced.get("ok"):
                self._log(logging.WARNING, f"Stage 1.5 订阅 {current_sub} 同步失败：{synced.get('error')}")
                if temporarily_direct:
                    try:
                        ctrl.set_mode(mode, close_connections=False)
                    except Exception:
                        pass
                return None

            best = self.service.select_best_node(
                region="",
                app=app_key,
                url=self.options["probe_url"],
                timeout=3500,
                close_connections=True,
            )
            if not best.get("ok") or not best.get("selected"):
                return None

            winner = str(best["selected"])
            if mode == "global":
                fresh_ctrl = self.service.apps.controller_for(app_key, timeout=5.0)
                try:
                    fresh_ctrl.select_proxy("GLOBAL", winner, close_connections=False)
                finally:
                    fresh_ctrl.close()
                self.service.set_mode("global", app=app_key)
            else:
                self.service.set_mode(mode, app=app_key)

            tun_restored = True
            if tun_enabled:
                try:
                    self.service.set_tun(True, app=app_key)
                except Exception as exc:
                    tun_restored = False
                    self._log(logging.WARNING, f"订阅 {current_sub} 同步后恢复 TUN 失败，保留可用节点：{exc}")

            self._mark_healthy()
            self._record_event(
                "stage1_5_sync_recovered",
                f"同步订阅 {current_sub} 后已切换到可用节点 {winner}",
                subscription=current_sub,
                app=app_key,
                node=winner,
                delay=best.get("delay_ms"),
                proxy_count=synced.get("proxy_count"),
                tun_restored=tun_restored,
            )
            post_sync = self._sync_all_subscriptions_after_recovery(trigger="stage1_5")
            return self._result(
                "stage1_5_recovered",
                subscription=current_sub,
                node=winner,
                tun_restored=tun_restored,
                **({"post_recovery_sync": post_sync} if post_sync else {}),
            )
        except Exception as exc:
            self._log(logging.WARNING, f"Stage 1.5 订阅同步异常：{exc}")
            return None

    def _stage2_failover(self, app_key: str, mode: str, tun_enabled: bool) -> dict[str, Any] | None:
        try:
            current_sub = self.service.profiles.active_subscription_name(app_key)
            subscriptions = self.service.profiles.list_subs()
        except Exception as exc:
            self._log(logging.WARNING, f"读取候选套餐失败：{exc}")
            return None
        candidates = [
            sub for sub in subscriptions
            if sub.get("exists", True)
            and sub.get("name") != current_sub
            and not sub.get("active")
        ]
        candidates.sort(key=lambda sub: (sub.get("app") != app_key, str(sub.get("name") or "")))

        for sub in candidates:
            name = str(sub.get("name") or "")
            if not name:
                continue
            switched = self.service.switch_sub(name)
            if not switched.get("ok"):
                self._log(logging.WARNING, f"套餐 {name} 切换失败：{switched.get('error')}")
                continue
            new_app = str(sub.get("app") or app_key)
            try:
                # 新套餐先保持安全状态测速；确认有活节点后才恢复模式与 TUN。
                best = self.service.select_best_node(
                    region="",
                    app=new_app,
                    url=self.options["probe_url"],
                    timeout=4000,
                    close_connections=True,
                )
                if not best.get("ok") or not best.get("selected"):
                    continue
                winner = str(best["selected"])
                if mode == "global":
                    global_ctrl = self.service.apps.controller_for(new_app, timeout=5.0)
                    try:
                        global_ctrl.select_proxy(
                            "GLOBAL", winner, close_connections=False
                        )
                    finally:
                        global_ctrl.close()
                self.service.set_mode(mode, app=new_app)
            except Exception as exc:
                self._log(logging.WARNING, f"套餐 {name} 测速或恢复模式失败：{exc}")
                continue

            if tun_enabled:
                try:
                    self.service.set_tun(True, app=new_app)
                except Exception as exc:
                    # 节点与模式已经恢复，不能因非管理员无法开 TUN 而抛弃新套餐。
                    self._log(logging.WARNING, f"套餐 {name} 已恢复，但开启 TUN 失败：{exc}")
            self._mark_healthy()
            self._cooldown_until = time.time() + int(self.options["cooldown_sec"])
            self._record_event(
                "stage2_subscription_recovered",
                f"已故障转移到套餐 {name}，节点 {winner}",
                subscription=name,
                app=new_app,
                node=winner,
            )
            post_sync = self._sync_all_subscriptions_after_recovery(trigger="stage2")
            return self._result(
                "stage2_recovered",
                subscription=name,
                node=winner,
                **({"post_recovery_sync": post_sync} if post_sync else {}),
            )
        return None

    def _sync_all_subscriptions_after_recovery(self, *, trigger: str) -> dict[str, Any] | None:
        """超时重新找到可用节点后，趁网络恢复立即静默同步所有远程订阅（不重启当前活跃客户端）。"""
        if not self.options.get("sync_all_on_recovery", True):
            return None
        try:
            subscriptions = self.service.profiles.list_subs()
        except Exception as exc:
            self._log(logging.WARNING, f"恢复后列举全部订阅失败：{exc}")
            return None
        if not subscriptions:
            return None

        # 顺手清理已删除/重命名的历史订阅同步时间戳，避免状态文件残留僵尸 key。
        live_names = {
            str(sub.get("name") or "").strip()
            for sub in subscriptions
            if sub.get("exists", True) and str(sub.get("name") or "").strip()
        }
        stale_keys = [k for k in self._last_sync_at if k not in live_names]
        for k in stale_keys:
            self._last_sync_at.pop(k, None)

        sync_cd = int(self.options.get("sync_cooldown_sec", 600) or 0)
        now_ts = time.time()
        synced: list[str] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []

        for sub in subscriptions:
            if not sub.get("exists", True):
                continue
            name = str(sub.get("name") or "").strip()
            if not name:
                continue
            last_ts = float(self._last_sync_at.get(name, 0.0))
            if sync_cd > 0 and (now_ts - last_ts) < sync_cd:
                skipped.append(name)
                continue

            self._last_sync_at[name] = now_ts
            try:
                res = self.service.sync_sub(name, via="auto", reload_client=False)
            except Exception as exc:
                failed.append({"name": name, "error": str(exc)})
                continue

            if res.get("ok"):
                synced.append(name)
            else:
                err = str(res.get("error") or "同步失败")
                # 本地配置没有远程 URL 时归类为跳过，不记为错误
                if "没有远程订阅 URL" in err or "本地配置" in err:
                    skipped.append(name)
                else:
                    failed.append({"name": name, "error": err})

        if not synced and not failed:
            return None

        summary: dict[str, Any] = {
            "trigger": trigger,
            "synced": synced,
            "skipped": skipped,
            "failed": failed,
        }
        self._record_event(
            "post_recovery_sync_all",
            f"恢复节点后已同步 {len(synced)} 个订阅（跳过 {len(skipped)}，失败 {len(failed)}）",
            trigger=trigger,
            synced=synced,
            failed_count=len(failed),
        )
        return summary

    def _stage3(
        self,
        app_key: str | None,
        ctrl: MihomoController | None,
        reason: str,
        mode: str = "rule",
        tun_enabled: bool = False,
    ) -> dict[str, Any]:
        if not self.options.get("enable_escape_hatch"):
            self._health_state = "degraded"
            self._cooldown_until = time.time() + int(self.options["cooldown_sec"])
            self._record_event("escape_hatch_disabled", "所有节点失效，但配置禁止进入逃生舱")
            return self._result("escape_hatch_disabled")

        self._pre_emergency_mode = mode
        self._pre_emergency_tun = tun_enabled
        self._in_emergency = True
        self._health_state = "emergency"
        self._emergency_level += 1
        # 5 分钟 -> 15 分钟 -> 30 分钟，最高 1800 秒，严防反复死锁与重启风暴。
        backoff = min(1800, 300 * (3 ** (self._emergency_level - 1)))
        self._cooldown_until = time.time() + backoff
        self._emergency_recovery_streak = 0
        self._permission_denied = False

        stop_result: dict[str, Any] | None = None
        if ctrl is not None:
            try:
                ctrl.set_mode("rule", close_connections=False)
                ctrl.set_tun(False)
                ctrl.close_all_connections()
                cleanup_dead_local_system_proxy(probe_port)
            except Exception as exc:
                self._log(logging.ERROR, f"controller 逃生降级失败，改为停止全部代理：{exc}")
                stop_result = self.service.apps.stop_all(clean_system_proxy=True)
        else:
            stop_result = self.service.apps.stop_all(clean_system_proxy=True)

        if stop_result is not None:
            actions = stop_result.get("actions") or []
            self._permission_denied = bool(stop_result.get("permission_denied")) or any(
                action.get("permission_denied") for action in actions
            )
            if "拒绝访问" in str(stop_result.get("error") or ""):
                self._permission_denied = True

        self._record_event(
            "stage3_escape_hatch",
            "已关闭 TUN 并退回 rule 安全模式" if stop_result is None else "已停止代理以释放网卡与系统代理",
            app=app_key,
            reason=reason,
            cooldown_sec=backoff,
            permission_denied=self._permission_denied,
        )
        return self._result(
            "stage3_escape_hatch",
            reason=reason,
            cooldown_sec=backoff,
            permission_denied=self._permission_denied,
        )

    # ------------------------------------------------------------------ #
    # 逃生舱后的半开恢复探测
    # ------------------------------------------------------------------ #
    def _run_emergency_check(self) -> dict[str, Any]:
        self._health_state = "emergency"
        if time.time() < self._cooldown_until:
            return self._result("emergency_cooldown")

        active_key = self.service.apps.get_active_app()
        if not active_key:
            return self._result("emergency_wait_controller")
        ctrl = self.service.apps.controller_for(active_key, timeout=5.0)
        try:
            ctrl.get_version()
            configs = ctrl.get_configs()
            mode = str(configs.get("mode") or "rule").lower()
            proxies = ctrl.get_proxies()
            group = self._main_group(ctrl, mode, proxies)
            effective_node, _ = ctrl.resolve_effective_node(group, proxies=proxies)
            healthy_node = effective_node
            delay: Any = None
            recovered = False

            # 先测当前有效节点；无节点、DIRECT、超时或高延迟都触发全组静默探测。
            if effective_node and effective_node != "DIRECT":
                probe = ctrl.test_delay(
                    effective_node,
                    url=self.options["probe_url"],
                    timeout=3500,
                    http_timeout=5.0,
                )
                delay = probe.get("delay")
                recovered = bool(
                    probe.get("ok")
                    and isinstance(delay, (int, float))
                    and 0 < delay <= LOW_LATENCY_RECOVERY_MS
                )
            if not recovered:
                best = self.service.select_best_node(
                    region="",
                    group=group,
                    app=active_key,
                    url=self.options["probe_url"],
                    timeout=3500,
                    dry_run=True,
                )
                candidate = best.get("selected")
                candidate_delay = best.get("delay_ms")
                if (
                    best.get("ok")
                    and candidate
                    and isinstance(candidate_delay, (int, float))
                    and 0 < candidate_delay <= LOW_LATENCY_RECOVERY_MS
                ):
                    # dry_run 只负责找节点；此处仍在 rule 安全模式下切换主组。
                    ctrl.select_proxy(group, str(candidate), close_connections=False)
                    healthy_node = str(candidate)
                    delay = candidate_delay
                    recovered = True

            self._emergency_recovery_streak = (
                self._emergency_recovery_streak + 1 if recovered else 0
            )
            if self._emergency_recovery_streak < 2:
                return self._result(
                    "emergency_probing",
                    recovery_streak=self._emergency_recovery_streak,
                    node=healthy_node if recovered else effective_node,
                )

            restore_global = bool(
                self.options.get("restore_global_after_emergency")
                and self._pre_emergency_mode == "global"
            )
            if restore_global:
                global_info = proxies.get("GLOBAL") or ctrl.get_proxy("GLOBAL")
                if not isinstance(global_info, dict) or global_info.get("type") != "Selector":
                    raise RuntimeError("GLOBAL 组不存在或不是 Selector，拒绝恢复 Global+TUN")
                # 必须先修正规避了死节点的 GLOBAL.now，再恢复 Global/TUN。
                ctrl.select_proxy("GLOBAL", healthy_node, close_connections=False)
                ctrl.set_mode("global")
                if self._pre_emergency_tun:
                    ctrl.set_tun(True, exclude_cidrs=self.cfg.tun_exclude_cidrs)
                ctrl.close_all_connections()
            self._in_emergency = False
            self._emergency_recovery_streak = 0
            self._cooldown_until = 0.0
            self._mark_healthy()
            self._record_event(
                "emergency_recovered",
                "节点已连续两次低延迟恢复，退出逃生舱",
                node=healthy_node,
                delay=delay,
                restored_global=restore_global,
            )
            post_sync = self._sync_all_subscriptions_after_recovery(trigger="emergency")
            return self._result(
                "emergency_recovered",
                node=healthy_node,
                **({"post_recovery_sync": post_sync} if post_sync else {}),
            )
        except Exception as exc:
            self._emergency_recovery_streak = 0
            self._log(logging.WARNING, f"逃生舱半开探测失败：{exc}")
            return self._result("emergency_probe_failed", error=str(exc))
        finally:
            ctrl.close()

    # ------------------------------------------------------------------ #
    # 前台循环（后台进程最终也执行这里）
    # ------------------------------------------------------------------ #
    def run(self, *, once: bool = False, ignore_idle: bool = False) -> dict[str, Any]:
        lock = SingleInstanceLock(self.data_dir / LOCK_FILENAME)
        if not lock.acquire():
            state = read_watchdog_state(self.data_dir)
            # 常驻进程运行期间仍允许 CLI/MCP 做一次独立巡检；状态中的运行身份
            # 已在 __init__ 从常驻进程快照继承，run_once 不会覆盖其 PID/启动时间。
            if once and state.get("running"):
                return self.run_once(ignore_idle=ignore_idle)
            return {"ok": False, "error": "watchdog 已在运行", "pid": state.get("pid")}

        stop_file = self.data_dir / STOP_FILENAME
        if safe_exists(stop_file):
            try:
                stop_file.unlink()
            except OSError:
                pass
        self._running = True
        self._pid = os.getpid()
        self._started_at = _utc_now()
        self._write_state()
        self._log(logging.INFO, f"守护进程启动 PID={self._pid}")
        try:
            if once:
                return self.run_once(ignore_idle=ignore_idle)
            while not safe_exists(stop_file):
                self.run_once(ignore_idle=False)
                # 分片睡眠，让 stop 能在约 1 秒内被感知。
                for _ in range(max(1, int(self.options["interval_sec"]))):
                    if safe_exists(stop_file):
                        break
                    self._sleep(1)
            return {"ok": True, "action": "stopped", "pid": self._pid}
        finally:
            self._running = False
            self._write_state()
            self._log(logging.INFO, "守护进程停止")
            lock.release()
            if safe_exists(stop_file):
                try:
                    stop_file.unlink()
                except OSError:
                    pass


# --------------------------------------------------------------------------- #
# 后台进程与 Windows 开机自启管理
# --------------------------------------------------------------------------- #
def _cli_launch_command() -> list[str]:
    executable = Path(sys.executable)
    pythonw = executable.with_name("pythonw.exe")
    interpreter = str(pythonw) if safe_is_file(pythonw) else sys.executable
    cli_path = Path(__file__).resolve().parent / "cli.py"
    return [interpreter, str(cli_path), "watchdog", "run"]


def _launch_watchdog_wmi(command: list[str], cwd: Path) -> tuple[bool, Exception | None]:
    """通过 WMI 脱离父进程 Job Object，以隐藏窗口方式启动 watchdog。"""
    ps = (
        "$ErrorActionPreference='Stop';"
        "$cmd = $env:_PS_WATCHDOG_CMD;"
        "$cwd = $env:_PS_WATCHDOG_CWD;"
        "$si = ([wmiclass]'Win32_ProcessStartup').CreateInstance();"
        "$si.ShowWindow = 0;"
        "$r = ([wmiclass]'Win32_Process').Create($cmd, $cwd, $si);"
        "if ($r.ReturnValue -eq 0) { exit 0 } else { "
        "Write-Error \"WMI ReturnValue=$($r.ReturnValue)\"; exit 1 }"
    )
    env = dict(os.environ)
    env["_PS_WATCHDOG_CMD"] = subprocess.list2cmdline(command)
    env["_PS_WATCHDOG_CWD"] = str(cwd)
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            timeout=15,
            env=env,
        )
        if completed.returncode == 0:
            return True, None
        output = (
            _decode_console_bytes(completed.stderr)
            or _decode_console_bytes(completed.stdout)
            or "WMI 启动失败"
        ).strip()
        return False, RuntimeError(output)
    except Exception as exc:  # noqa: BLE001
        return False, exc


def start_watchdog(data_dir: str | Path | None = None) -> dict[str, Any]:
    directory = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
    state = read_watchdog_state(directory)
    if state.get("running") and _pid_alive(state.get("pid")):
        return {"ok": True, "already_running": True, "pid": state.get("pid")}

    command = _cli_launch_command()
    project_root = Path(__file__).resolve().parent.parent
    kwargs: dict[str, Any] = {
        "cwd": str(project_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    launch_error: Exception | None = None
    launched = False
    if os.name == "nt":
        launched, launch_error = _launch_watchdog_wmi(command, project_root)
        if not launched:
            new_group = 0x00000200
            breakaway = 0x01000000
            no_window = 0x08000000
            if Path(command[0]).name.lower() == "pythonw.exe":
                flag_candidates = [new_group | breakaway, new_group]
            else:
                flag_candidates = [
                    no_window | new_group | breakaway,
                    no_window | new_group,
                ]
            for flags in flag_candidates:
                try:
                    subprocess.Popen(command, **kwargs, creationflags=flags)
                    launched = True
                    break
                except (PermissionError, OSError) as exc:
                    launch_error = exc
    else:
        try:
            subprocess.Popen(command, **kwargs)
            launched = True
        except (PermissionError, OSError) as exc:
            launch_error = exc

    if not launched:
        return {"ok": False, "error": f"无法后台启动 watchdog：{launch_error}"}

    # WMI/Popen 返回仅代表进程创建请求已提交，必须确认子进程真正持锁并写好状态（冷启动可能需 3~5 秒）。
    for attempt in range(40):
        if _is_lock_held(directory / LOCK_FILENAME):
            state = read_watchdog_state(directory)
            if state.get("running"):
                return {
                    "ok": True,
                    "started": True,
                    "pid": state.get("pid"),
                    "command": command,
                }
        if attempt < 39:
            time.sleep(0.2)
    return {
        "ok": False,
        "error": "watchdog 启动后未持有锁或未进入 running 状态，子进程可能已崩溃",
        "command": command,
    }


def stop_watchdog(data_dir: str | Path | None = None, grace: float = 6.0) -> dict[str, Any]:
    directory = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
    state = read_watchdog_state(directory)
    pid = state.get("pid")
    if not state.get("running") or not _pid_alive(pid):
        state["running"] = False
        _write_watchdog_state(directory, state)
        return {"ok": True, "already_stopped": True}

    directory.mkdir(parents=True, exist_ok=True)
    atomic_write_text(directory / STOP_FILENAME, f"{_utc_now()}\n")
    deadline = time.time() + grace
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.2)

    forced = False
    permission_denied = False
    # 强杀前重新核验进程身份；等待期间 PID 被复用时绝不能 taskkill/os.kill。
    if _pid_alive(pid) and _is_python_process(pid):
        forced = True
        try:
            if os.name == "nt":
                completed = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                )
                output = _decode_console_bytes(completed.stderr or completed.stdout)
                permission_denied = "拒绝访问" in output or "access is denied" in output.lower()
            else:
                os.kill(int(pid), 15)
        except (OSError, PermissionError):
            permission_denied = True

    # read_watchdog_state 已综合锁与 Python 进程身份校验，不能再用单纯 PID 存活覆盖。
    state = read_watchdog_state(directory)
    state["permission_denied"] = permission_denied
    _write_watchdog_state(directory, state)
    stop_file = directory / STOP_FILENAME
    if safe_exists(stop_file):
        try:
            stop_file.unlink()
        except OSError:
            pass
    if state["running"]:
        return {
            "ok": False,
            "error": "watchdog 未能停止，可能需要管理员权限",
            "pid": pid,
            "permission_denied": permission_denied,
        }
    return {"ok": True, "stopped": True, "forced": forced, "pid": pid}


def _is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _build_watchdog_task_xml(
    command: list[str],
    working_dir: Path,
    *,
    highest: bool = False,
) -> str:
    """生成无 72 小时限制、允许电池运行且异常自动重启的 Windows 计划任务 XML。"""
    exe = _xml_escape(command[0])
    arguments = _xml_escape(subprocess.list2cmdline(command[1:])) if len(command) > 1 else ""
    cwd = _xml_escape(str(working_dir))
    run_level = "HighestAvailable" if highest else "LeastPrivilege"
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <URI>\\{TASK_NAME}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        f"      <RunLevel>{run_level}</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "    <RestartOnFailure>\n"
        "      <Interval>PT1M</Interval>\n"
        "      <Count>3</Count>\n"
        "    </RestartOnFailure>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe}</Command>\n"
        f"      <Arguments>{arguments}</Arguments>\n"
        f"      <WorkingDirectory>{cwd}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def install_watchdog_autostart(
    *,
    auto_start: bool = True,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": False, "error": "Windows 计划任务自启仅支持 Windows"}
    cli_cmd = _cli_launch_command()
    command = subprocess.list2cmdline(cli_cmd)
    highest = _is_admin()
    project_root = Path(__file__).resolve().parent.parent
    xml_content = _build_watchdog_task_xml(cli_cmd, project_root, highest=highest)

    xml_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="proxy_switcher_task_", suffix=".xml")
        xml_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-16") as fh:
            fh.write(xml_content)
        completed = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"],
            capture_output=True,
            timeout=15,
        )
    except Exception as exc:
        return {"ok": False, "error": f"注册计划任务失败：{exc}"}
    finally:
        if xml_path is not None and safe_exists(xml_path):
            try:
                xml_path.unlink()
            except OSError:
                pass
    if completed.returncode != 0:
        output = _decode_console_bytes(completed.stderr or completed.stdout).strip()
        return {"ok": False, "error": output}
    result: dict[str, Any] = {
        "ok": True,
        "installed": True,
        "task_name": TASK_NAME,
        "run_level": "HIGHEST" if highest else "NORMAL",
        "execution_time_limit": "PT0S",
        "command": command,
    }
    if auto_start:
        started = start_watchdog(data_dir=data_dir)
        result["start"] = started
        result["running"] = bool(started.get("ok"))
        if started.get("pid"):
            result["pid"] = started.get("pid")
    return result


def uninstall_watchdog_autostart() -> dict[str, Any]:
    if os.name != "nt":
        return {"ok": False, "error": "Windows 计划任务自启仅支持 Windows"}
    try:
        completed = subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            timeout=15,
        )
    except Exception as exc:
        return {"ok": False, "error": f"移除计划任务失败：{exc}"}
    if completed.returncode != 0:
        output = _decode_console_bytes(completed.stderr or completed.stdout).strip()
        return {"ok": False, "error": output}
    return {"ok": True, "uninstalled": True, "task_name": TASK_NAME}


def run_watchdog_check(
    data_dir: str | Path | None = None,
    *,
    ignore_idle: bool = True,
) -> dict[str, Any]:
    """供 CLI/MCP 调用的一次性立即巡检（主动触发时默认忽略键鼠空闲等待）。"""
    watchdog = ProxyWatchdog(data_dir=data_dir)
    try:
        return watchdog.run(once=True, ignore_idle=ignore_idle)
    finally:
        watchdog.close()
