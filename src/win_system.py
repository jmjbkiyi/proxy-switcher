"""Windows 底层高性能进程检测与系统代理（WinINET）管理。

1. 进程扫描优先采用 Win32 Toolhelp 快照（ctypes 直调 kernel32，< 5ms，零子进程开销），
   彻底取代原先每次耗费 1.5~2 秒的 PowerShell Get-CimInstance 冷启动。
2. 系统代理检查与死端口自愈：当 taskkill /F 强杀代理客户端后，若注册表仍残留指向已关闭本地端口的
   ProxyEnable=1，自动关闭系统代理并通知 WinINET 立即刷新，防止全机断网。
"""
from __future__ import annotations

import csv
import io
import os
import re
import subprocess
from typing import Any, Callable


# --------------------------------------------------------------------------- #
# Win32 Toolhelp 高速进程快照（Windows < 5ms）
# --------------------------------------------------------------------------- #
def _win32_snapshot_processes(need_exe_path: bool = False) -> list[dict[str, Any]] | None:
    """使用 Win32 CreateToolhelp32Snapshot 枚举进程；异常时返回 None 交由上层回退。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        CreateToolhelp32Snapshot = kernel32.CreateToolhelp32Snapshot
        CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        CreateToolhelp32Snapshot.restype = wintypes.HANDLE

        Process32FirstW = kernel32.Process32FirstW
        Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        Process32FirstW.restype = wintypes.BOOL

        Process32NextW = kernel32.Process32NextW
        Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        Process32NextW.restype = wintypes.BOOL

        OpenProcess = kernel32.OpenProcess
        OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        OpenProcess.restype = wintypes.HANDLE

        QueryFullProcessImageNameW = kernel32.QueryFullProcessImageNameW
        QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        QueryFullProcessImageNameW.restype = wintypes.BOOL

        CloseHandle = kernel32.CloseHandle
        CloseHandle.argtypes = [wintypes.HANDLE]
        CloseHandle.restype = wintypes.BOOL

        snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE or not snap:
            return None

        results: list[dict[str, Any]] = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                name = str(entry.szExeFile)
                exe_path = ""
                if need_exe_path and pid > 4:
                    hproc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                    if hproc:
                        try:
                            buf_len = wintypes.DWORD(1024)
                            buf = ctypes.create_unicode_buffer(1024)
                            if QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
                                exe_path = buf.value
                        finally:
                            CloseHandle(hproc)
                results.append({
                    "Name": name,
                    "ProcessId": pid,
                    "ExecutablePath": exe_path,
                })
                ok = Process32NextW(snap, ctypes.byref(entry))
        finally:
            CloseHandle(snap)
        return results
    except Exception:
        return None


def _tasklist_processes() -> list[dict[str, Any]]:
    """使用 tasklist.exe 快速列出进程（~30ms，作为 Win32 API 的可靠回退）。"""
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return []
        results: list[dict[str, Any]] = []
        for row in csv.reader(io.StringIO(out.stdout)):
            if len(row) >= 2:
                try:
                    pid = int(row[1])
                except ValueError:
                    pid = 0
                results.append({"Name": row[0], "ProcessId": pid, "ExecutablePath": ""})
        return results
    except Exception:
        return []


def _posix_processes() -> list[dict[str, Any]]:
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        results: list[dict[str, Any]] = []
        for line in out.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                results.append({
                    "Name": os.path.basename(parts[1]),
                    "ProcessId": int(parts[0]) if parts[0].isdigit() else 0,
                    "ExecutablePath": parts[1] if parts[1].startswith("/") else "",
                })
        return results
    except Exception:
        return []


def find_processes_fast(names: list[str], *, need_exe_path: bool = False) -> list[dict[str, Any]]:
    """查找进程名（不区分大小写，忽略 .exe 后缀）匹配的运行中进程。"""
    targets = {n.strip().lower().removesuffix(".exe") for n in names if n and n.strip()}
    if not targets:
        return []

    if os.name == "nt":
        all_procs = _win32_snapshot_processes(need_exe_path=False)
        if all_procs is None:
            all_procs = _tasklist_processes()
        matched = [
            p for p in all_procs
            if (p.get("Name") or "").lower().removesuffix(".exe") in targets
        ]
        if matched and need_exe_path:
            # 仅针对命中的极少数进程查完整路径，更快更省句柄
            with_paths = _win32_snapshot_processes(need_exe_path=True)
            if with_paths is not None:
                by_pid = {p["ProcessId"]: p.get("ExecutablePath") or "" for p in with_paths}
                for m in matched:
                    m["ExecutablePath"] = by_pid.get(m["ProcessId"], "")
        return matched

    all_procs = _posix_processes()
    return [
        p for p in all_procs
        if (p.get("Name") or "").lower().removesuffix(".exe") in targets
    ]


# --------------------------------------------------------------------------- #
# Windows 系统代理（WinINET）读取与死代理清理
# --------------------------------------------------------------------------- #
_INET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def get_system_proxy() -> dict[str, Any]:
    """读取当前用户系统代理状态（非 Windows 返回不支持标记）。"""
    if os.name != "nt":
        return {"supported": False, "enabled": False, "server": "", "override": ""}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INET_SETTINGS_KEY, 0, winreg.KEY_READ) as key:
            def _q(val_name: str, default: Any) -> Any:
                try:
                    v, _ = winreg.QueryValueEx(key, val_name)
                    return v
                except FileNotFoundError:
                    return default

            enabled = bool(_q("ProxyEnable", 0))
            server = str(_q("ProxyServer", "") or "")
            override = str(_q("ProxyOverride", "") or "")
            pac = str(_q("AutoConfigURL", "") or "")
            return {
                "supported": True,
                "enabled": enabled,
                "server": server,
                "override": override,
                "pac_url": pac,
            }
    except Exception as e:
        return {"supported": True, "enabled": False, "server": "", "error": str(e)}


def _refresh_wininet() -> None:
    """通知 WinINET 立即刷新系统代理设置（无需重启浏览器）。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        INTERNET_OPTION_SETTINGS_CHANGED = 39
        INTERNET_OPTION_REFRESH = 37
        wininet = ctypes.WinDLL("wininet", use_last_error=True)
        wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
        wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)
    except Exception:
        pass


