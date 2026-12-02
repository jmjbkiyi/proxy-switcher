"""一键开启 External Controller（本地 REST API）。

这是让「切节点 / 切模式 / 开关 TUN / 测速」可用的前置条件。仅监听 127.0.0.1，不对外暴露。

修复与保障：
- 严格遵守单客户端互斥：若当前正在使用另一个代理软件（如 Clash Verge），修改离线客户端（如 FlClash）配置时
  不会强行并发拉起第二个代理抢夺网卡，而是在下次切到该软件时自动生效。
- 写入前先停止目标客户端，防止其退出时回写覆盖配置；全部采用原子写入并保留 .bak 备份。
- 修复 patchClashConfig 为 null 时的崩溃、修复 --port 不落盘问题、防止覆盖用户已有有效 secret。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .config import Config, _load_yaml
from .utils import (
    atomic_write_text,
    check_file_accessible,
    normalize_controller_url,
    read_text_utf8,
    safe_exists,
    safe_is_file,
)

DEFAULT_FLCLASH_SECRET = "proxy-switcher-local"


def enable_flclash(
    config: Config,
    app_manager,
    secret: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    app = config.apps.get("flclash")
    if not app:
        return {"ok": False, "error": "未配置 flclash"}
    if not app.config_dir:
        return {"ok": False, "error": "FlClash 未发现 config_dir，无法自动开启"}

    eff_port = port or 9090
    eff_secret = secret or app.secret or DEFAULT_FLCLASH_SECRET
    sp = Path(app.config_dir) / "shared_preferences.json"
    ok_sp, sp_err = check_file_accessible(sp)
    if not ok_sp:
        return {"ok": False, "error": f"无法访问 FlClash 设置文件：{sp_err}"}

    controller_url = f"http://127.0.0.1:{eff_port}"
    result: dict[str, Any] = {
        "app": "flclash",
        "controller": controller_url,
        "secret": eff_secret,
    }

    was_running = app_manager.is_running("flclash") or app_manager.is_reachable("flclash")
    other_running = [
        k for k in config.apps
        if k != "flclash" and (app_manager.is_running(k) or app_manager.is_reachable(k))
    ]

    # 1. 若 FlClash 正在运行，必须先停止再改文件，否则退出时会被内存状态覆盖
    if was_running:
        stop = app_manager.stop_app("flclash", clean_system_proxy=False)
        result["stop"] = stop
        if not stop.get("stopped"):
            result["ok"] = False
            result["error"] = stop.get("error") or "FlClash 未能停止"
            return result

    # 2. 安全修改 shared_preferences.json（兼容 inner 或 patchClashConfig 为 null 的边界情况）
    try:
        raw_text = read_text_utf8(sp)
        if not raw_text:
            return {"ok": False, "error": f"读取 {sp} 为空"}
        data = json.loads(raw_text)
        inner = data.get("flutter.config")
        if isinstance(inner, str) and inner.strip():
            inner_obj = json.loads(inner)
        elif isinstance(inner, dict):
            inner_obj = inner
        else:
            inner_obj = {}
        if not isinstance(inner_obj, dict):
            inner_obj = {}

        patch = inner_obj.get("patchClashConfig")
        if not isinstance(patch, dict):
            patch = {}
        patch["external-controller"] = f"127.0.0.1:{eff_port}"
        patch["secret"] = eff_secret
        inner_obj["patchClashConfig"] = patch

        data["flutter.config"] = json.dumps(inner_obj, ensure_ascii=False, separators=(",", ":"))
        atomic_write_text(
            sp,
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            backup_suffix=".bak",
        )
        result["file_updated"] = True
    except Exception as e:  # noqa: BLE001
        result["ok"] = False
        result["error"] = f"写入 FlClash 设置失败：{e}"
        return result

    # 先同步内存中的 app 配置，方便后续 start_app 探测新端口与新 secret
    app.controller = controller_url
    app.secret = eff_secret

    # 3. 若当前另一个代理软件正在运行且 FlClash 原本未运行：绝不强行双开抢占网络！
    if other_running and not was_running:
        result["ok"] = True
        result["controller_ready"] = False
        result["deferred_until_start"] = True
        result["note"] = (
            f"检测到 {', '.join(other_running)} 正在运行，已将控制器配置写入 FlClash，"
            "下次切换到 FlClash 时自动生效（避免双代理并发冲突）。"
        )
        return result

    # 4. 若 FlClash 原本在运行（或当前没有任何其它代理且可执行文件存在），启动并严格校验控制器就绪
    if was_running or (app.exe_path and safe_is_file(app.exe_path)):
        start = app_manager.start_app("flclash", timeout=30, minimized=True)
        result["start"] = start
        ready = bool(start.get("ready", False))
        api_ok = bool(start.get("api_ok", False))
        result["controller_ready"] = ready and api_ok
        result["ok"] = ready and api_ok
        if not result["ok"]:
            result["error"] = (
                start.get("api_error")
                or start.get("error")
                or "重启 FlClash 后 External Controller 仍未就绪"
            )
        return result

    result["ok"] = True
    result["controller_ready"] = False
    result["deferred_until_start"] = True
    result["note"] = "配置已写入 FlClash，启动 FlClash 后即生效"
    return result


def enable_clash_verge(
    config: Config,
    app_manager,
    secret: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    app = config.apps.get("clash-verge")
    if not app:
        return {"ok": False, "error": "未配置 clash-verge"}
    if not app.config_dir:
        return {"ok": False, "error": "Clash Verge 未发现 config_dir"}

    cdir = Path(app.config_dir)
    verge = cdir / "verge.yaml"
    ok_vg, vg_err = check_file_accessible(verge)
    if not ok_vg:
        return {"ok": False, "error": f"无法访问 Clash Verge 设置文件：{vg_err}"}

    was_running = app_manager.is_running("clash-verge") or app_manager.is_reachable("clash-verge")

    # 1. 若 Clash Verge 正在运行，先停止再改配置文件，避免被客户端退出回写覆盖
    if was_running:
        stop = app_manager.stop_app("clash-verge", clean_system_proxy=False)
        if not stop.get("stopped"):
            return {
                "ok": False,
                "app": "clash-verge",
                "stop": stop,
                "error": stop.get("error") or "Clash Verge 未能停止，无法安全修改配置",
            }

    # 2. 更新 verge.yaml 开启 enable_external_controller
    text = read_text_utf8(verge) or ""
    new_verge = _set_yaml_scalar(text, "enable_external_controller", "true")
    file_updated = False
    if new_verge != text:
        atomic_write_text(verge, new_verge, backup_suffix=".bak")
        file_updated = True

    # 3. 读取或更新基础 config.yaml 的 external-controller 与 secret
    base_cfg_file = cdir / "config.yaml"
    if (port is not None or secret is not None) and safe_exists(base_cfg_file):
        base_text = read_text_utf8(base_cfg_file) or ""
        updated_base = base_text
        if port is not None:
            updated_base = _set_yaml_scalar(updated_base, "external-controller", f"127.0.0.1:{port}")
        if secret is not None:
            updated_base = _set_yaml_scalar(updated_base, "secret", secret)
        if updated_base != base_text:
            atomic_write_text(base_cfg_file, updated_base, backup_suffix=".bak")
            file_updated = True

    # 4. 解析实际生效的 controller 与 secret（绝不用空值或默认假口令覆盖用户已配好的有效 secret）
    detected_ec = None
    detected_secret = None
    for fname in ("clash-verge.yaml", "config.yaml"):
        ydata = _load_yaml(cdir / fname)
        if not isinstance(ydata, dict):
            continue
        if port is None and not detected_ec and ydata.get("external-controller"):
            detected_ec = str(ydata["external-controller"]).strip()
        if secret is None and detected_secret is None and ydata.get("secret") is not None:
            s = str(ydata["secret"]).strip()
            if s:
                detected_secret = s

    if port is not None:
        eff_controller = f"http://127.0.0.1:{port}"
    elif detected_ec:
        eff_controller = normalize_controller_url(detected_ec, default_port=9097)
    else:
        eff_controller = app.controller or "http://127.0.0.1:9097"

    eff_secret = secret or detected_secret or app.secret or "set-your-secret"
    app.controller = eff_controller
    app.secret = eff_secret

    result: dict[str, Any] = {
        "app": "clash-verge",
        "controller": eff_controller,
        "secret": eff_secret,
        "file_updated": file_updated,
    }

    # 5. 若原本正在运行，重启并严格检验控制器可达及鉴权通过
    if was_running:
        restart = app_manager.start_app("clash-verge", timeout=40, minimized=True)
        result["restart"] = restart
        ready = bool(restart.get("ready", False))
        api_ok = bool(restart.get("api_ok", False))
        result["controller_ready"] = ready and api_ok
        result["ok"] = ready and api_ok
        if not result["ok"]:
            result["error"] = (
                restart.get("api_error")
                or restart.get("error")
                or "重启 Clash Verge 后 External Controller 未就绪"
            )
        return result

    result["ok"] = True
    result["controller_ready"] = False
    result["deferred_until_start"] = True
    result["note"] = "Clash Verge 当前未运行，配置已写入，下次启动即生效"
    return result


def _set_yaml_scalar(text: str, key: str, value: str) -> str:
    """替换（或追加）顶层 YAML key 的标量值，保持其它内容不变。"""
    lines = text.splitlines()
    found = False
    for i, line in enumerate(lines):
        if re.match(rf"^{re.escape(key)}\s*:", line):
            lines[i] = f"{key}: {value}"
            found = True
            break
    if not found:
        lines.append(f"{key}: {value}")
    return "\n".join(lines) + "\n"
