"""Mihomo External Controller REST API 客户端。

封装 FlClash / Clash Verge 等基于 Mihomo 内核客户端的控制接口：
读取版本与配置、智能解析主代理组、切换出站模式、开关 TUN、切换代理组节点、
打断存量旧连接、并发测速与获取数据面代理端口等。
所有方法失败时抛出明确的 ControllerError 子类，便于上层给 Agent 可读反馈。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from .utils import (
    fuzzy_resolve,
    is_builtin_node,
    is_info_node,
    matches_region,
    normalize_controller_url,
    normalize_name,
)


class ControllerError(Exception):
    """控制器操作失败的基类。"""


class ControllerUnreachable(ControllerError):
    """无法连接到 external-controller（软件未运行 / 未开启 / 地址错误）。"""


class ControllerAuthError(ControllerError):
    """鉴权失败（secret 错误或缺失）。"""


SELECTOR_TYPES = {"Selector", "URLTest", "Fallback", "LoadBalance"}

WELL_KNOWN_PRIMARY_GROUPS = (
    "PROXY",
    "Proxy",
    "节点选择",
    "🚀 节点选择",
    "🔰 节点选择",
    "🔰 选择节点",
    "🌍 选择节点",
    "选择节点",
    "手动切换",
)


class MihomoController:
    def __init__(self, base_url: str, secret: str = "", timeout: float = 6.0):
        self.base_url = normalize_controller_url(base_url) if base_url else ""
        self.secret = secret or ""
        self.timeout = timeout

        # 独立 Session：显式禁用环境变量与系统代理（防止 HTTP_PROXY / 死代理 / SOCKS 劫持 127.0.0.1），
        # 并配置足够大的连接池支撑 16+ 线程并发节点测速。
        self._session = requests.Session()
        self._session.trust_env = False
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=24)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # 底层请求
    # ------------------------------------------------------------------ #
    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.secret:
            h["Authorization"] = f"Bearer {self.secret}"
        return h

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not self.base_url:
            raise ControllerUnreachable("未配置 controller 地址")
        url = f"{self.base_url}{path}"
        try:
            resp = self._session.request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
                params=params,
                timeout=timeout if timeout is not None else self.timeout,
            )
        except requests.Timeout as e:
            raise ControllerUnreachable(f"连接 {self.base_url} 超时") from e
        except requests.ConnectionError as e:
            raise ControllerUnreachable(
                f"无法连接 {self.base_url}：{e}。请确认代理软件正在运行且已开启 External Controller。"
            ) from e
        except requests.RequestException as e:
            raise ControllerError(f"请求 {url} 异常：{e}") from e

        if resp.status_code in (401, 403):
            raise ControllerAuthError(
                f"鉴权失败（HTTP {resp.status_code}）：secret 可能错误或为空。"
            )
        if resp.status_code == 404:
            raise ControllerError(f"接口不存在：{method} {path}")
        if resp.status_code >= 400:
            raise ControllerError(
                f"请求失败（HTTP {resp.status_code}）：{resp.text[:200]}"
            )
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    # ------------------------------------------------------------------ #
    # 基础读取
    # ------------------------------------------------------------------ #
    def is_reachable(self) -> bool:
        try:
            self.get_version()
            return True
        except ControllerError:
            return False

    def get_version(self) -> dict:
        res = self._request("GET", "/version")
        return res if isinstance(res, dict) else {}

    def get_configs(self) -> dict:
        res = self._request("GET", "/configs")
        return res if isinstance(res, dict) else {}

    def get_rules(self) -> list[dict[str, Any]]:
        """获取路由规则列表（用于精确判定 rule 模式的兜底 Match 组）。"""
        data = self._request("GET", "/rules")
        if isinstance(data, dict) and isinstance(data.get("rules"), list):
            return data["rules"]
        return []

    # ------------------------------------------------------------------ #
    # 连接管理（切换节点/模式后打断旧长连接，立即走新节点）
    # ------------------------------------------------------------------ #
    def get_connections(self) -> dict[str, Any]:
        res = self._request("GET", "/connections")
        return res if isinstance(res, dict) else {}

    def close_all_connections(self) -> bool:
        """打断所有存量连接，防止 HTTP Keep-Alive / HTTP2 连接池继续钉死在旧节点上。"""
        try:
            self._request("DELETE", "/connections", timeout=3.0)
            return True
        except ControllerError:
            return False

    # ------------------------------------------------------------------ #
    # 配置变更
    # ------------------------------------------------------------------ #
    def patch_configs(self, payload: dict[str, Any]) -> None:
        """增量修改运行配置（mode / tun 等）。"""
        self._request("PATCH", "/configs", json_body=payload)

    def put_configs(self, path: str | None = None, force: bool = False) -> None:
        """重载配置；指定 path 时加载该配置文件。"""
        body: dict[str, Any] = {}
        if path:
            body["path"] = path
        if force:
            body["force"] = True
        self._request("PUT", "/configs", json_body=body)

    def reload(self) -> None:
        self.put_configs()

    # ------------------------------------------------------------------ #
    # 出站模式 / TUN
    # ------------------------------------------------------------------ #
    def get_mode(self) -> str:
        return str(self.get_configs().get("mode", "")).lower()

    def set_mode(self, mode: str, *, close_connections: bool = True) -> bool:
        """切换出站模式，返回是否已清理旧连接。"""
        mode = mode.lower().strip()
        if mode not in ("rule", "global", "direct"):
            raise ControllerError(f"无效的出站模式：{mode}（应为 rule/global/direct）")
        self.patch_configs({"mode": mode})
        return self.close_all_connections() if close_connections else False

    def get_tun_enabled(self) -> bool:
        cfg = self.get_configs()
        tun = cfg.get("tun") or {}
        return bool(tun.get("enable")) if isinstance(tun, dict) else False

    @staticmethod
    def _merge_route_excludes(tun: dict[str, Any], exclude_cidrs: list[str] | None) -> None:
        """合并救生白名单 CIDR；IPv6 只进入通用字段，IPv4 专用字段须原本已启用。"""
        if not exclude_cidrs:
            return
        extras = [str(c).strip() for c in exclude_cidrs if str(c).strip()]
        if not extras:
            return

        def merge(field: str, candidates: list[str]) -> None:
            existing = tun.get(field)
            merged: list[str] = []
            if isinstance(existing, list):
                for item in existing:
                    value = str(item)
                    if value and value not in merged:
                        merged.append(value)
            for cidr in candidates:
                if cidr not in merged:
                    merged.append(cidr)
            tun[field] = merged

        merge("route-exclude-address", extras)
        if tun.get("inet4-route-exclude-address"):
            merge(
                "inet4-route-exclude-address",
                [cidr for cidr in extras if ":" not in cidr],
            )

    def set_tun(self, enable: bool, *, exclude_cidrs: list[str] | None = None) -> None:
        """切换 TUN 开关；开启时若原配置缺少路由字段，自动补齐安全默认值确保流量真正进入网卡。

        exclude_cidrs：TUN 路由救生白名单（如 100.64.0.0/10 保留 Tailscale/CGNAT 直连通道），
        双栈网段合并到 route-exclude-address；仅已启用的 inet4 字段追加纯 IPv4 网段。
        """
        try:
            current = self.get_configs().get("tun") or {}
        except ControllerError:
            current = {}
        if not isinstance(current, dict):
            current = {}
        tun = dict(current)
        tun["enable"] = bool(enable)
        if enable:
            if not tun.get("stack"):
                tun["stack"] = "mixed"
            if "auto-route" not in tun:
                tun["auto-route"] = True
            if "auto-detect-interface" not in tun:
                tun["auto-detect-interface"] = True
            if not tun.get("dns-hijack"):
                tun["dns-hijack"] = ["any:53"]
            self._merge_route_excludes(tun, exclude_cidrs)
        self.patch_configs({"tun": tun})

    # ------------------------------------------------------------------ #
    # 代理组、节点与主组智能解析
    # ------------------------------------------------------------------ #
    def get_proxies(self) -> dict[str, dict[str, Any]]:
        data = self._request("GET", "/proxies") or {}
        raw = data.get("proxies", data) if isinstance(data, dict) else {}
        return {k: v for k, v in raw.items() if isinstance(v, dict)}

    def get_proxy(self, name: str) -> dict[str, Any]:
        res = self._request("GET", f"/proxies/{quote(name, safe='')}")
        return res if isinstance(res, dict) else {}

    def select_proxy(self, group: str, name: str, *, close_connections: bool = True) -> bool:
        """把代理组 group 的选中节点切到 name，并可选清理存量旧连接。"""
        self._request(
            "PUT",
            f"/proxies/{quote(group, safe='')}",
            json_body={"name": name},
        )
        return self.close_all_connections() if close_connections else False

    def list_groups(self, proxies: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """返回所有代理组（按 config.yaml 中的声明顺序排序，而非 Go map 字母序）。"""
        if proxies is None:
            proxies = self.get_proxies()

        # Mihomo 的 GLOBAL.all 保留了 config.yaml 中 proxy-groups 的原始声明顺序
        global_all = (proxies.get("GLOBAL") or {}).get("all") or []
        order_index = {str(name): idx for idx, name in enumerate(global_all)}

        out: list[dict[str, Any]] = []
        for name, info in proxies.items():
            if info.get("type") in SELECTOR_TYPES:
                out.append({
                    "name": name,
                    "type": info.get("type"),
                    "now": info.get("now"),
                    "all": [str(x) for x in (info.get("all") or [])],
                })

        def _sort_key(g: dict[str, Any]) -> tuple[int, int, str]:
            gname = g["name"]
            if gname == "GLOBAL":
                return (2, 0, gname)
            if gname in order_index:
                return (0, order_index[gname], gname)
            return (1, 0, gname)

        out.sort(key=_sort_key)
        return out

    @staticmethod
    def _group_has_real_leaf_nodes(
        group_info: dict[str, Any],
        proxies: dict[str, dict[str, Any]],
    ) -> bool:
        """判断代理组成员中是否直接包含真实的底层代理节点（而非仅引用其它组或 DIRECT）。"""
        for member in group_info.get("all") or []:
            m_str = str(member)
            if is_info_node(m_str):
                continue
            m_info = proxies.get(m_str)
            if m_info and m_info.get("type") not in SELECTOR_TYPES:
                return True
        return False

    def resolve_main_group(
        self,
        default_group: str = "PROXY",
        *,
        explicit_group: str | None = None,
        mode: str | None = None,
        proxies: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """智能解析当前生效的主代理组：
        1. 若调用方显式指定 group，支持精确匹配与唯一模糊匹配；
        2. global 模式下直接返回 GLOBAL；
        3. rule/direct 模式下绝不把 GLOBAL 当主组，按以下顺序定位真实主 Selector：
           a) 用户配置的非 GLOBAL 默认组（若存在于当前订阅）；
           b) 路由表最后一条 Match 规则指向的组（兼容 ACL4SSR『漏网之鱼 → 节点选择』二跳结构）；
           c) 常见主组命名（PROXY / 🚀 节点选择 等）；
           d) 按 config.yaml 声明顺序排列的第一个包含真实节点的 Selector 组。
        """
        if proxies is None:
            proxies = self.get_proxies()
        groups = self.list_groups(proxies)
        if not groups:
            raise ControllerError("未找到任何代理组（软件可能未加载有效订阅配置）")

        group_names = [g["name"] for g in groups]
        by_name = {g["name"]: g for g in groups}

        # 1. 显式指定代理组（支持模糊匹配）
        if explicit_group and explicit_group.strip():
            matched, cands = fuzzy_resolve(explicit_group.strip(), group_names)
            if matched:
                return matched
            if cands:
                raise ControllerError(
                    f"代理组「{explicit_group}」匹配到多个候选：{', '.join(cands)}，请指定更精确的名称"
                )
            raise ControllerError(
                f"未找到代理组「{explicit_group}」。可用代理组：{', '.join(group_names)}"
            )

        if mode is None:
            mode = self.get_mode()
        mode = (mode or "rule").lower()

        # 2. Global 模式下真正生效的就是 GLOBAL 组
        if mode == "global" and "GLOBAL" in by_name:
            return "GLOBAL"

        # 3. Rule / Direct 模式下只从非 GLOBAL 的 Selector 组中选主组
        selectors = [g for g in groups if g["type"] == "Selector" and g["name"] != "GLOBAL"]
        selector_names = {g["name"] for g in selectors}

        # 3a. 配置了明确的非 GLOBAL default_group 且存在于当前订阅
        clean_default = (default_group or "").strip()
        if clean_default and clean_default.upper() not in ("GLOBAL", "AUTO") and clean_default in selector_names:
            return clean_default

        # 3b. 查询路由表 Match 兜底规则（兼容机场自定义主组名与 ACL4SSR 漏网之鱼结构）
        try:
            rules = self.get_rules()
        except ControllerError:
            rules = []
        for rule in reversed(rules):
            if str(rule.get("type") or "").lower() == "match":
                target = str(rule.get("proxy") or "")
                if target in selector_names:
                    t_info = by_name[target]
                    # 若像『🐟 漏网之鱼』只包装了其它代理组而无直接节点，优先追踪其当前指向的主 Selector
                    if not self._group_has_real_leaf_nodes(t_info, proxies):
                        now_sel = str(t_info.get("now") or "")
                        if now_sel in selector_names and self._group_has_real_leaf_nodes(by_name[now_sel], proxies):
                            return now_sel
                        for member in t_info.get("all") or []:
                            if str(member) in selector_names and self._group_has_real_leaf_nodes(by_name[str(member)], proxies):
                                return str(member)
                    return target
                break

        # 3c. 常见标准主组名
        for wk in WELL_KNOWN_PRIMARY_GROUPS:
            if wk in selector_names:
                return wk

        # 3d. config.yaml 声明顺序中第一个含真实节点的 Selector 组
        for g in selectors:
            if self._group_has_real_leaf_nodes(g, proxies):
                return g["name"]
        if selectors:
            return selectors[0]["name"]

        # 兜底：没有任何非 GLOBAL Selector 时（如纯 URLTest 配置），取第一个非 GLOBAL 组
        non_global = [g["name"] for g in groups if g["name"] != "GLOBAL"]
        return non_global[0] if non_global else groups[0]["name"]

    def resolve_effective_node(
        self,
        start_name: str | None,
        proxies: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str | None, list[str]]:
        """沿着代理组的 now 链条解析最终落地的底层节点，返回 (落地节点名, 链路列表)。"""
        if not start_name:
            return None, []
        if proxies is None:
            proxies = self.get_proxies()
        chain: list[str] = []
        seen: set[str] = set()
        curr: str | None = start_name
        while curr and curr not in seen:
            seen.add(curr)
            chain.append(curr)
            info = proxies.get(curr)
            if not info or info.get("type") not in SELECTOR_TYPES:
                break
            nxt = info.get("now")
            curr = str(nxt) if nxt else None
        return (chain[-1] if chain else start_name), chain

    def list_nodes(self, group: str, *, include_info: bool = True) -> list[str]:
        """返回指定代理组的可选节点名列表；include_info=False 时过滤掉流量/到期等假节点。"""
        info = self.get_proxy(group)
        members = [str(m) for m in (info.get("all") or [])]
        if include_info:
            return members
        return [m for m in members if not is_info_node(m)]

    def filter_selectable_nodes(
        self,
        group: str,
        *,
        region: str = "",
        keyword: str = "",
        leaf_only: bool = True,
        proxies: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        """筛选代理组内真正可用于测速择优的节点（剔除流量公告假节点、DIRECT/REJECT，可选仅保留真实底层节点）。"""
        if proxies is None:
            proxies = self.get_proxies()
        g_info = proxies.get(group)
        if not g_info:
            raise ControllerError(f"未找到代理组：{group}")
        members = [str(m) for m in (g_info.get("all") or [])]

        filtered: list[str] = []
        norm_kw = normalize_name(keyword) if keyword else ""
        for m in members:
            if is_info_node(m) or is_builtin_node(m):
                continue
            m_info = proxies.get(m)
            if leaf_only and m_info and m_info.get("type") in SELECTOR_TYPES:
                continue
            if region and not matches_region(m, region):
                continue
            if norm_kw and norm_kw not in normalize_name(m):
                continue
            filtered.append(m)

        # 若该组仅嵌套了子代理组而无直接底层节点，放宽 leaf_only 重试一次
        if not filtered and leaf_only:
            return self.filter_selectable_nodes(
                group, region=region, keyword=keyword, leaf_only=False, proxies=proxies
            )
        return filtered

    def current_node(self, group: str) -> str | None:
        info = self.get_proxy(group)
        now = info.get("now")
        return str(now) if now else None

    # ------------------------------------------------------------------ #
    # 测速（单节点 + 高并发批量测速）
    # ------------------------------------------------------------------ #
    def test_delay(
        self,
        name: str,
        *,
        url: str = "https://www.gstatic.com/generate_204",
        timeout: int = 5000,
        http_timeout: float | None = None,
    ) -> dict[str, Any]:
        """测试单个节点延迟，返回 {"node": name, "delay": ms, "ok": bool}。"""
        req_timeout = http_timeout if http_timeout is not None else timeout / 1000.0 + 3.0
        try:
            data = (
                self._request(
                    "GET",
                    f"/proxies/{quote(name, safe='')}/delay",
                    params={"url": url, "timeout": timeout},
                    timeout=req_timeout,
                )
                or {}
            )
            delay = data.get("delay") if isinstance(data, dict) else None
            ok = isinstance(delay, (int, float)) and delay > 0
            return {"node": name, "delay": delay, "ok": ok}
        except ControllerError as e:
            return {"node": name, "delay": None, "ok": False, "error": str(e)}

    def test_nodes_concurrent(
        self,
        names: list[str],
        *,
        url: str = "https://www.gstatic.com/generate_204",
        timeout: int = 5000,
        max_workers: int = 16,
    ) -> list[dict[str, Any]]:
        """高并发批量测试多个节点延迟，保持输入顺序返回（60+ 节点通常 3~5 秒内完成）。"""
        if not names:
            return []
        if len(names) == 1:
            return [self.test_delay(names[0], url=url, timeout=timeout)]

        workers = max(1, min(max_workers, len(names)))
        results_by_idx: dict[int, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fut_map = {
                pool.submit(self.test_delay, n, url=url, timeout=timeout): i
                for i, n in enumerate(names)
            }
            for fut in as_completed(fut_map):
                idx = fut_map[fut]
                try:
                    results_by_idx[idx] = fut.result()
                except Exception as e:  # noqa: BLE001
                    results_by_idx[idx] = {
                        "node": names[idx],
                        "delay": None,
                        "ok": False,
                        "error": str(e),
                    }
        return [results_by_idx[i] for i in range(len(names))]

    def healthcheck_group(
        self,
        group: str,
        *,
        url: str = "https://www.gstatic.com/generate_204",
        timeout: int = 5000,
    ) -> dict[str, Any]:
        """触发代理组原生并发健康检查（需携带 url 与 timeout 参数）。"""
        res = self._request(
            "GET",
            f"/group/{quote(group, safe='')}/delay",
            params={"url": url, "timeout": timeout},
            timeout=timeout / 1000.0 + 4.0,
        )
        return res if isinstance(res, dict) else {}

    # ------------------------------------------------------------------ #
    # 数据面端口提取与综合状态
    # ------------------------------------------------------------------ #
    @staticmethod
    def extract_proxy_ports(cfg: dict[str, Any]) -> dict[str, Any]:
        """从 Mihomo /configs 提取本地数据面代理端口及可直接给子进程注入的环境变量。"""
        mixed_port = int(cfg.get("mixed-port") or 0)
        http_port = int(cfg.get("port") or 0)
        socks_port = int(cfg.get("socks-port") or 0)
        allow_lan = bool(cfg.get("allow-lan"))

        http_url = ""
        socks_url = ""
        if mixed_port > 0:
            http_url = f"http://127.0.0.1:{mixed_port}"
            socks_url = f"socks5://127.0.0.1:{mixed_port}"
        else:
            if http_port > 0:
                http_url = f"http://127.0.0.1:{http_port}"
            if socks_port > 0:
                socks_url = f"socks5://127.0.0.1:{socks_port}"

        primary_url = http_url or socks_url
        proxy_env: dict[str, str] = {}
        if primary_url:
            if http_url:
                proxy_env["HTTP_PROXY"] = http_url
                proxy_env["HTTPS_PROXY"] = http_url
            proxy_env["ALL_PROXY"] = socks_url or primary_url
            proxy_env["NO_PROXY"] = "localhost,127.0.0.1,::1"

        return {
            "mixed_port": mixed_port,
            "http_port": http_port,
            "socks_port": socks_port,
            "allow_lan": allow_lan,
            "proxy_url": primary_url or None,
            "proxy_env": proxy_env,
        }

    def full_status(self, default_group: str = "PROXY") -> dict[str, Any]:
        version = self.get_version()
        cfg = self.get_configs()
        mode = str(cfg.get("mode") or "rule").lower()
        proxies = self.get_proxies()
        groups = self.list_groups(proxies)

        main_group = None
        current_node = None
        effective_node = None
        node_chain: list[str] = []

        if groups:
            main_group = self.resolve_main_group(
                default_group=default_group, mode=mode, proxies=proxies
            )
            by_name = {g["name"]: g for g in groups}
            if main_group in by_name:
                current_node = by_name[main_group].get("now")
            effective_node, node_chain = self.resolve_effective_node(main_group, proxies=proxies)

        if mode == "direct":
            effective_node = "DIRECT"

        tun_cfg = cfg.get("tun")
        tun_enabled = bool(tun_cfg.get("enable")) if isinstance(tun_cfg, dict) else False
        ports_info = self.extract_proxy_ports(cfg)

        return {
            "version": version,
            "mode": mode,
            "tun_enabled": tun_enabled,
            **ports_info,
            "main_group": main_group,
            "current_node": current_node,
            "effective_node": effective_node,
            "node_chain": node_chain,
            "groups": groups,
        }
