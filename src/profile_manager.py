"""订阅套餐（Profile）管理：实时发现同步、存在性校验、模糊匹配、零重启幂等短路与安全切换。"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import requests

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

    # ------------------------------------------------------------------ #
    # 订阅远程同步（直连/代理双通道 + 严格 YAML 校验 + 原子落盘 + 按需重载）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _get_cv_remote_meta(config_dir: Path, uid: str) -> dict[str, Any] | None:
        f = config_dir / "profiles.yaml"
        text = read_text_utf8(f)
        if not text or yaml is None:
            return None
        try:
            data = yaml.safe_load(text) or {}
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("uid") or "") == str(uid):
                itype = str(item.get("type") or "").lower()
                url = str(item.get("url") or "").strip()
                fname = str(item.get("file") or f"{uid}.yaml").strip()
                return {
                    "type": itype,
                    "url": url,
                    "yaml_path": config_dir / "profiles" / fname,
                    "user_agent": "clash-verge/v2.0.0 clash.meta",
                }
        return None

    @staticmethod
    def _get_flclash_remote_meta(config_dir: Path, profile_id: str) -> dict[str, Any] | None:
        db = config_dir / "database.sqlite"
        if not safe_exists(db):
            return None
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                cur = con.execute("SELECT id, label, url FROM profiles WHERE id = ?", (profile_id,))
                row = cur.fetchone()
                if not row:
                    return None
                url = str(row[2] or "").strip()
                return {
                    "type": "remote" if url else "local",
                    "url": url,
                    "yaml_path": config_dir / "profiles" / f"{row[0]}.yaml",
                    "user_agent": "FlClash/v0.8.90 clash.meta",
                }
            finally:
                con.close()
        except Exception:
            return None

    @staticmethod
    def validate_subscription_yaml(raw_text: str) -> tuple[bool, int, str | None]:
        """严格校验拉取回来的订阅文本，防止将机场 502 / Cloudflare 拦截页覆盖进本地配置。"""
        if not raw_text or not raw_text.strip():
            return False, 0, "订阅返回内容为空"
        head = raw_text.lstrip()[:200].lower()
        if head.startswith("<!doctype html") or head.startswith("<html"):
            return False, 0, "订阅返回了 HTML 网页而非 Clash YAML 配置"
        if yaml is None:
            return False, 0, "缺少 PyYAML 依赖，无法校验订阅内容"
        try:
            parsed = yaml.safe_load(raw_text)
        except Exception as exc:
            return False, 0, f"YAML 解析失败：{exc}"
        if not isinstance(parsed, dict):
            return False, 0, "订阅 YAML 根节点不是映射对象"
        proxies = parsed.get("proxies")
        providers = parsed.get("proxy-providers")
        has_proxies = isinstance(proxies, list) and len(proxies) > 0
        has_providers = isinstance(providers, dict) and len(providers) > 0
        if not has_proxies and not has_providers:
            return False, 0, "订阅 YAML 缺少非空的 proxies 或 proxy-providers 字段"
        return True, (len(proxies) if isinstance(proxies, list) else 0), None

    def _active_http_proxy_url(self) -> str | None:
        active_key = self.apps.get_active_app()
        if not active_key:
            return None
        ctrl = self.apps.controller_for(active_key, timeout=3.0)
        try:
            ports = ctrl.extract_proxy_ports(ctrl.get_configs())
            mixed = int(ports.get("mixed_port") or 0)
            http_p = int(ports.get("http_port") or 0)
            if mixed > 0:
                return f"http://127.0.0.1:{mixed}"
            if http_p > 0:
                return f"http://127.0.0.1:{http_p}"
            return None
        except Exception:
            return None
        finally:
            ctrl.close()

    def _download_subscription(
        self,
        url: str,
        *,
        user_agent: str,
        via: str = "auto",
        timeout: float = 15.0,
    ) -> tuple[str, int, str]:
        """按 via='auto'|'direct'|'proxy' 拉取并校验订阅 YAML，返回 (yaml_text, proxy_count, used_via)。"""
        via_norm = (via or "auto").strip().lower()
        if via_norm not in ("auto", "direct", "proxy"):
            raise ProfileError(f"不支持的同步通道 via={via}（应为 auto/direct/proxy）")

        proxy_url = self._active_http_proxy_url() if via_norm in ("auto", "proxy") else None
        attempts: list[tuple[str, str | None]] = []
        if via_norm == "direct":
            attempts.append(("direct", None))
        elif via_norm == "proxy":
            if not proxy_url:
                raise ProfileError("当前没有可用的本地代理端口，无法通过 proxy 通道同步订阅")
            attempts.append(("proxy", proxy_url))
        else:
            attempts.append(("direct", None))
            if proxy_url:
                attempts.append(("proxy", proxy_url))

        errors: list[str] = []
        for channel, p_url in attempts:
            sess = requests.Session()
            sess.trust_env = False
            if p_url:
                sess.proxies = {"http": p_url, "https": p_url}
            try:
                resp = sess.get(
                    url,
                    headers={"User-Agent": user_agent},
                    timeout=(5.0, timeout),
                    allow_redirects=True,
                )
                if resp.status_code != 200:
                    errors.append(f"{channel}: HTTP {resp.status_code}")
                    continue
                text = resp.content.decode("utf-8-sig", errors="replace")
                valid, proxy_count, reason = self.validate_subscription_yaml(text)
                if not valid:
                    errors.append(f"{channel}: {reason}")
                    continue
                return text, proxy_count, channel
            except requests.RequestException as exc:
                errors.append(f"{channel}: {exc}")
            finally:
                sess.close()

        raise ProfileError("同步订阅失败：" + "；".join(errors))

    def sync_sub(
        self,
        name: str | None = None,
        *,
        via: str = "auto",
        timeout: float = 15.0,
        reload_client: bool = True,
        minimized: bool = True,
    ) -> dict[str, Any]:
        """拉取指定（或当前活跃）订阅的最新配置 YAML，校验通过后原子覆盖并在必要时重载客户端。"""
        query = (name or "").strip()
        if not query:
            active_name = self.active_subscription_name()
            if not active_name:
                raise ProfileError("未指定套餐名称，且当前无法识别正在使用的订阅套餐")
            query = active_name

        resolved_name, sub = self.resolve_sub_name(query)
        target_app = str(sub.get("app") or "")
        target_profile = str(sub["profile"]) if sub.get("profile") is not None else ""
        if target_app not in self.config.apps:
            raise ProfileError(f"套餐 {resolved_name} 指向未配置的软件：{target_app}")
        if not target_profile:
            raise ProfileError(f"套餐 {resolved_name} 缺少客户端 profile ID，不支持同步")

        app_cfg = self.config.apps[target_app]
        if not app_cfg.config_dir:
            raise ProfileError(f"{app_cfg.name} 未配置 config_dir，无法定位订阅文件")
        config_dir = Path(app_cfg.config_dir)

        if target_app == "clash-verge":
            meta = self._get_cv_remote_meta(config_dir, target_profile)
        elif target_app == "flclash":
            meta = self._get_flclash_remote_meta(config_dir, target_profile)
        else:
            raise ProfileError(f"暂不支持为 {target_app} 自动同步订阅")

        if not meta:
            raise ProfileError(f"在 {app_cfg.name} 中未找到套餐 {resolved_name}（profile={target_profile}）")
        if meta.get("type") != "remote" or not meta.get("url"):
            raise ProfileError(f"套餐 {resolved_name} 没有远程订阅 URL（可能为本地配置），无法同步")

        yaml_text, proxy_count, used_via = self._download_subscription(
            str(meta["url"]),
            user_agent=str(meta["user_agent"]),
            via=via,
            timeout=timeout,
        )

        yaml_path = Path(meta["yaml_path"])
        is_target_active = (
            self.apps.is_running(target_app)
            and self._current_profile_of(target_app) == target_profile
        )

        reloaded = False
        if reload_client and is_target_active:
            # 若目标客户端正使用该订阅：先停进程再原子替换 YAML，然后干净重启加载新配置
            ok_exe, exe_err = check_file_accessible(app_cfg.exe_path)
            if ok_exe:
                sr = self.apps.stop_app(target_app, clean_system_proxy=False)
                if not sr.get("stopped"):
                    raise ProfileError(sr.get("error") or f"{app_cfg.name} 未能停止，无法重载新订阅")
                atomic_write_text(yaml_path, yaml_text, backup_suffix=".bak")
                lr = self.apps.start_app(target_app, timeout=35.0, minimized=minimized)
                reloaded = bool(lr.get("ready") or (target_app == "flclash" and self.apps.is_running("flclash")))
                if not reloaded:
                    return {
                        "ok": False,
                        "subscription": resolved_name,
                        "app": target_app,
                        "profile": target_profile,
                        "via": used_via,
                        "proxy_count": proxy_count,
                        "yaml_path": str(yaml_path),
                        "reloaded": False,
                        "error": lr.get("error") or f"已写入最新订阅，但重启 {app_cfg.name} 后未就绪",
                    }
            else:
                atomic_write_text(yaml_path, yaml_text, backup_suffix=".bak")
        else:
            atomic_write_text(yaml_path, yaml_text, backup_suffix=".bak")

        return {
            "ok": True,
            "subscription": resolved_name,
            "app": target_app,
            "profile": target_profile,
            "via": used_via,
            "proxy_count": proxy_count,
            "yaml_path": str(yaml_path),
            "reloaded": reloaded,
        }
