"""订阅套餐（Profile）管理：实时发现同步、存在性校验、模糊匹配、零重启幂等短路与安全切换。"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

from .config import Config
from .controller import ControllerError
from .utils import (
    atomic_write_text,
    check_file_accessible,
    fuzzy_resolve,
    read_text_utf8,
    safe_exists,
    safe_is_file,
)


class ProfileError(Exception):
    pass


class ProfileManager:
    def __init__(self, config: Config, app_manager):
        self.config = config
        self.apps = app_manager

    # ------------------------------------------------------------------ #
    # 实时发现与合并列举
    # ------------------------------------------------------------------ #
    def _merged_subscriptions(self) -> dict[str, dict[str, Any]]:
        """将 config.json 配置的套餐与客户端实时套餐列表合并：
        - 保留 config.json 中的自定义名称与配置；
        - 自动补充客户端新增但尚未写入 config.json 的套餐（source='live'）；
        - 标记客户端中已被删除的旧套餐（exists=False）。
        """
        cv_live: dict[str, str] = {}  # uid -> name
        fc_live: dict[str, str] = {}  # pid -> label

        cv_app = self.config.apps.get("clash-verge")
        cv_has_store = False
        if cv_app and cv_app.config_dir:
            pfile = Path(cv_app.config_dir) / "profiles.yaml"
            if safe_exists(pfile):
                cv_has_store = True
                for item in self._list_cv_profiles(Path(cv_app.config_dir)):
                    cv_live[item["uid"]] = item["name"]

        fc_app = self.config.apps.get("flclash")
        fc_has_store = False
        if fc_app and fc_app.config_dir:
            dbfile = Path(fc_app.config_dir) / "database.sqlite"
            if safe_exists(dbfile):
                fc_has_store = True
                for item in self._list_flclash_profiles(Path(fc_app.config_dir)):
                    fc_live[item["id"]] = item["label"]

        merged: dict[str, dict[str, Any]] = {}
        seen_app_profile: set[tuple[str, str]] = set()

        # 1. 先载入 config.json 中的订阅
        for name, sub in self.config.subscriptions.items():
            if not isinstance(sub, dict):
                continue
            app_key = str(sub.get("app") or "")
            prof = str(sub.get("profile") or "") if sub.get("profile") is not None else ""
            cpath = sub.get("config_path")

            exists = True
            if app_key == "clash-verge" and prof and cv_has_store:
                exists = prof in cv_live
            elif app_key == "flclash" and prof and fc_has_store:
                exists = prof in fc_live
            elif cpath:
                exists = safe_is_file(str(cpath))

            merged[name] = {
                "app": app_key,
                "profile": prof or None,
                "config_path": cpath,
                "source": "configured",
                "exists": exists,
            }
            if app_key and prof:
                seen_app_profile.add((app_key, prof))

        # 2. 动态合并客户端中新增但尚未运行 init 同步的订阅
        for uid, pname in cv_live.items():
            if ("clash-verge", uid) in seen_app_profile:
                continue
            key = pname if pname not in merged else f"{pname} (Clash Verge)"
            merged[key] = {
                "app": "clash-verge",
                "profile": uid,
                "config_path": None,
                "source": "live",
                "exists": True,
            }
            seen_app_profile.add(("clash-verge", uid))

        for pid, label in fc_live.items():
            if ("flclash", pid) in seen_app_profile:
                continue
            key = label if label not in merged else f"{label} (FlClash)"
            merged[key] = {
                "app": "flclash",
                "profile": pid,
                "config_path": None,
                "source": "live",
                "exists": True,
            }
            seen_app_profile.add(("flclash", pid))

        return merged

    def list_subs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        running_apps = {k for k in self.config.apps if self.apps.is_running(k)}
        active_app = self.apps.get_active_app()
        current_by_app = {k: self._current_profile_of(k) for k in self.config.apps}

        for name, sub in self._merged_subscriptions().items():
            sub_app = sub.get("app")
            sub_profile = sub.get("profile")
            current = current_by_app.get(sub_app) if sub_app else None
            running = sub_app in running_apps
            profile_selected = (
                current is not None
                and sub_profile is not None
                and str(sub_profile) == str(current)
            )
            # 当存在明确活跃软件时，只有属于该活跃软件的当前套餐才标为 active
            is_effective_app = (sub_app == active_app) if active_app else running
            active = bool(running and is_effective_app and profile_selected)
            out.append({
                "name": name,
                "app": sub_app,
                "profile": sub_profile,
                "config_path": sub.get("config_path"),
                "source": sub.get("source", "configured"),
                "exists": sub.get("exists", True),
                "app_running": running,
                "selected_in_app": profile_selected,
                "active": active,
            })
        return out

    def active_subscription_name(self, app_key: str | None = None) -> str | None:
        """返回指定（或当前活跃）客户端正在使用的套餐名称。"""
        subs = self.list_subs()
        for s in subs:
            if s.get("active") and (app_key is None or s.get("app") == app_key):
                return s["name"]
        if app_key:
            for s in subs:
                if s.get("app") == app_key and s.get("selected_in_app"):
                    return s["name"]
        return None

    def _current_profile_of(self, app_key: str) -> str | None:
        app = self.config.apps.get(app_key)
        if not app or not app.config_dir:
            return None
        if app_key == "clash-verge":
            return self._read_cv_current(Path(app.config_dir))
        if app_key == "flclash":
            return self._read_flclash_current(Path(app.config_dir))
        return None

    # ------------------------------------------------------------------ #
    # Clash Verge profile 读写（文本级保留原格式 + 原子写入 + 支持 remote/local）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _read_cv_current(config_dir: Path) -> str | None:
        f = config_dir / "profiles.yaml"
        text = read_text_utf8(f)
        if not text:
            return None
        m = re.search(r"(?m)^current:\s*([^\r\n#]+)", text)
        if not m:
            return None
        val = m.group(1).strip().strip("\"'")
        return val or None

    @staticmethod
    def _list_cv_profiles(config_dir: Path) -> list[dict[str, str]]:
        f = config_dir / "profiles.yaml"
        text = read_text_utf8(f)
        if not text or yaml is None:
            return []
        try:
            data = yaml.safe_load(text) or {}
        except Exception:
            return []
        if not isinstance(data, dict):
            return []
        out: list[dict[str, str]] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").lower()
            uid = item.get("uid")
            name = item.get("name")
            if itype in ("remote", "local") and uid and name:
                out.append({"uid": str(uid), "name": str(name), "type": itype})
        return out

    @classmethod
    def _set_cv_current(cls, config_dir: Path, uid: str) -> None:
        f = config_dir / "profiles.yaml"
        text = read_text_utf8(f)
        if text is None:
            raise ProfileError(f"未找到或无法读取 profiles.yaml：{f}")

        # 若 PyYAML 可用，校验目标 uid 是否真实存在于 profiles.yaml
        known = cls._list_cv_profiles(config_dir)
        if known and not any(p["uid"] == str(uid) for p in known):
            raise ProfileError(
                f"Clash Verge 的 profiles.yaml 中不存在 uid={uid}（该订阅可能已在客户端内删除）"
            )

        if not re.search(r"(?m)^current:", text):
            new_text = f"current: {uid}\n" + text
        else:
            new_text = re.sub(
                r"(?m)^current:.*$",
                lambda _m: f"current: {uid}",
                text,
                count=1,
            )
        atomic_write_text(f, new_text, backup_suffix=".bak")

    # ------------------------------------------------------------------ #
    # FlClash profile 读写（SQLite 存在性校验 + shared_preferences.json 原子写入）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _sp_file(config_dir: Path) -> Path:
        return config_dir / "shared_preferences.json"

    @staticmethod
    def _list_flclash_profiles(config_dir: Path) -> list[dict[str, str]]:
        db = config_dir / "database.sqlite"
        if not safe_exists(db):
            return []
        out: list[dict[str, str]] = []
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                cur = con.execute('SELECT id, label FROM profiles ORDER BY "order"')
                for pid, label in cur.fetchall():
                    if pid is not None and label:
                        out.append({"id": str(pid), "label": str(label)})
            finally:
                con.close()
        except Exception:
            return []
        return out

    @staticmethod
    def _read_flclash_current(config_dir: Path) -> str | None:
        f = ProfileManager._sp_file(config_dir)
        text = read_text_utf8(f)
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

    @classmethod
    def _set_flclash_current(cls, config_dir: Path, profile_id: str) -> None:
        f = cls._sp_file(config_dir)
        text = read_text_utf8(f)
        if text is None:
            raise ProfileError(f"未找到 FlClash 设置文件：{f}")

        try:
            pid_int = int(profile_id)
        except (TypeError, ValueError) as e:
            raise ProfileError(f"非法的 FlClash profile id：{profile_id}") from e

        known = cls._list_flclash_profiles(config_dir)
        if known and not any(p["id"] == str(pid_int) for p in known):
            raise ProfileError(
                f"FlClash 数据库中不存在 profile id={profile_id}（该订阅可能已在客户端内删除）"
            )

        data = json.loads(text)
        inner = data.get("flutter.config")
        inner_obj = json.loads(inner) if isinstance(inner, str) else inner
        if not isinstance(inner_obj, dict):
            raise ProfileError("FlClash 设置文件格式异常：flutter.config 不是对象")

        inner_obj["currentProfileId"] = pid_int
        data["flutter.config"] = json.dumps(inner_obj, ensure_ascii=False, separators=(",", ":"))
        content = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        atomic_write_text(f, content, backup_suffix=".bak")

    # ------------------------------------------------------------------ #
    # 切换（支持模糊匹配 + 前置校验 + 幂等短路 + 单次重启）
    # ------------------------------------------------------------------ #
    def resolve_sub_name(self, query: str) -> tuple[str, dict[str, Any]]:
        merged = self._merged_subscriptions()
        if not merged:
            raise ProfileError("暂无可用订阅套餐，请先运行 `init` 或在客户端添加订阅。")
        matched, cands = fuzzy_resolve(query, list(merged.keys()))
        if matched:
            return matched, merged[matched]
        if cands:
            raise ProfileError(
                f"套餐名「{query}」匹配到多个候选：{', '.join(cands)}，请提供更精确的名称"
            )
        raise ProfileError(
            f"未知套餐：{query}。可用套餐：{', '.join(merged.keys())}"
        )

    def switch_sub(
        self,
        name: str,
        timeout: float = 40.0,
        *,
        minimized: bool = True,
    ) -> dict[str, Any]:
        resolved_name, sub = self.resolve_sub_name(name)
        target_app = sub.get("app")
        target_profile = str(sub["profile"]) if sub.get("profile") is not None else None
        config_path = sub.get("config_path")

        if not target_app:
            raise ProfileError(f"套餐 {resolved_name} 缺少 app 字段")
        if target_app not in self.config.apps:
            raise ProfileError(f"套餐 {resolved_name} 指向未配置的软件：{target_app}")
        if sub.get("exists") is False:
            raise ProfileError(
                f"套餐「{resolved_name}」在 {target_app} 客户端中已不存在（可能已被删除），请更新配置。"
            )

        # Clash Verge 与 FlClash 文件级 profile 切换统一走安全单次重启流程
        if target_app in ("flclash", "clash-verge") and target_profile:
            return self._switch_client_profile(
                sub_name=resolved_name,
                target_app=target_app,
                target_profile=target_profile,
                timeout=timeout,
                minimized=minimized,
            )

        # 通用兜底：基于 config_path 调用 PUT /configs 热加载
        if config_path:
            p = Path(str(config_path))
            ok_cfg, cfg_err = check_file_accessible(p)
            if not ok_cfg:
                raise ProfileError(f"套餐 {resolved_name} 的 config_path 不可用：{cfg_err}")

            result: dict[str, Any] = {
                "subscription": resolved_name,
                "app": target_app,
                "config_path": str(p),
            }
            sw = self.apps.switch_app(target_app, timeout=timeout, minimized=minimized)
            if not sw.get("ready"):
                result["ok"] = False
                result["switch_app"] = sw
                result["error"] = sw.get("error") or f"切换到 {target_app} 后 controller 未就绪"
                return result

            ctrl = self.apps.controller_for(target_app)
            try:
                ctrl.put_configs(path=str(p))
                ctrl.close_all_connections()
            except ControllerError as e:
                result["ok"] = False
                result["error"] = str(e)
                return result
            finally:
                ctrl.close()

            if not self.apps.wait_ready(target_app, timeout=15):
                result["ok"] = False
                result["error"] = "加载配置后 controller 未恢复"
                return result
            result["ok"] = True
            result["method"] = "put_configs_path"
            return result

        return {
            "ok": False,
            "subscription": resolved_name,
            "app": target_app,
            "error": (
                f"无法切换套餐 {resolved_name}：既无客户端 profile ID 也无 config_path。"
            ),
        }

    def _switch_client_profile(
        self,
        *,
        sub_name: str,
        target_app: str,
        target_profile: str,
        timeout: float,
        minimized: bool,
    ) -> dict[str, Any]:
        app_cfg = self.config.apps[target_app]
        if not app_cfg.config_dir:
            raise ProfileError(f"{app_cfg.name} 未配置 config_dir，无法切换套餐")
        config_dir = Path(app_cfg.config_dir)

        result: dict[str, Any] = {
            "subscription": sub_name,
            "app": target_app,
            "profile": target_profile,
        }

        others_active = [
            k for k in self.config.apps
            if k != target_app and (self.apps.is_running(k) or self.apps.is_reachable(k))
        ]
        current_prof = self._current_profile_of(target_app)
        gui_running = self.apps.is_gui_running(target_app)
        port_ready = self.apps.is_reachable(target_app)

        # 1. 零重启幂等短路：目标客户端已在前台/后台正常运行、无冲突客户端、且当前就是目标套餐！
        if (
            not others_active
            and gui_running
            and current_prof == str(target_profile)
            and (port_ready or target_app == "flclash")
        ):
            result["ok"] = True
            result["already_active"] = True
            result["controller_ready"] = port_ready
            return result

        # 2. 前置校验：确认目标 exe 存在（因为接下来需要停止并重新拉起）且目标 profile 合法存在
        ok_exe, exe_err = check_file_accessible(app_cfg.exe_path)
        if not ok_exe:
            raise ProfileError(
                f"无法切换套餐：{app_cfg.name} 的可执行文件不可用（{exe_err}）"
            )
        if target_app == "clash-verge":
            known_cv = self._list_cv_profiles(config_dir)
            if known_cv and not any(p["uid"] == str(target_profile) for p in known_cv):
                raise ProfileError(f"Clash Verge 中不存在 profile uid={target_profile}")
        elif target_app == "flclash":
            known_fc = self._list_flclash_profiles(config_dir)
            if known_fc and not any(p["id"] == str(target_profile) for p in known_fc):
                raise ProfileError(f"FlClash 中不存在 profile id={target_profile}")

        # 3. 停止所有其它冲突软件（严格检查是否真正停止，防止双核抢路由）
        for other_key in others_active:
            sr_other = self.apps.stop_app(other_key, clean_system_proxy=False)
            result.setdefault("actions", []).append({"action": "stop", "app": other_key, **sr_other})
            if not sr_other.get("stopped"):
                result["ok"] = False
                result["error"] = sr_other.get("error") or f"未能停止冲突软件 {other_key}"
                return result

        # 4. 停止目标客户端自身（必须在落盘修改配置文件之前停止，防止进程退出时覆盖修改，也避免二次重启）
        if self.apps.is_running(target_app) or self.apps.is_reachable(target_app):
            sr_self = self.apps.stop_app(target_app, clean_system_proxy=False)
            result["stop"] = sr_self
            if not sr_self.get("stopped"):
                result["ok"] = False
                result["error"] = sr_self.get("error") or f"{app_cfg.name} 未能停止，无法安全切换套餐"
                return result

        # 5. 原子写入目标套餐 ID
        if target_app == "clash-verge":
            self._set_cv_current(config_dir, target_profile)
        else:
            self._set_flclash_current(config_dir, target_profile)
        result["profile_changed"] = True
        result["current"] = self._current_profile_of(target_app)

        # 6. 单次干净启动目标客户端
        lr = self.apps.start_app(target_app, timeout=timeout, minimized=minimized)
        result["start"] = lr
        result["controller_ready"] = bool(lr.get("ready", False))

        if target_app == "clash-verge":
            if not lr.get("ready"):
                if not any(self.apps.is_running(k) for k in self.config.apps):
                    from .config import probe_port
                    from .win_system import cleanup_dead_local_system_proxy

                    cleanup_dead_local_system_proxy(probe_port)
                result["ok"] = False
                result["error"] = lr.get("error") or "切换套餐后 Clash Verge controller 未就绪"
                return result
            result["ok"] = True
            return result

        # FlClash：若用户尚未开启 controller，只要进程启动成功即视为文件级套餐切换成功
        if not self.apps.is_running("flclash"):
            if not any(self.apps.is_running(k) for k in self.config.apps):
                from .config import probe_port
                from .win_system import cleanup_dead_local_system_proxy

                cleanup_dead_local_system_proxy(probe_port)
            result["ok"] = False
            result["error"] = lr.get("error") or f"切换套餐后 FlClash 未能启动：{lr}"
            return result
        result["ok"] = True
        return result
