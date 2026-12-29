"""配置加载、校验、环境探测与自动发现。

配置文件优先级：用户目录 ~/.proxy-switcher/config.json > 项目目录 config.json。
自动发现会从 Clash Verge / FlClash 的配置文件、注册表与运行进程中读取 controller、secret、套餐等，
尽量让用户开箱即用；找不到的字段留空，由 init / 手动编辑补全。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

from .utils import (
    atomic_write_text,
    check_file_accessible,
    normalize_controller_url,
    read_text_utf8,
    redact_secrets,
    safe_exists,
    safe_is_file,
    split_controller_url,
)
from .win_system import find_processes_fast

APP_DIR = Path(__file__).resolve().parent.parent
PROJECT_CONFIG = APP_DIR / "config.json"
USER_CONFIG = Path.home() / ".proxy-switcher" / "config.json"

# 常见 external-controller 端口（用于探测）
COMMON_PORTS = [9090, 9097, 9091, 9099]

# 已知客户端的伴随内核进程（确保停止时不会遗留服务模式/子进程内核抢占端口和 TUN）
DEFAULT_EXTRA_PROCESSES: dict[str, list[str]] = {
    "flclash": ["FlClashCore"],
    "clash-verge": ["verge-mihomo", "verge-mihomo-alpha", "clash-meta"],
}


class ConfigError(Exception):
    """配置文件格式或内容错误。"""


# --------------------------------------------------------------------------- #
# 无人值守断网自愈守护（Watchdog）默认配置
# --------------------------------------------------------------------------- #
DEFAULT_WATCHDOG_CONFIG: dict[str, Any] = {
    "interval_sec": 15,                # 巡检间隔（秒）
    "fail_threshold": 3,               # 连续失败多少次触发自愈（防抖）
    "cooldown_sec": 180,               # L2/L3 重型自愈后的冷却时间（秒，指数退避上限 1800）
    "only_when_idle_sec": 180,         # 键鼠空闲超过多少秒才允许自动自愈（0 表示全天候接管，默认 3 分钟）
    "probe_url": "https://www.gstatic.com/generate_204",
    "backup_probe_url": "https://cp.cloudflare.com/generate_204",
    "domestic_canary_urls": [
        "http://connect.rom.miui.com/generate_204",
        "http://wifi.vivo.com.cn/generate_204",
    ],
    "enable_sub_sync": True,           # 是否允许 L1.5 拉取最新订阅配置
    "sync_all_on_recovery": True,      # 超时重新找到可用节点后，是否立即静默同步所有订阅
    "sync_cooldown_sec": 600,          # 同一订阅两次自动同步的最小间隔（秒，默认 10 分钟）
    "enable_sub_failover": True,       # 是否允许 L2 跨订阅切换
    "enable_escape_hatch": True,       # 是否允许 L3 终极保命降级
    "restore_global_after_emergency": False,  # 逃生舱恢复后是否自动重开 Global（默认保持 rule 安全态）
}

# TUN 路由救生白名单默认值：保留 Tailscale / CGNAT 直连救生通道
DEFAULT_TUN_EXCLUDE_CIDRS: list[str] = ["100.64.0.0/10"]


def _merge_watchdog_defaults(raw: Any) -> dict[str, Any]:
    """把用户配置的 watchdog 字段合并到默认值上，并对关键字段做类型纠正，缺省也能直接运行。"""
    out: dict[str, Any] = dict(DEFAULT_WATCHDOG_CONFIG)
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[k] = v
    for int_key in (
        "interval_sec",
        "fail_threshold",
        "cooldown_sec",
        "only_when_idle_sec",
        "sync_cooldown_sec",
    ):
        try:
            out[int_key] = max(0, int(out[int_key]))
        except (TypeError, ValueError):
            out[int_key] = DEFAULT_WATCHDOG_CONFIG[int_key]
    if not isinstance(out.get("domestic_canary_urls"), list):
        out["domestic_canary_urls"] = list(DEFAULT_WATCHDOG_CONFIG["domestic_canary_urls"])
    for bool_key in (
        "enable_sub_sync",
        "sync_all_on_recovery",
        "enable_sub_failover",
        "enable_escape_hatch",
        "restore_global_after_emergency",
    ):
        out[bool_key] = bool(out.get(bool_key, DEFAULT_WATCHDOG_CONFIG[bool_key]))
    return out


def config_path() -> Path:
    """返回当前应使用的配置文件路径（用户级优先）。"""
    return USER_CONFIG if safe_exists(USER_CONFIG) else PROJECT_CONFIG


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
class AppConfig:
    """单个代理软件的连接与进程信息。"""

    def __init__(self, key: str, data: dict[str, Any]):
        self.key = key
        self.name: str = data.get("name") or key
        raw_ctrl = (data.get("controller") or "").strip()
        default_port = 9097 if key == "clash-verge" else 9090
        self.controller: str = (
            normalize_controller_url(raw_ctrl, default_port=default_port) if raw_ctrl else ""
        )
        self.secret: str = str(data.get("secret") or "")
        self.exe_path: str = str(data.get("exe_path") or "")
        self.process_name: str = str(data.get("process_name") or "")
        self.config_dir: str = str(data.get("config_dir") or "")

        configured_extra = list(data.get("extra_processes") or [])
        default_extra = DEFAULT_EXTRA_PROCESSES.get(key, [])
        # 若未显式传入 extra_processes，自动补齐已知伴随内核进程；若已传入则去重合并默认内核名
        merged_extra: list[str] = []
        for proc in configured_extra + default_extra:
            if proc and proc not in merged_extra:
                merged_extra.append(proc)
        self.extra_processes: list[str] = merged_extra

    def all_process_names(self) -> list[str]:
        names = [self.process_name] + list(self.extra_processes)
        out: list[str] = []
        for n in names:
            if n and n not in out:
                out.append(n)
        return out

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "controller": self.controller,
            "secret": self.secret,
            "exe_path": self.exe_path,
            "process_name": self.process_name,
            "config_dir": self.config_dir,
        }
        if self.extra_processes:
            d["extra_processes"] = self.extra_processes
        return d


class Config:
    def __init__(self, data: dict[str, Any]):
        self.raw = data
        self.apps: dict[str, AppConfig] = {
            k: AppConfig(k, v) for k, v in (data.get("apps") or {}).items() if isinstance(v, dict)
        }
        self.subscriptions: dict[str, dict[str, Any]] = dict(data.get("subscriptions") or {})
        self.default_group: str = str(data.get("default_group") or "PROXY")
        # TUN 路由救生白名单：仅当用户显式配置时使用其值（允许空列表禁用），否则采用默认值
        raw_tun_excl = data.get("tun_exclude_cidrs")
        if isinstance(raw_tun_excl, list):
            self.tun_exclude_cidrs: list[str] = [str(x) for x in raw_tun_excl if str(x).strip()]
        else:
            self.tun_exclude_cidrs = list(DEFAULT_TUN_EXCLUDE_CIDRS)
        # 无人值守断网自愈守护配置
        self.watchdog: dict[str, Any] = _merge_watchdog_defaults(data.get("watchdog"))

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        p = Path(path) if path else config_path()
        if not safe_exists(p):
            return cls({})
        text = read_text_utf8(p)
        if text is None or not text.strip():
            return cls({})
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ConfigError(f"配置文件 JSON 格式错误（{p}）：{e}") from e
        if not isinstance(data, dict):
            raise ConfigError(f"配置文件根节点必须是 JSON 对象（{p}）")
        return cls(data)

    def save(self, path: str | Path | None = None) -> Path:
        p = Path(path) if path else config_path()
        content = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(p, content, backup_suffix=".bak")
        return p

    def to_dict(self) -> dict[str, Any]:
        return {
            "apps": {k: v.to_dict() for k, v in self.apps.items()},
            "subscriptions": self.subscriptions,
            "default_group": self.default_group,
            "tun_exclude_cidrs": list(self.tun_exclude_cidrs),
            "watchdog": dict(self.watchdog),
        }

    def to_redacted_dict(self) -> dict[str, Any]:
        """返回对 secret 脱敏后的配置字典（安全用于日志与大模型上下文）。"""
        return redact_secrets(self.to_dict())

    def warnings(self) -> list[str]:
        """返回配置中的问题提示（不致命，但影响功能）。"""
        out: list[str] = []
        if not self.apps:
            out.append("未配置任何代理软件，请先运行 `init` 或手动编辑 config.json")
        for key, app in self.apps.items():
            if not app.controller:
                out.append(f"[{key}] 缺少 controller 地址")
            if not app.secret:
                out.append(f"[{key}] 缺少 secret（部分接口可能 401；Clash Verge 默认 secret 为 set-your-secret）")
            if app.exe_path:
                ok_exe, exe_err = check_file_accessible(app.exe_path)
                if not ok_exe:
                    out.append(f"[{key}] exe_path 不可用：{exe_err}")
        if self.default_group.upper() == "GLOBAL":
            out.append(
                "default_group 当前设为 GLOBAL：在 rule 模式下 GLOBAL 组不参与规则分流，"
                "工具已自动在 rule 模式下忽略该值并智能匹配主代理组，建议改为 PROXY。"
            )
        return out


# --------------------------------------------------------------------------- #
# 底层探测工具
# --------------------------------------------------------------------------- #
def probe_port_detail(host: str, port: int, timeout: float = 0.5) -> tuple[bool, str | None]:
    """探测 TCP 端口是否可连接，返回 (reachable, block_reason)。

    区分正常『端口未监听』(WinError 10061) 与『Agent 沙箱/防火墙拦截回环套接字』(PermissionError / WinError 10013)。
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except PermissionError as e:
        return False, f"当前沙箱/防火墙禁止访问本地网络套接字（{e}），请在非沙箱模式运行或通过宿主 MCP Server 调用"
    except OSError as e:
        if getattr(e, "winerror", None) == 10013:
            return False, f"当前沙箱/防火墙禁止访问本地网络套接字（{e}），请在非沙箱模式运行或通过宿主 MCP Server 调用"
        return False, None


