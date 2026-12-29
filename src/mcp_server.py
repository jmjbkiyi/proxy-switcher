"""Proxy Switcher MCP Server。

把代理控制与网络验证能力暴露为 MCP tools，供支持 MCP 的 Agent（如 Trae、Claude Code、Cursor 等）直接调用。
每个 tool 返回 JSON 字符串：成功 {"ok": true, ...}，失败 {"ok": false, "error": ...}。

启动方式：python -m src.mcp_server（stdio 传输，由 MCP 客户端拉起）。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from mcp.server.mcpserver import MCPServer  # mcp >= 2.0
except ImportError:  # pragma: no cover - 兼容旧版 mcp 1.x FastMCP
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from src.config import ConfigError  # noqa: E402
from src.controller import ControllerError  # noqa: E402
from src.profile_manager import ProfileError  # noqa: E402
from src.service import ProxyService  # noqa: E402

mcp = MCPServer("proxy-switcher")


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _call(fn, *args, **kwargs) -> str:
    try:
        svc = ProxyService()
        return _dumps(fn(svc, *args, **kwargs))
    except (ConfigError, ControllerError, ProfileError) as e:
        return _dumps({"ok": False, "error": str(e)})
    except Exception as e:  # noqa: BLE001
        return _dumps({"ok": False, "error": f"未预期错误：{e}"})


@mcp.tool()
def proxy_status(app: str = "") -> str:
    """查看当前活跃的代理软件、当前订阅、出站模式、TUN 状态、本地代理端口(mixed_port/proxy_env)、系统代理、主代理组与实际落地节点。建议操作前先调用校准状态。"""
    return _call(lambda s: s.status(app or None))


@mcp.tool()
def list_apps() -> str:
    """列出所有已配置的代理软件及其 GUI/内核运行状态、controller 可达性、鉴权情况与系统代理状态。"""
    return _call(lambda s: s.list_apps())


@mcp.tool()
def switch_app(app: str) -> str:
    """切换代理软件（前置校验 + 严格互斥启停 + 启动失败自动回滚）。

    参数 app: 软件标识，如 "flclash" 或 "clash-verge"（可用 list_apps 查看）。
    """
    return _call(lambda s: s.switch_app(app))


@mcp.tool()
def stop_app(app: str = "") -> str:
    """停止指定（或全部）代理软件，并自动清理残留的本机死端口系统代理防断网。

    参数 app: 软件标识；留空或传 "all" 时停止所有代理软件。
    """
    return _call(lambda s: s.stop_app(app or None))


@mcp.tool()
def list_subscriptions() -> str:
    """列出所有订阅套餐（自动同步客户端实时新增/删除状态）及其当前激活情况。"""
    return _call(lambda s: s.list_subs())


@mcp.tool()
def switch_subscription(name: str) -> str:
    """切换到指定订阅套餐（支持模糊关键词匹配，跨软件时自动切换代理软件，已在目标套餐时零重启秒回）。

    参数 name: 套餐名称或唯一关键词，可用 list_subscriptions 查看。
    """
    return _call(lambda s: s.switch_sub(name))


@mcp.tool()
def sync_subscription(name: str = "", via: str = "auto") -> str:
    """拉取远程订阅最新配置 YAML 并安全校验覆盖（应对机场换 IP/端口导致节点全超时）。

    参数 name: 套餐名称或唯一关键词；留空同步当前活跃套餐；传 "all" 同步全部远程订阅。via: "auto"/"direct"/"proxy"。
    """
    return _call(lambda s: s.sync_sub(name=name, via=via))


@mcp.tool()
def list_nodes(group: str = "", app: str = "", include_info: bool = False) -> str:
    """列出指定代理组的可选节点及当前选中/实际落地节点（默认自动过滤剩余流量、到期时间等公告伪节点）。

    参数 group: 代理组名，留空自动识别当前生效主组；app: 指定软件；include_info: 是否保留公告伪节点。
    """
    return _call(lambda s: s.list_nodes(group=group, app=app, include_info=include_info))


@mcp.tool()
def switch_node(
    node: str,
    group: str = "",
    app: str = "",
    close_connections: bool = True,
) -> str:
    """切换指定代理组的选中节点（支持完整节点名或唯一模糊关键词，默认自动打断旧长连接立即生效）。

    参数 node: 节点名称或唯一子串（如 "日本01"）；group: 代理组名，留空用当前生效主组；close_connections: 是否清空旧连接池。
    """
    return _call(
        lambda s: s.switch_node(
            node=node, group=group, app=app, close_connections=close_connections
        )
    )


@mcp.tool()
def select_best_node(
    region: str = "",
    keyword: str = "",
    url: str = "https://www.gstatic.com/generate_204",
    group: str = "",
    app: str = "",
    dry_run: bool = False,
) -> str:
    """一键智能择优切换节点：按地区（如 US/JP/SG/HK/TW/KR 或 美国/日本/新加坡/香港）或关键词筛选节点，
    针对目标 url 高并发测速，自动切换到延迟最低的可用节点并打断旧连接。适合遇到网站超时/地区风控时一步换最快节点。
    """
    return _call(
        lambda s: s.select_best_node(
            region=region,
            keyword=keyword,
            group=group,
            url=url,
            app=app,
            dry_run=dry_run,
        )
    )


@mcp.tool()
def set_mode(mode: str, app: str = "", close_connections: bool = True) -> str:
    """切换出站模式并默认清理存量旧连接。

    参数 mode: "rule"（规则）/ "global"（全局）/ "direct"（直连）；app: 指定软件。
    """
    return _call(
        lambda s: s.set_mode(mode=mode, app=app, close_connections=close_connections)
    )


@mcp.tool()
def set_tun(state: str, app: str = "") -> str:
    """开启或关闭 TUN 模式。

    参数 state: "on" 开启 / "off" 关闭；app: 指定软件。TUN 切换可能需要管理员权限。
    """
    enable = state.strip().lower() in ("on", "true", "1", "yes")
    return _call(lambda s: s.set_tun(enable=enable, app=app))


@mcp.tool()
def test_node(
    node: str = "",
    group: str = "",
    url: str = "https://www.gstatic.com/generate_204",
    app: str = "",
) -> str:
    """并发测试节点延迟。不指定 node 时高并发测试当前生效主组全部节点（数秒内完成）。"""
    return _call(lambda s: s.test_node(node=node, group=group, url=url, app=app))


@mcp.tool()
def verify_connectivity(
    url: str = "https://www.gstatic.com/generate_204",
    app: str = "",
) -> str:
    """端到端真实网络连通性校验：通过当前活跃代理的数据面端口实测访问目标 URL，返回 HTTP 状态码、真实延迟及当前出口 IP 与所属国家。"""
    return _call(lambda s: s.verify_connectivity(url=url, app=app))


@mcp.tool()
def detect() -> str:
    """探测当前环境：各软件运行状态、controller 可达性、鉴权状态、系统代理与自动发现结果（密钥已脱敏）。用于排查问题。"""
    return _call(lambda s: s.detect())


def _watchdog_call(operation: str) -> str:
    try:
        from src import watchdog as wd

        if operation == "status":
            result = {"ok": True, **wd.read_watchdog_state()}
        elif operation == "start":
            result = wd.start_watchdog()
        elif operation == "stop":
            result = wd.stop_watchdog()
        elif operation == "check":
            result = wd.run_watchdog_check()
        else:
            result = {"ok": False, "error": f"未知 watchdog 操作：{operation}"}
        return _dumps(result)
    except Exception as e:  # noqa: BLE001
        return _dumps({"ok": False, "error": f"watchdog 操作失败：{e}"})


@mcp.tool()
def watchdog_status() -> str:
    """查看无人值守自愈守护进程的运行状态、最后巡检健康状态、连续失败次数与最近 20 条自愈事件。"""
    return _watchdog_call("status")


@mcp.tool()
def start_watchdog() -> str:
    """在 Windows 后台无窗口启动断网自愈守护进程；若已运行则幂等返回当前 PID。"""
    return _watchdog_call("start")


@mcp.tool()
def stop_watchdog() -> str:
    """优雅停止后台断网自愈守护进程并清理锁与停止标志。"""
    return _watchdog_call("stop")


@mcp.tool()
def run_watchdog_check() -> str:
    """立即执行一次 watchdog 巡检与必要的分级自愈，不启动常驻后台进程。"""
    return _watchdog_call("check")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
