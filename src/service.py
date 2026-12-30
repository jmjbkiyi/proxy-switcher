"""Proxy Switcher 统一业务服务层（CLI 与 MCP Server 共享单一事实来源）。"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import requests

from .app_manager import AppManager
from .config import (
    PROJECT_CONFIG,
    USER_CONFIG,
    Config,
    ConfigError,
    auto_discover,
    config_path,
    probe_environment,
)
from .controller import ControllerError, MihomoController
from .enable_controller import enable_clash_verge, enable_flclash
from .profile_manager import ProfileError, ProfileManager
from .utils import fuzzy_resolve, is_builtin_node, is_info_node, redact_secrets, safe_exists
from .win_system import get_system_proxy


def _watchdog_summary() -> dict[str, Any]:
    """读取守护进程状态摘要（惰性导入避免循环依赖；失败时返回安全默认值）。"""
    try:
        from .watchdog import read_watchdog_state

        st = read_watchdog_state()
        return {
            "running": bool(st.get("running")),
            "health_state": st.get("health_state"),
            "pid": st.get("pid"),
            "last_check_at": st.get("last_check_at"),
            "in_emergency_mode": bool(st.get("in_emergency_mode")),
        }
    except Exception:
        return {"running": False, "health_state": None}


class ProxyService:
    def __init__(self, config: Config | None = None, cfg_path: str | Path | None = None):
        self.cfg_path = Path(cfg_path) if cfg_path else None
        self.cfg = config if config is not None else Config.load(self.cfg_path)
        self.apps = AppManager(self.cfg)
        self.profiles = ProfileManager(self.cfg, self.apps)

    # ------------------------------------------------------------------ #
    # 辅助解析
    # ------------------------------------------------------------------ #
    def resolve_app_key(self, app_query: str | None) -> str | None:
        if not app_query or not app_query.strip():
            return None
        q = app_query.strip()
        if q in self.cfg.apps:
            return q
        # 支持名称或缩写模糊解析（如 "verge" -> "clash-verge", "FlClash" -> "flclash"）
        candidates = list(self.cfg.apps.keys())
        matched, hits = fuzzy_resolve(q, candidates)
        if matched:
            return matched
        by_display = {a.name: k for k, a in self.cfg.apps.items()}
        matched_disp, _ = fuzzy_resolve(q, list(by_display.keys()))
        if matched_disp:
            return by_display[matched_disp]
        if hits:
            raise ControllerError(f"软件标识「{app_query}」存在歧义：{', '.join(hits)}")
        raise ControllerError(
            f"未知的代理软件：{app_query}（已配置：{', '.join(self.cfg.apps) or '无'}）"
        )

    # ------------------------------------------------------------------ #
    # 1. 状态与软件生命周期管理
    # ------------------------------------------------------------------ #
    def status(self, app: str | None = None) -> dict[str, Any]:
        target_key = self.resolve_app_key(app)
        active_key, conflicts = self.apps.get_active_with_conflict()
        effective_key = target_key or active_key
        sys_proxy = get_system_proxy()
        watchdog = _watchdog_summary()

        try:
            key, ctrl = self.apps.require_active_controller(effective_key)
        except ControllerError as e:
            return {
                "ok": True,
                "active_app": None,
                "message": str(e),
                "system_proxy": sys_proxy,
                "apps": probe_environment(self.cfg),
                "watchdog": watchdog,
            }

        try:
            st = ctrl.full_status(self.cfg.default_group)
        finally:
            ctrl.close()

        active_sub = self.profiles.active_subscription_name(key)
        res: dict[str, Any] = {
            "ok": True,
            "active_app": key,
            "app_name": self.cfg.apps[key].name,
            "active_subscription": active_sub,
            **st,
            "system_proxy": sys_proxy,
            "watchdog": watchdog,
        }
        other_conflicts = [c for c in conflicts if c != key]
        if other_conflicts:
            res["conflicts"] = other_conflicts
            res["warning"] = (
                f"检测到多个代理软件同时在线（{key}, {', '.join(other_conflicts)}），"
                f"建议运行 `switch-app {key}` 清理冲突进程。"
            )
        return res

    def list_apps(self) -> dict[str, Any]:
        return {
            "ok": True,
            "apps": probe_environment(self.cfg),
            "system_proxy": get_system_proxy(),
        }

    def switch_app(self, app: str, timeout: float = 25.0) -> dict[str, Any]:
        try:
            target = self.resolve_app_key(app)
        except ControllerError as e:
            return {"ok": False, "error": str(e), "available": list(self.cfg.apps)}
        if not target:
            return {"ok": False, "error": "请指定要切换的代理软件名称", "available": list(self.cfg.apps)}

        r = self.apps.switch_app(target, timeout=timeout)
        ok = bool(r.get("ready", r.get("already_active")))
        out: dict[str, Any] = {"ok": ok, **r}
        if not ok and "error" not in out:
            out["error"] = "切换后 controller 未就绪"
        return out

    def stop_app(self, app: str | None = None) -> dict[str, Any]:
        """停止指定代理软件；未指定或传 'all' 时停止所有代理软件并清理残留系统代理。"""
        if not app or app.strip().lower() in ("all", "*"):
            return self.apps.stop_all(clean_system_proxy=True)
        try:
            target = self.resolve_app_key(app)
        except ControllerError as e:
            return {"ok": False, "error": str(e), "available": list(self.cfg.apps)}
        assert target is not None
        r = self.apps.stop_app(target, clean_system_proxy=True)
        ok = bool(r.get("stopped"))
        return {"ok": ok, "app": target, **r}

    # ------------------------------------------------------------------ #
    # 2. 订阅套餐管理
    # ------------------------------------------------------------------ #
    def list_subs(self) -> dict[str, Any]:
        return {"ok": True, "subscriptions": self.profiles.list_subs()}

    def switch_sub(self, name: str, timeout: float = 40.0) -> dict[str, Any]:
        try:
            r = self.profiles.switch_sub(name, timeout=timeout)
            return {"ok": bool(r.get("ok")), **r}
        except (ProfileError, ControllerError) as e:
            return {"ok": False, "error": str(e)}

    def sync_sub(
        self,
        name: str = "",
        *,
        via: str = "auto",
        timeout: float = 15.0,
        reload_client: bool = True,
    ) -> dict[str, Any]:
        if (name or "").strip().lower() in ("all", "__all__", "*"):
            return self.sync_all_subs(via=via, timeout=timeout, reload_client=False)
        try:
            r = self.profiles.sync_sub(
                name or None,
                via=via,
                timeout=timeout,
                reload_client=reload_client,
            )
            return {"ok": bool(r.get("ok")), **r}
        except (ProfileError, ControllerError) as e:
            return {"ok": False, "error": str(e)}

    def sync_all_subs(
        self,
        *,
        via: str = "auto",
        timeout: float = 15.0,
        reload_client: bool = False,
    ) -> dict[str, Any]:
        """依次同步所有远程订阅套餐（默认不重启客户端，避免连续打断当前连接）。"""
        subs = self.profiles.list_subs()
        results: list[dict[str, Any]] = []
        synced_count = 0
        skipped_count = 0
        failed_count = 0
        for sub in subs:
            if not sub.get("exists", True):
                continue
            name = str(sub.get("name") or "").strip()
            if not name:
                continue
            r = self.sync_sub(name, via=via, timeout=timeout, reload_client=reload_client)
            if r.get("ok"):
                synced_count += 1
                results.append(r)
            else:
                err = str(r.get("error") or "")
                if "没有远程订阅 URL" in err or "本地配置" in err:
                    skipped_count += 1
                else:
                    failed_count += 1
                    results.append({"ok": False, "subscription": name, "error": err})
        return {
            "ok": synced_count > 0 or failed_count == 0,
            "synced_count": synced_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "results": results,
        }

    # ------------------------------------------------------------------ #
    # 3. 节点查询、切换、并发测速与一键智能择优
    # ------------------------------------------------------------------ #
    def list_nodes(
        self,
        group: str = "",
        app: str = "",
        *,
        include_info: bool = False,
    ) -> dict[str, Any]:
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            proxies = ctrl.get_proxies()
            g = ctrl.resolve_main_group(
                self.cfg.default_group, explicit_group=group or None, proxies=proxies
            )
            g_info = proxies.get(g) or ctrl.get_proxy(g)
            g_type = g_info.get("type")
            current = g_info.get("now")
            effective, chain = ctrl.resolve_effective_node(g, proxies=proxies)

            all_members = [str(m) for m in (g_info.get("all") or [])]
            usable = [m for m in all_members if not is_info_node(m)]
            nodes = all_members if include_info else usable
            return {
                "ok": True,
                "app": key,
                "group": g,
                "group_type": g_type,
                "current": current,
                "effective_node": effective,
                "node_chain": chain,
                "nodes": nodes,
                "filtered_info_count": 0 if include_info else (len(all_members) - len(usable)),
            }
        finally:
            ctrl.close()

    def switch_node(
        self,
        node: str,
        group: str = "",
        app: str = "",
        *,
        close_connections: bool = True,
    ) -> dict[str, Any]:
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            proxies = ctrl.get_proxies()
            g = ctrl.resolve_main_group(
                self.cfg.default_group, explicit_group=group or None, proxies=proxies
            )
            g_info = proxies.get(g) or ctrl.get_proxy(g)
            g_type = g_info.get("type")
            if g_type and g_type != "Selector":
                return {
                    "ok": False,
                    "app": key,
                    "group": g,
                    "group_type": g_type,
                    "error": f"代理组「{g}」类型为 {g_type}，不支持手动切换节点（仅 Selector 组可切换）",
                }

            all_members = [str(m) for m in (g_info.get("all") or [])]
            usable_members = [m for m in all_members if not is_info_node(m) or is_builtin_node(m)]

            # 1. 若完全精确匹配（含手动切 DIRECT 等场景）直接命中
            if node in all_members:
                matched = node
                cands = [node]
            else:
                # 2. 模糊匹配时仅在真实可用节点中搜索，避免误命中『剩余流量』假节点
                matched, cands = fuzzy_resolve(node, usable_members)

            if not matched:
                if cands:
                    return {
                        "ok": False,
                        "app": key,
                        "group": g,
                        "error": f"节点关键词「{node}」匹配到 {len(cands)} 个候选节点，请提供更精确的名称（或使用 best-node 自动择优）",
                        "candidates": cands[:20],
                    }
                return {
                    "ok": False,
                    "app": key,
                    "group": g,
                    "error": f"节点「{node}」不在组 {g} 中",
                    "available": usable_members,
                    "hint": "可用 list-nodes 查看可选节点，或用 best-node 按地区自动选最快节点",
                }

            closed = ctrl.select_proxy(g, matched, close_connections=close_connections)
            now = ctrl.current_node(g)
            effective, _ = ctrl.resolve_effective_node(g)
            return {
                "ok": True,
                "app": key,
                "group": g,
                "requested": node,
                "node": matched,
                "current": now,
                "effective_node": effective,
                "connections_closed": closed,
            }
        finally:
            ctrl.close()

    def select_best_node(
        self,
        *,
        region: str = "",
        keyword: str = "",
        group: str = "",
        url: str = "https://www.gstatic.com/generate_204",
        timeout: int = 5000,
        app: str = "",
        dry_run: bool = False,
        close_connections: bool = True,
    ) -> dict[str, Any]:
        """按地区/关键词筛选候选节点，针对目标 URL 高并发测速并自动切换到最低延迟节点。"""
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            proxies = ctrl.get_proxies()
            g = ctrl.resolve_main_group(
                self.cfg.default_group, explicit_group=group or None, proxies=proxies
            )
            g_info = proxies.get(g) or ctrl.get_proxy(g)
            g_type = g_info.get("type")
            if not dry_run and g_type and g_type != "Selector":
                return {
                    "ok": False,
                    "app": key,
                    "group": g,
                    "group_type": g_type,
                    "error": f"代理组「{g}」类型为 {g_type}，不支持手动切换节点",
                }

            candidates = ctrl.filter_selectable_nodes(
                g, region=region, keyword=keyword, leaf_only=True, proxies=proxies
            )
            if not candidates:
                return {
                    "ok": False,
                    "app": key,
                    "group": g,
                    "region": region or None,
                    "keyword": keyword or None,
                    "error": f"在代理组「{g}」中未找到符合筛选条件（region={region!r}, keyword={keyword!r}）的候选节点",
                }

            tested = ctrl.test_nodes_concurrent(candidates, url=url, timeout=timeout)
            alive = [
                r for r in tested
                if r.get("ok") and isinstance(r.get("delay"), (int, float)) and r["delay"] > 0
            ]
            alive.sort(key=lambda x: float(x["delay"]))

            if not alive:
                return {
                    "ok": False,
                    "app": key,
                    "group": g,
                    "test_url": url,
                    "tested_count": len(tested),
                    "alive_count": 0,
                    "error": f"已并发测试 {len(tested)} 个候选节点，全部不可达或超时（目标：{url}）",
                    "results": tested[:15],
                }

            best = alive[0]
            winner = str(best["node"])
            closed = False
            now = g_info.get("now")
            if not dry_run:
                closed = ctrl.select_proxy(g, winner, close_connections=close_connections)
                now = ctrl.current_node(g)

            return {
                "ok": True,
                "app": key,
                "group": g,
                "selected": winner,
                "current": now,
                "delay_ms": best["delay"],
                "test_url": url,
                "dry_run": dry_run,
                "connections_closed": closed,
                "tested_count": len(tested),
                "alive_count": len(alive),
                "top_candidates": alive[:5],
            }
        finally:
            ctrl.close()

    def test_node(
        self,
        node: str = "",
        group: str = "",
        *,
        url: str = "https://www.gstatic.com/generate_204",
        timeout: int = 5000,
        app: str = "",
    ) -> dict[str, Any]:
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            proxies = ctrl.get_proxies()
            g = ctrl.resolve_main_group(
                self.cfg.default_group, explicit_group=group or None, proxies=proxies
            )
            if node and node != "__all__":
                # 单节点测速也支持模糊名称解析
                if node in proxies:
                    target_node = node
                else:
                    all_members = [str(m) for m in ((proxies.get(g) or {}).get("all") or [])]
                    matched, cands = fuzzy_resolve(node, all_members or list(proxies.keys()))
                    if not matched:
                        if cands:
                            return {
                                "ok": False,
                                "app": key,
                                "group": g,
                                "error": f"节点「{node}」匹配到多个候选：{', '.join(cands[:10])}",
                                "candidates": cands[:10],
                            }
                        return {"ok": False, "app": key, "group": g, "error": f"未找到节点：{node}"}
                    target_node = matched
                results = [ctrl.test_delay(target_node, url=url, timeout=timeout)]
            else:
                nodes = ctrl.list_nodes(g, include_info=False)
                nodes = [n for n in nodes if not is_builtin_node(n)]
                results = ctrl.test_nodes_concurrent(nodes, url=url, timeout=timeout)

            alive = [r for r in results if r.get("ok") and isinstance(r.get("delay"), (int, float))]
            fastest = min(alive, key=lambda x: float(x["delay"])) if alive else None
            return {
                "ok": True,
                "app": key,
                "group": g,
                "test_url": url,
                "tested_count": len(results),
                "alive_count": len(alive),
                "fastest": fastest,
                "results": results,
            }
        finally:
            ctrl.close()

    # ------------------------------------------------------------------ #
    # 4. 模式、TUN 与端到端真实网络验证
    # ------------------------------------------------------------------ #
    def set_mode(
        self,
        mode: str,
        app: str = "",
        *,
        close_connections: bool = True,
    ) -> dict[str, Any]:
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            closed = ctrl.set_mode(mode, close_connections=close_connections)
            now = ctrl.get_mode()
            return {
                "ok": True,
                "app": key,
                "mode": now,
                "connections_closed": closed,
            }
        finally:
            ctrl.close()

    def set_tun(self, enable: bool, app: str = "") -> dict[str, Any]:
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            ctrl.set_tun(enable, exclude_cidrs=self.cfg.tun_exclude_cidrs)
            now = ctrl.get_tun_enabled()
            return {"ok": True, "app": key, "tun_enabled": now}
        except ControllerError as e:
            raise ControllerError(
                f"{e}（TUN 切换可能需要管理员权限，请尝试以管理员身份运行代理软件）"
            ) from e
        finally:
            ctrl.close()

    def verify_connectivity(
        self,
        url: str = "https://www.gstatic.com/generate_204",
        *,
        timeout: float = 8.0,
        app: str = "",
    ) -> dict[str, Any]:
        """端到端数据面实测：通过当前活跃代理的实际混合端口（或 TUN）访问目标 URL 并查询出口 IP/国家。"""
        target_app = self.resolve_app_key(app) if app else None
        key, ctrl = self.apps.require_active_controller(target_app)
        try:
            st = ctrl.full_status(self.cfg.default_group)
        finally:
            ctrl.close()

        mixed_port = int(st.get("mixed_port") or 0)
        http_port = int(st.get("http_port") or 0)
        local_http_proxy = (
            f"http://127.0.0.1:{mixed_port}"
            if mixed_port > 0
            else (f"http://127.0.0.1:{http_port}" if http_port > 0 else "")
        )

        sess = requests.Session()
        sess.trust_env = False
        via = "tun" if st.get("tun_enabled") else "direct_no_proxy_port"
        if local_http_proxy:
            sess.proxies = {"http": local_http_proxy, "https": local_http_proxy}
            via = local_http_proxy

        status_code: int | None = None
        latency_ms: int | None = None
        target_ok = False
        target_err: str | None = None

        try:
            t0 = time.perf_counter()
            resp = sess.get(
                url,
                timeout=timeout,
                allow_redirects=True,
                headers={"User-Agent": "curl/8.7.1"},
            )
            latency_ms = int(round((time.perf_counter() - t0) * 1000))
            status_code = resp.status_code
            target_ok = 200 <= resp.status_code < 400
        except requests.RequestException as e:
            target_err = str(e)

        # 顺带探测当前出口 IP 与国家代码（失败不影响主连通性结果）
        exit_ip, exit_country, exit_colo = self._probe_exit_ip(sess, timeout=min(4.0, timeout))
        sess.close()

        out: dict[str, Any] = {
            "ok": target_ok,
            "target_url": url,
            "target_ok": target_ok,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "via_proxy": via,
            "exit_ip": exit_ip,
            "exit_country": exit_country,
            "exit_colo": exit_colo,
            "active_app": key,
            "mode": st.get("mode"),
            "tun_enabled": st.get("tun_enabled"),
            "main_group": st.get("main_group"),
            "current_node": st.get("current_node"),
            "effective_node": st.get("effective_node"),
        }
        if target_err:
            out["error"] = f"访问 {url} 失败：{target_err}"
        elif not target_ok:
            out["error"] = f"目标返回异常状态码：HTTP {status_code}"
        return out

    @staticmethod
    def _probe_exit_ip(sess: requests.Session, timeout: float = 3.5) -> tuple[str | None, str | None, str | None]:
        # 1. Cloudflare trace（轻量纯文本，同时给出 IP、国家码与机房三字码）
        try:
            r = sess.get(
                "https://www.cloudflare.com/cdn-cgi/trace",
                timeout=timeout,
                headers={"User-Agent": "curl/8.7.1"},
            )
            if r.status_code == 200 and "ip=" in r.text:
                kv: dict[str, str] = {}
                for line in r.text.splitlines():
                    if "=" in line:
                        k, _, v = line.partition("=")
                        kv[k.strip()] = v.strip()
                if kv.get("ip"):
                    return kv.get("ip"), kv.get("loc") or None, kv.get("colo") or None
        except requests.RequestException:
            pass

        # 2. 回退 ipify
        try:
            r2 = sess.get("https://api.ipify.org?format=json", timeout=timeout)
            if r2.status_code == 200:
                ip = (r2.json() or {}).get("ip")
                if ip:
                    return str(ip), None, None
        except Exception:
            pass
        return None, None, None

    # ------------------------------------------------------------------ #
    # 5. 环境探测、初始化、开启控制器与配置查看（全程对输出做密钥脱敏）
    # ------------------------------------------------------------------ #
    def detect(self) -> dict[str, Any]:
        env = probe_environment(self.cfg)
        discovered = auto_discover()
        return {
            "ok": True,
            "config_path": str(self.cfg_path or config_path()),
            "configured": self.cfg.to_redacted_dict(),
            "environment": env,
            "system_proxy": get_system_proxy(),
            "auto_discovered": redact_secrets(discovered),
            "warnings": self.cfg.warnings(),
        }

    def init_config(self) -> dict[str, Any]:
        discovered = auto_discover()
        apps: dict[str, Any] = {k: a.to_dict() for k, a in self.cfg.apps.items()}
        for key, dapp in discovered.get("apps", {}).items():
            merged: dict[str, Any] = dict(apps.get(key, {}))
            for field in ("name", "controller", "secret", "exe_path", "process_name", "config_dir"):
                if not merged.get(field):
                    merged[field] = dapp.get(field) or ""
            ep_merged: list[str] = []
            for p in list(merged.get("extra_processes") or []) + list(dapp.get("extra_processes") or []):
                if p and p not in ep_merged:
                    ep_merged.append(p)
            if ep_merged:
                merged["extra_processes"] = ep_merged
            apps[key] = merged

        # 不把 FlClash / Clash Verge 的实时订阅固化进 config.json（避免增删/重导入后残留僵尸记录与重名冲突）；
        # 仅保留手动配置 config_path 的自定义条目，并自动清理已在客户端删除的旧静态条目。
        live_by_app_profile: set[tuple[str, str]] = {
            (str(v.get("app") or ""), str(v.get("profile") or ""))
            for v in (discovered.get("subscriptions") or {}).values()
            if isinstance(v, dict) and v.get("app") and v.get("profile") is not None
        }
        discovered_apps_with_store = {
            k for k, dapp in (discovered.get("apps") or {}).items()
            if isinstance(dapp, dict) and dapp.get("config_dir")
        }
        subs: dict[str, dict[str, Any]] = {}
        pruned_subs: list[str] = []
        for k, v in self.cfg.subscriptions.items():
            if not isinstance(v, dict):
                pruned_subs.append(k)
                continue
            if v.get("config_path"):
                subs[k] = v
                continue
            app_key = str(v.get("app") or "")
            prof = str(v.get("profile") or "") if v.get("profile") is not None else ""
            if app_key in ("clash-verge", "flclash") and prof:
                if app_key in discovered_apps_with_store and (app_key, prof) not in live_by_app_profile:
                    pruned_subs.append(k)
                else:
                    subs[k] = v
            else:
                subs[k] = v

        # 若原配置误写了 GLOBAL，自动纠正回 PROXY
        dg = self.cfg.default_group
        if not dg or dg.upper() == "GLOBAL":
            dg = discovered.get("default_group", "PROXY")

        new_cfg = Config({
            "apps": apps,
            "subscriptions": subs,
            "default_group": dg,
            # init 只补全客户端信息，不覆盖用户手动设置的救生网段与守护参数。
            "tun_exclude_cidrs": list(self.cfg.tun_exclude_cidrs),
            "watchdog": dict(self.cfg.watchdog),
        })
        saved = new_cfg.save(self.cfg_path)
        self.cfg = new_cfg
        self.apps = AppManager(new_cfg)
        self.profiles = ProfileManager(new_cfg, self.apps)
        return {
            "ok": True,
            "config_path": str(saved),
            "config": new_cfg.to_redacted_dict(),
            "live_subscriptions_count": len(live_by_app_profile),
            "pruned_subscriptions": pruned_subs,
            "warnings": new_cfg.warnings(),
        }

    def enable_controller(
        self,
        app: str | None = None,
        *,
        secret: str | None = None,
        port: int | None = None,
    ) -> dict[str, Any]:
        targets = [app] if app else [k for k in ("flclash", "clash-verge") if k in self.cfg.apps] or ["flclash", "clash-verge"]
        results: dict[str, Any] = {}
        for key in targets:
            if key == "flclash":
                r = enable_flclash(self.cfg, self.apps, secret=secret, port=port)
            elif key == "clash-verge":
                r = enable_clash_verge(self.cfg, self.apps, secret=secret, port=port)
            else:
                r = {"ok": False, "error": f"不支持自动开启控制器的软件：{key}"}
            results[key] = r

        saved = self.cfg.save(self.cfg_path)
        return {
            "ok": all(bool(v.get("ok")) for v in results.values()),
            "results": redact_secrets(results),
            "config_path": str(saved),
        }

    def config_show(self) -> dict[str, Any]:
        p = self.cfg_path or config_path()
        return {
            "ok": True,
            "config_path": str(p),
            "config": self.cfg.to_redacted_dict(),
            "warnings": self.cfg.warnings(),
            "user_config_exists": safe_exists(USER_CONFIG),
            "project_config_exists": safe_exists(PROJECT_CONFIG),
        }