def probe_port(host: str, port: int, timeout: float = 0.5) -> bool:
    """探测 TCP 端口是否可连接。"""
    ok, _ = probe_port_detail(host, port, timeout=timeout)
    return ok


def _split_controller(url: str) -> tuple[str, int]:
    """兼容旧接口：从 controller URL 拆出 (host, port)。"""
    return split_controller_url(url, default_port=9090)


def _ps_json(command: str, env_extra: dict[str, str] | None = None) -> list[dict]:
    """执行 PowerShell 命令并解析 JSON 输出（仅用于冷路径兜底）。"""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=env,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return []
        data = json.loads(out.stdout)
        if isinstance(data, dict):
            return [data]
        return data if isinstance(data, list) else []
    except Exception:
        return []


def find_processes(names: list[str], *, need_exe_path: bool = False) -> list[dict]:
    """返回匹配进程名（不含扩展名）的进程列表。

    默认使用毫秒级 Win32 快照（< 15ms）；仅当需要 ExecutablePath 且 Win32 因跨权限未取到时才回退 CIM。
    """
    clean_names = [n.strip().removesuffix(".exe") for n in names if n and n.strip()]
    if not clean_names:
        return []
    hits = find_processes_fast(clean_names, need_exe_path=need_exe_path)
    if need_exe_path and hits and not any(h.get("ExecutablePath") for h in hits) and os.name == "nt":
        # 仅在极少数高权限进程需要路径时回退一次安全的环境变量传参 PowerShell 查询
        ps = (
            "$targets = $env:_PS_PROC_NAMES -split '\\|';"
            "Get-CimInstance Win32_Process | "
            "Where-Object { ($_.Name -replace '\\.exe$','') -in $targets } | "
            "Select-Object Name,ProcessId,ExecutablePath | ConvertTo-Json -Compress"
        )
        cim_hits = _ps_json(ps, {"_PS_PROC_NAMES": "|".join(clean_names)})
        if cim_hits:
            return cim_hits
    return hits


