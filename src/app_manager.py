"""代理软件进程管理：检测运行状态、前置校验、互斥启停、失败回滚、系统代理自愈、等待 controller 就绪。"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import AppConfig, Config, find_processes, probe_port
from .controller import ControllerAuthError, ControllerError, MihomoController
from .utils import check_file_accessible, split_controller_url
from .win_system import cleanup_dead_local_system_proxy

if os.name == "nt":
    _DETACHED = 0x00000008
    _NEW_GROUP = 0x00000200
    _BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB：摆脱父进程 job 对象，避免被连带清理
    _SW_SHOWMINNOACTIVE = 7  # 最小化且不抢夺当前前台窗口焦点
else:
    _DETACHED = 0
    _NEW_GROUP = 0
    _BREAKAWAY = 0
    _SW_SHOWMINNOACTIVE = 0


def _decode_console_bytes(raw: bytes | None) -> str:
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


class AppManager:
    def __init__(self, config: Config):
        self.config = config

    # ------------------------------------------------------------------ #
    # 基础查询
    # ------------------------------------------------------------------ #
    def _app(self, key: str) -> AppConfig:
        if key not in self.config.apps:
            raise KeyError(f"未知的代理软件：{key}（已配置：{', '.join(self.config.apps)}）")
        return self.config.apps[key]

    def controller_for(self, key: str, timeout: float = 6.0) -> MihomoController:
        app = self._app(key)
        return MihomoController(app.controller, app.secret, timeout=timeout)

    def is_gui_running(self, key: str) -> bool:
        app = self._app(key)
        if not app.process_name:
            return False
        return bool(find_processes([app.process_name]))

    def is_core_running(self, key: str) -> bool:
        app = self._app(key)
        if not app.extra_processes:
            return False
        return bool(find_processes(app.extra_processes))

    def is_running(self, key: str) -> bool:
        """GUI 主进程或伴随 Mihomo 内核进程任一在运行即视为运行中。"""
        app = self._app(key)
        names = app.all_process_names()
        if not names:
            return False
        return bool(find_processes(names))

    def is_reachable(self, key: str) -> bool:
        """controller TCP 端口是否可达。"""
        app = self._app(key)
        if not app.controller:
            return False
        host, port = split_controller_url(app.controller)
        return probe_port(host, port)

    def is_api_ready(self, key: str) -> tuple[bool, str | None]:
        """探测 Mihomo REST API 是否真正就绪（区分正常 200、401 密钥错误与端口非 Mihomo）。"""
        if not self.is_reachable(key):
            return False, "controller 端口未监听"
        ctrl = self.controller_for(key, timeout=2.5)
        try:
            ctrl.get_version()
            return True, None
        except ControllerAuthError as e:
            return False, str(e)
        except ControllerError as e:
            return False, str(e)
        finally:
            ctrl.close()

    def get_active_with_conflict(self) -> tuple[str | None, list[str]]:
        """返回 (主活跃 app, 同时可达的冲突 app 列表)。优先选取 GUI 也在运行的 app。"""
        reachable = [k for k in self.config.apps if self.is_reachable(k)]
        if not reachable:
            return None, []
        # 若存在多个可达端口（例如某软件残留了孤儿内核进程），优先选 GUI 进程真正存活的那个
        reachable.sort(key=lambda k: (0 if self.is_gui_running(k) else 1))
        return reachable[0], reachable[1:]

    def get_active_app(self) -> str | None:
        """返回当前 controller 可达的活跃 app key。"""
        active, _ = self.get_active_with_conflict()
        return active

    def validate_can_launch(self, key: str) -> tuple[bool, str | None]:
        """在停止现有代理前做前置校验：确认目标软件具备启动条件。"""
        app = self._app(key)
        if self.is_gui_running(key):
            return True, None
        if not app.exe_path:
            return False, f"[{key}] 未配置 exe_path，无法启动 {app.name}。请运行 `init` 或在 config.json 中填写。"
        ok_file, reason = check_file_accessible(app.exe_path)
        if not ok_file:
            return False, f"[{key}] 可执行文件不可用（{reason}）"
        return True, None

    # ------------------------------------------------------------------ #
    # 启动 / 停止
    # ------------------------------------------------------------------ #
    def start_app(
        self,
        key: str,
        timeout: float = 25.0,
        *,
        minimized: bool = True,
    ) -> dict[str, Any]:
        app = self._app(key)
        gui_alive = self.is_gui_running(key)
        port_open = self.is_reachable(key)

        # 只有当 GUI 正常运行且端口可达时，才算真正 already_running（避免孤儿服务内核欺骗启动逻辑）
        if gui_alive and port_open:
            api_ok, api_err = self.is_api_ready(key)
            return {
                "started": False,
                "reason": "already_running",
                "ready": True,
                "api_ok": api_ok,
                "api_error": api_err,
                "running": True,
            }

        # GUI 已在运行但 controller 未开启：不重复拉起第二个实例
        if gui_alive and not port_open:
            return {
                "started": False,
                "reason": "already_running_no_controller",
                "ready": False,
                "running": True,
                "error": f"{app.name} 正在运行，但 External Controller ({app.controller}) 未开启或端口不匹配",
            }

        # 孤儿内核（GUI 未运行但内核/端口残留）：先尝试清理孤儿进程再干净启动
        if not gui_alive and (self.is_core_running(key) or port_open):
            stop_orphan = self.stop_app(key, clean_system_proxy=False)
            if not stop_orphan.get("stopped"):
                return {
                    "started": False,
                    "reason": "orphan_core_stuck",
                    "ready": False,
                    "running": True,
                    "error": stop_orphan.get("error") or f"{app.name} 存在无法清理的残留内核进程",
                }

        ok_launch, launch_check_err = self.validate_can_launch(key)
        if not ok_launch:
            return {
                "started": False,
                "reason": "exe_not_found",
                "ready": False,
                "running": False,
                "exe_path": app.exe_path,
                "error": launch_check_err,
            }

        cwd = str(Path(app.exe_path).parent)
        launched = False
        last_err: Exception | None = None
        if os.name == "nt":
            launched, err = self._launch_wmi(app.exe_path, cwd=cwd, minimized=minimized)
            last_err = err
        if not launched:
            launched, err = self._launch_popen(app.exe_path, cwd=cwd, minimized=minimized)
            last_err = err

        if not launched:
            return {
                "started": False,
                "reason": "launch_failed",
                "ready": False,
                "running": False,
                "error": str(last_err),
            }

        time.sleep(0.8)
        ready = self.wait_ready(key, timeout=timeout)
        api_ok, api_err = self.is_api_ready(key) if ready else (False, None)
        return {
            "started": True,
            "ready": ready,
            "api_ok": api_ok,
            "api_error": api_err,
            "running": self.is_running(key),
            "timeout": not ready,
        }

    @staticmethod
    def _launch_wmi(
        exe_path: str,
        *,
        cwd: str,
        minimized: bool = True,
    ) -> tuple[bool, Exception | None]:
        """用 WMI Win32_Process.Create 脱离式启动 exe（环境变量传参零注入风险 + 正确工作目录 + 不抢焦点）。"""
        ps = (
            "$ErrorActionPreference='Stop';"
            "$exe = $env:_PS_LAUNCH_EXE;"
            "$cwd = $env:_PS_LAUNCH_CWD;"
            "$cmd = '\"' + $exe + '\"';"
            "$si = ([wmiclass]'Win32_ProcessStartup').CreateInstance();"
            "if ($env:_PS_LAUNCH_MIN -eq '1') { $si.ShowWindow = 7 };"
            "$r = ([wmiclass]'Win32_Process').Create($cmd, $cwd, $si);"
            "if ($r.ReturnValue -eq 0) { exit 0 } else { Write-Error \"WMI ReturnValue=$($r.ReturnValue)\"; exit 1 }"
        )
        env = dict(os.environ)
        env["_PS_LAUNCH_EXE"] = exe_path
        env["_PS_LAUNCH_CWD"] = cwd
        env["_PS_LAUNCH_MIN"] = "1" if minimized else "0"
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
            )
            if out.returncode == 0:
                return True, None
            return False, RuntimeError((out.stderr or out.stdout or "WMI 启动失败").strip())
        except Exception as e:  # noqa: BLE001
            return False, e

    @staticmethod
    def _launch_popen(
        exe_path: str,
        *,
        cwd: str,
        minimized: bool = True,
    ) -> tuple[bool, Exception | None]:
        """回退使用 Popen 启动：显式隔离标准输入输出管道（防止污染/卡死 MCP stdio）并支持静默窗口。"""
        attempts: list[int] = (
            [_DETACHED | _NEW_GROUP | _BREAKAWAY, _DETACHED | _NEW_GROUP]
            if os.name == "nt"
            else [0]
        )
        last_err: Exception | None = None
        for flags in attempts:
            try:
                kwargs: dict[str, Any] = {
                    "cwd": cwd,
                    "close_fds": True,
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    if flags:
                        kwargs["creationflags"] = flags
                    if minimized:
                        si = subprocess.STARTUPINFO()
                        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        si.wShowWindow = _SW_SHOWMINNOACTIVE
                        kwargs["startupinfo"] = si
                subprocess.Popen([exe_path], **kwargs)
                return True, None
            except Exception as e:  # noqa: BLE001
                last_err = e
        return False, last_err

    def wait_ready(self, key: str, timeout: float = 25.0, interval: float = 0.5) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_reachable(key):
                return True
            time.sleep(interval)
        return self.is_reachable(key)

    @staticmethod
    def _kill(name: str) -> dict[str, Any]:
        """终止单个进程名，识别权限不足（Access is denied / 拒绝访问）。"""
        base = name.removesuffix(".exe")
        if os.name == "nt":
            try:
                out = subprocess.run(
                    ["taskkill", "/IM", f"{base}.exe", "/T", "/F"],
                    capture_output=True,
                    timeout=12,
                )
                msg = (_decode_console_bytes(out.stderr) or _decode_console_bytes(out.stdout)).strip()
                lower = msg.lower()
                denied = ("拒绝访问" in msg) or ("access is denied" in lower)
                return {"process": base, "returncode": out.returncode, "permission_denied": denied, "message": msg}
            except Exception as e:  # noqa: BLE001
                return {"process": base, "returncode": -1, "permission_denied": False, "message": str(e)}
        else:
            try:
                out = subprocess.run(["pkill", "-f", base], capture_output=True, text=True, timeout=10)
                msg = (out.stderr or out.stdout or "").strip()
                denied = "operation not permitted" in msg.lower() or "permission denied" in msg.lower()
                return {"process": base, "returncode": out.returncode, "permission_denied": denied, "message": msg}
            except Exception as e:  # noqa: BLE001
                return {"process": base, "returncode": -1, "permission_denied": False, "message": str(e)}

    def stop_app(
        self,
        key: str,
        grace: float = 4.0,
        *,
        clean_system_proxy: bool = True,
    ) -> dict[str, Any]:
        app = self._app(key)
        names = app.all_process_names()
        if not names:
            return {"stopped": False, "reason": "no_process_name", "error": f"[{key}] 未配置进程名"}

        was_running = bool(find_processes(names))
        was_reachable = self.is_reachable(key)
        if not was_running and not was_reachable:
            return {"stopped": True, "already_stopped": True, "still_running": []}

        kill_details = [self._kill(n) for n in names]
        any_denied = any(d.get("permission_denied") for d in kill_details)

        # 等待所有目标进程退出且 controller 端口释放
        deadline = time.time() + grace
        still_procs: list[str] = []
        port_still_open = False
        while time.time() < deadline:
            alive_objs = find_processes(names)
            still_procs = sorted({(p.get("Name") or "").removesuffix(".exe") for p in alive_objs})
            port_still_open = self.is_reachable(key)
            if not still_procs and not port_still_open:
                break
            time.sleep(0.3)

        stopped = (not still_procs) and (not port_still_open)
        result: dict[str, Any] = {
            "stopped": stopped,
            "still_running": still_procs,
            "port_still_open": port_still_open,
        }
        if not stopped:
            if any_denied:
                result["permission_denied"] = True
                result["error"] = (
                    f"无法停止 {app.name}（进程 {', '.join(still_procs) or app.controller} 拒绝访问）："
                    "该客户端或系统服务内核正以管理员/SYSTEM 权限运行，请以管理员身份运行本工具，或先手动退出客户端。"
                )
            elif port_still_open and not still_procs:
                result["error"] = (
                    f"{app.name} 主进程已退出，但控制器端口 {app.controller} 仍被占用（可能开启了系统服务模式内核），无法安全切换。"
                )
            else:
                result["error"] = f"{app.name} 仍有残留进程未能退出：{', '.join(still_procs)}"
            return result

        # 若确实关闭了一个运行中的客户端，且当前没有任何其它代理客户端在线，检查并清理残留死端口系统代理
        if clean_system_proxy and (was_running or was_reachable):
            any_other_alive = any(
                self.is_running(k) for k in self.config.apps if k != key
            )
            if not any_other_alive:
                sp_clean = cleanup_dead_local_system_proxy(probe_port)
                if sp_clean.get("cleaned"):
                    result["system_proxy_cleaned"] = True
                    result["cleaned_proxy_server"] = sp_clean.get("previous_server")

        return result

    def stop_all(self, *, clean_system_proxy: bool = True) -> dict[str, Any]:
        """停止所有已配置的代理软件并清理残留系统代理。"""
        actions: list[dict[str, Any]] = []
        all_ok = True
        errors: list[str] = []
        for key in list(self.config.apps):
            if self.is_running(key) or self.is_reachable(key):
                r = self.stop_app(key, clean_system_proxy=False)
                actions.append({"app": key, **r})
                if not r.get("stopped"):
                    all_ok = False
                    if r.get("error"):
                        errors.append(str(r["error"]))

        sp_clean: dict[str, Any] = {"cleaned": False}
        if clean_system_proxy and all_ok:
            sp_clean = cleanup_dead_local_system_proxy(probe_port)

        res: dict[str, Any] = {
            "ok": all_ok,
            "actions": actions,
            "system_proxy_cleaned": bool(sp_clean.get("cleaned")),
        }
        if sp_clean.get("previous_server"):
            res["cleaned_proxy_server"] = sp_clean["previous_server"]
        if errors:
            res["error"] = "；".join(errors)
        return res

    # ------------------------------------------------------------------ #
    # 互斥切换（带前置校验 + 严禁双开 + 失败自动回滚）
    # ------------------------------------------------------------------ #
    def switch_app(
        self,
        target: str,
        timeout: float = 25.0,
        *,
        rollback_on_failure: bool = True,
        minimized: bool = True,
    ) -> dict[str, Any]:
        """停止其它所有软件，启动并等待 target 就绪。幂等且保证严格互斥。"""
        self._app(target)
        result: dict[str, Any] = {"target": target, "actions": []}

        others_active = [
            k for k in self.config.apps
            if k != target and (self.is_running(k) or self.is_reachable(k))
        ]
        previous_active = others_active[0] if others_active else None

        # 1. 若目标软件已就绪且没有其它冲突软件运行，直接幂等返回
        if not others_active and self.is_gui_running(target) and self.is_reachable(target):
            result["already_active"] = True
            result["ready"] = True
            return result

        # 2. 前置校验：在杀掉当前可用代理前，必须先确认目标具备启动条件！
        can_launch, preflight_err = self.validate_can_launch(target)
        if not can_launch:
            result["ready"] = False
            result["error"] = preflight_err
            return result

        # 3. 停止所有其它软件（即使 target 已就绪，也必须清掉并存冲突软件）
        for key in others_active:
            r = self.stop_app(key, clean_system_proxy=False)
            result["actions"].append({"action": "stop", "app": key, **r})
            if not r.get("stopped"):
                result["ready"] = False
                result["error"] = r.get("error") or f"停止冲突软件 {key} 失败，已中止切换以避免双代理冲突"
                return result

        # 4. 启动目标软件
        if self.is_gui_running(target) and self.is_reachable(target):
            result["ready"] = True
            result["cleaned_conflicts"] = others_active
            return result

        start_res = self.start_app(target, timeout=timeout, minimized=minimized)
        result["actions"].append({"action": "start", "app": target, **start_res})
        ready = bool(start_res.get("ready", False))
        result["ready"] = ready

        if not ready:
            err_msg = start_res.get("error") or f"切换到 {self._app(target).name} 后 controller 未就绪"
            # 若目标进程根本没能成功存活，且之前有正常运行的代理，自动回滚恢复原代理防断网
            if rollback_on_failure and previous_active and not start_res.get("running"):
                self.stop_app(target, clean_system_proxy=False)
                rb = self.start_app(previous_active, timeout=20.0, minimized=minimized)
                result["rollback"] = {"app": previous_active, **rb}
                err_msg += f"（已自动回滚恢复原代理 {self._app(previous_active).name}）"
            else:
                # 若没有任何软件在线，确保系统代理不指向已关闭端口
                if not any(self.is_running(k) for k in self.config.apps):
                    cleanup_dead_local_system_proxy(probe_port)
            result["error"] = err_msg

        return result

    # ------------------------------------------------------------------ #
    # 综合：拿到当前活跃 app 的 controller
    # ------------------------------------------------------------------ #
    def require_active_controller(self, app: str | None = None) -> tuple[str, MihomoController]:
        """返回 (app_key, controller)；app 为 None 时取当前活跃软件。"""
        key = app or self.get_active_app()
        if not key:
            raise ControllerError(
                "没有可连接的代理软件。请先运行 switch-app 启动一个，或在 config.json 中配置。"
            )
        if key not in self.config.apps:
            raise ControllerError(
                f"未知的代理软件：{key}（已配置：{', '.join(self.config.apps)}）"
            )
        if not self.is_reachable(key):
            raise ControllerError(
                f"{self._app(key).name} 的 controller 不可达（{self._app(key).controller}）。"
                "请确认软件正在运行且已开启 External Controller（可运行 enable-controller 开启）。"
            )
        return key, self.controller_for(key)