def disable_system_proxy() -> bool:
    """关闭 Windows 系统代理（ProxyEnable = 0）并刷新 WinINET。"""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INET_SETTINGS_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
        _refresh_wininet()
        return True
    except Exception:
        return False


def parse_loopback_proxy_endpoints(server: str) -> list[tuple[str, int]]:
    """从 ProxyServer 字符串（如 '127.0.0.1:7897' 或 'http=127.0.0.1:7897;https=127.0.0.1:7897'）
    提取指向本机回环地址的 (host, port) 列表。若包含非本机远程代理则返回空列表（不误触企业代理）。
    """
    if not server or not server.strip():
        return []
    endpoints: list[tuple[str, int]] = []
    parts = [p.strip() for p in server.split(";") if p.strip()]
    for part in parts:
        if "=" in part:
            _, _, part = part.partition("=")
        part = re.sub(r"^[a-zA-Z0-9+.-]+://", "", part.strip()).rstrip("/")
        m_v6 = re.match(r"^\[([^\]]+)\]:(\d+)$", part)
        m_v4 = re.match(r"^([^:]+):(\d+)$", part)
        if m_v6:
            host, port = m_v6.group(1), int(m_v6.group(2))
        elif m_v4:
            host, port = m_v4.group(1), int(m_v4.group(2))
        else:
            return []
        if host.lower() not in ("127.0.0.1", "localhost", "::1"):
            # 含非本地回环地址（如公司代理服务器），绝不自动篡改
            return []
        if (host, port) not in endpoints:
            endpoints.append((host, port))
    return endpoints


def cleanup_dead_local_system_proxy(probe_port_fn: Callable[[str, int], bool]) -> dict[str, Any]:
    """若系统代理开启且指向已关闭的本机回环端口，自动关闭系统代理防断网。"""
    sp = get_system_proxy()
    if not sp.get("supported") or not sp.get("enabled"):
        return {"cleaned": False}
    server = sp.get("server") or ""
    endpoints = parse_loopback_proxy_endpoints(server)
    if not endpoints:
        return {"cleaned": False}
    # 只要任一回环代理端口仍在监听，就不清理
    if any(probe_port_fn(h, p) for h, p in endpoints):
        return {"cleaned": False, "active_server": server}
    ok = disable_system_proxy()
    return {"cleaned": ok, "previous_server": server}


# --------------------------------------------------------------------------- #
# Windows 键鼠空闲时长检测（人在电脑旁零打扰，离开后自动接管）
# --------------------------------------------------------------------------- #
def get_user_idle_seconds() -> float | None:
    """返回距离用户最后一次键鼠输入的秒数；非 Windows 或无交互桌面时返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("dwTime", wintypes.DWORD),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wintypes.BOOL
        kernel32.GetTickCount.argtypes = []
        kernel32.GetTickCount.restype = wintypes.DWORD

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        now_tick = int(kernel32.GetTickCount())
        elapsed_ms = (now_tick - int(lii.dwTime)) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return None