def find_exe(patterns: list[str]) -> str:
    """在常见安装根目录中搜索第一个匹配 glob 的 exe，返回路径或空串。"""
    roots: list[Path] = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        v = os.environ.get(env)
        if v:
            roots.append(Path(v))
    sys_drive = os.environ.get("SystemDrive", "C:")
    roots.extend([
        Path(f"{sys_drive}/Apps"),
        Path("D:/Apps"),
        Path("D:/Program Files"),
        Path("D:/Program Files (x86)"),
    ])
    seen: set[str] = set()
    for root in roots:
        key = str(root).lower()
        if key in seen or not safe_exists(root):
            continue
        seen.add(key)
        for pat in patterns:
            try:
                hits = list(root.glob(pat))
            except Exception:
                continue
            for h in hits:
                if safe_is_file(h):
                    return str(h)
    return ""


def find_exe_from_uninstall_registry(exe_filename: str) -> str:
    """从 Windows 卸载注册表快速查找目标软件安装目录下的 exe（毫秒级）。"""
    if os.name != "nt":
        return ""
    try:
        import winreg

        target_lower = exe_filename.lower()
        roots = [
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        for hive, subkey in roots:
            try:
                with winreg.OpenKey(hive, subkey) as k:
                    count, _, _ = winreg.QueryInfoKey(k)
                    for i in range(count):
                        try:
                            name = winreg.EnumKey(k, i)
                            with winreg.OpenKey(k, name) as item:
                                for field in ("DisplayIcon", "InstallLocation"):
                                    try:
                                        val, _ = winreg.QueryValueEx(item, field)
                                    except FileNotFoundError:
                                        continue
                                    s = str(val or "").strip().strip('"')
                                    if "," in s and s.lower().split(",", 1)[0].endswith(".exe"):
                                        s = s.split(",", 1)[0].strip().strip('"')
                                    if not s:
                                        continue
                                    p = Path(s)
                                    if p.name.lower() == target_lower and safe_is_file(p):
                                        return str(p)
                                    cand = p / exe_filename
                                    if safe_is_file(cand):
                                        return str(cand)
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass
    return ""


def find_exe_from_shortcuts(keyword: str) -> str:
    """从开始菜单快捷方式(.lnk)解析目标 exe，匹配 keyword（通过环境变量传参防注入）。"""
    if os.name != "nt" or not keyword:
        return ""
    ps = (
        "$kw = $env:_PS_SHORTCUT_KW;"
        "$ws = New-Object -ComObject WScript.Shell;"
        "$dirs = @(\"$env:APPDATA\\Microsoft\\Windows\\Start Menu\","
        "\"$env:ProgramData\\Microsoft\\Windows\\Start Menu\");"
        "foreach($d in $dirs){if(Test-Path $d){"
        "Get-ChildItem $d -Recurse -Filter *.lnk -ErrorAction SilentlyContinue | "
        "ForEach-Object{$t=$ws.CreateShortcut($_.FullName).TargetPath;"
        "if($t -and $t.IndexOf($kw, [System.StringComparison]::OrdinalIgnoreCase) -ge 0){Write-Output $t}}}}"
    )
    env = dict(os.environ)
    env["_PS_SHORTCUT_KW"] = keyword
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
        for line in out.stdout.splitlines():
            line = line.strip()
            if line.lower().endswith(".exe") and safe_is_file(line):
                return line
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------- #
# 自动发现
# --------------------------------------------------------------------------- #
def _parse_simple_yaml(text: str) -> dict:
    """轻量解析扁平 key: value（用于 PyYAML 不可用时的兜底）。"""
    result: dict[str, Any] = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m and not line.startswith(" "):
            val = m.group(2).strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            result[m.group(1)] = val
    return result


def _load_yaml(path: Path) -> Any:
    text = read_text_utf8(path)
    if text is None:
        return None
    if yaml is not None:
        try:
            return yaml.safe_load(text)
        except Exception:
            return None
    return _parse_simple_yaml(text)


def _discover_clash_verge() -> dict | None:
    """发现 Clash Verge 的配置目录、controller、secret、套餐（支持 remote 与 local）。"""
    appdata = os.environ.get("APPDATA", "")
    candidates = [
        Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev",
        Path(appdata) / "io.github.clash-verge.clash-verge",
        Path(appdata) / "Clash Verge",
    ]
    config_dir = next((c for c in candidates if safe_exists(c)), None)
    exe = (
        _exe_from_process("clash-verge")
        or find_exe([
            "Clash Verge/clash-verge.exe",
            "Clash Verge Rev/clash-verge.exe",
            "clash-verge/clash-verge.exe",
            "*/clash-verge.exe",
        ])
        or find_exe_from_uninstall_registry("clash-verge.exe")
        or find_exe_from_shortcuts("clash-verge")
    )
    if not config_dir and not exe:
        return None

    cfg: dict[str, Any] = {
        "exe_path": exe,
        "config_dir": str(config_dir) if config_dir else "",
    }
    if not config_dir:
        return cfg

    # 优先从运行时生成的 clash-verge.yaml 读取实际生效的 external-controller 与 secret，回退 config.yaml
    ec_val = None
    secret_val = None
    for fname in ("clash-verge.yaml", "config.yaml"):
        data = _load_yaml(config_dir / fname)
        if not isinstance(data, dict):
            continue
        if not ec_val and data.get("external-controller"):
            ec_val = str(data["external-controller"]).strip()
        if secret_val is None and "secret" in data and data["secret"] is not None:
            s = str(data["secret"]).strip()
            if s:
                secret_val = s

    if ec_val:
        cfg["controller"] = normalize_controller_url(ec_val, default_port=9097)
    if secret_val:
        cfg["secret"] = secret_val

    # 从 profiles.yaml 读套餐（同时支持 remote 与 local 配置文件，排除 merge/script 增强项）
    subs: dict[str, dict] = {}
    current = None
    pdata = _load_yaml(config_dir / "profiles.yaml")
    if isinstance(pdata, dict):
        raw_cur = pdata.get("current")
        current = str(raw_cur).strip().strip("\"'") if raw_cur is not None else None
        for item in pdata.get("items") or []:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").lower()
            name = item.get("name")
            uid = item.get("uid")
            if itype in ("remote", "local") and name and uid:
                subs[str(name)] = {
                    "app": "clash-verge",
                    "profile": str(uid),
                }
    cfg["_subscriptions"] = subs
    cfg["_current_profile"] = current
    return cfg


def _discover_flclash() -> dict | None:
    """发现 FlClash 进程路径、配置目录、controller、secret、套餐（SQLite）与当前套餐。"""
    exe = (
        _exe_from_process("FlClash")
        or find_exe(["FlClash/FlClash.exe", "*/FlClash.exe"])
        or find_exe_from_uninstall_registry("FlClash.exe")
        or find_exe_from_shortcuts("FlClash")
    )

    appdata = os.environ.get("APPDATA", "")
    local = os.environ.get("LOCALAPPDATA", "")
    home = Path.home()
    cands = [
        Path(appdata) / "com.follow" / "clash",
        Path(appdata) / "fl.clash",
        Path(appdata) / "FlClash",
        Path(local) / "com.follow" / "clash",
        Path(local) / "fl.clash",
        home / "Documents" / "fl.clash",
    ]
    config_dir = ""
    if exe:
        base = Path(exe).parent
        for sub in ("", "..", "data"):
            d = (base / sub).resolve() if sub else base
            if safe_exists(d / "shared_preferences.json") or safe_exists(d / "database.sqlite"):
                config_dir = str(d)
                break
    if not config_dir:
        config_dir = next((str(c) for c in cands if safe_exists(c)), "")

    controller = "http://127.0.0.1:9090"
    secret = ""
    subs: dict[str, dict] = {}
    current = None
    if config_dir:
        cdir = Path(config_dir)
        # 1. 从运行时 config.yaml 读取
        data = _load_yaml(cdir / "config.yaml")
        if isinstance(data, dict):
            if data.get("external-controller"):
                controller = normalize_controller_url(str(data["external-controller"]), default_port=9090)
            if data.get("secret"):
                secret = str(data["secret"])
        # 2. 从 shared_preferences.json 的 patchClashConfig 兜底读取
        sp_patch = _flclash_patch_config(cdir / "shared_preferences.json")
        if sp_patch.get("external-controller") and controller == "http://127.0.0.1:9090":
            controller = normalize_controller_url(str(sp_patch["external-controller"]), default_port=9090)
        if not secret and sp_patch.get("secret"):
            secret = str(sp_patch["secret"])

        subs = _flclash_profiles_from_db(cdir / "database.sqlite")
        current = _flclash_current_profile(cdir / "shared_preferences.json")

    if not exe and not config_dir:
        return None
    return {
        "exe_path": exe,
        "config_dir": config_dir,
        "controller": controller,
        "secret": secret,
        "process_name": "FlClash",
        "extra_processes": list(DEFAULT_EXTRA_PROCESSES["flclash"]),
        "_subscriptions": subs,
        "_current_profile": current,
    }


def _flclash_patch_config(sp: Path) -> dict[str, Any]:
    text = read_text_utf8(sp)
    if not text:
        return {}
    try:
        data = json.loads(text)
        inner = data.get("flutter.config")
        if isinstance(inner, str):
            inner = json.loads(inner)
        if isinstance(inner, dict) and isinstance(inner.get("patchClashConfig"), dict):
            return inner["patchClashConfig"]
    except Exception:
        pass
    return {}


def _flclash_profiles_from_db(db: Path) -> dict[str, dict]:
    """从 FlClash 的 database.sqlite 读取套餐（id/label）。"""
    if not safe_exists(db):
        return {}
    out: dict[str, dict] = {}
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            cur = con.execute('SELECT id, label FROM profiles ORDER BY "order"')
            for pid, label in cur.fetchall():
                if pid is not None and label:
                    out[str(label)] = {"app": "flclash", "profile": str(pid)}
        finally:
            con.close()
    except Exception:
        return {}
    return out


def _flclash_current_profile(sp: Path) -> str | None:
    """从 FlClash shared_preferences.json 读取 currentProfileId。"""
    text = read_text_utf8(sp)
    if not text:
        return None
    try:
        data = json.loads(text)
        inner = data.get("flutter.config")
        if isinstance(inner, str):
            inner = json.loads(inner)
        pid = inner.get("currentProfileId") if isinstance(inner, dict) else None
        return str(pid) if pid is not None else None
    except Exception:
        return None


def auto_discover() -> dict:
    """综合自动发现，返回可直接写入 config.json 的 dict。"""
    apps: dict[str, Any] = {}
    subs: dict[str, Any] = {}

    cv = _discover_clash_verge()
    if cv:
        apps["clash-verge"] = {
            "name": "Clash Verge",
            "controller": cv.get("controller") or "http://127.0.0.1:9097",
            "secret": cv.get("secret") or "set-your-secret",
            "exe_path": cv.get("exe_path") or "",
            "process_name": "clash-verge",
            "config_dir": cv.get("config_dir") or "",
            "extra_processes": list(DEFAULT_EXTRA_PROCESSES["clash-verge"]),
        }
        subs.update(cv.get("_subscriptions") or {})

    fc = _discover_flclash()
    if fc:
        apps["flclash"] = {
            "name": "FlClash",
            "controller": fc.get("controller") or "http://127.0.0.1:9090",
            "secret": fc.get("secret") or "",
            "exe_path": fc.get("exe_path") or "",
            "process_name": fc.get("process_name") or "FlClash",
            "config_dir": fc.get("config_dir") or "",
            "extra_processes": fc.get("extra_processes") or list(DEFAULT_EXTRA_PROCESSES["flclash"]),
        }
        for name, sub in (fc.get("_subscriptions") or {}).items():
            key = name if name not in subs else f"{name} (FlClash)"
            subs[key] = sub

    return {
        "apps": apps,
        "subscriptions": subs,
        "default_group": "PROXY",
    }


def _exe_from_process(name: str) -> str:
    procs = find_processes([name], need_exe_path=True)
    for p in procs:
        if p.get("ExecutablePath"):
            return str(p["ExecutablePath"])
    return ""


def probe_environment(config: Config) -> list[dict]:
    """探测当前环境：每个 app 的 GUI 进程、伴随内核进程、controller 可达性与鉴权状态。"""
    results: list[dict] = []
    from .controller import ControllerAuthError, ControllerUnreachable, MihomoController

    for key, app in config.apps.items():
        host, port = split_controller_url(app.controller)
        gui_running = bool(find_processes([app.process_name])) if app.process_name else False
        core_running = bool(find_processes(app.extra_processes)) if app.extra_processes else False
        running = gui_running or core_running
        if app.controller:
            reachable, block_reason = probe_port_detail(host, port)
        else:
            reachable, block_reason = False, None

        version = None
        auth_ok: bool | None = None
        is_mihomo: bool | None = None
        error = block_reason

        if reachable:
            ctrl = MihomoController(app.controller, app.secret, timeout=2.5)
            try:
                version = ctrl.get_version()
                auth_ok = True
                is_mihomo = isinstance(version, dict) and ("version" in version or "meta" in version)
            except ControllerAuthError as e:
                auth_ok = False
                is_mihomo = True
                error = str(e)
            except ControllerUnreachable as e:
                reachable = False
                auth_ok = None
                error = str(e)
            except Exception as e:  # noqa: BLE001
                # 例如端口被其它非 Mihomo 服务占用返回 404，区分于 secret 错误
                auth_ok = None
                is_mihomo = False
                error = str(e)

        results.append({
            "app": key,
            "name": app.name,
            "process_running": running,
            "gui_running": gui_running,
            "core_running": core_running,
            "orphan_core": bool(core_running and not gui_running),
            "controller": app.controller,
            "controller_reachable": reachable,
            "sandbox_blocked": bool(block_reason),
            "secret_configured": bool(app.secret),
            "auth_ok": auth_ok,
            "is_mihomo": is_mihomo,
            "version": version,
            "error": error,
        })
    return results
