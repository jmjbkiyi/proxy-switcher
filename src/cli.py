"""Proxy Switcher 命令行入口。

所有命令均支持全局 `--json` 输出（供 Agent 解析），失败时退出码非 0。
推荐调用顺序：`status` 校准当前状态 → 执行具体操作 → 必要时 `verify` 验证真实出口连通性。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

# 让 `python src/cli.py` 与 `python -m src.cli` 都能找到 src 包
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.config import ConfigError  # noqa: E402
from src.controller import ControllerError  # noqa: E402
from src.profile_manager import ProfileError  # noqa: E402
from src.service import ProxyService  # noqa: E402
from src.utils import mask_secret  # noqa: E402


# --------------------------------------------------------------------------- #
# 输出辅助
# --------------------------------------------------------------------------- #
def emit(args: argparse.Namespace, data: dict[str, Any], human: str | None = None) -> None:
    ok = bool(data.get("ok", True))
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(human if human is not None else json.dumps(data, ensure_ascii=False, indent=2))
    sys.exit(0 if ok else 1)


def fail(args: argparse.Namespace, msg: str, **extra: Any) -> None:
    data = {"ok": False, "error": msg}
    data.update(extra)
    emit(args, data, f"错误：{msg}")


def _app_state_label(a: dict[str, Any]) -> str:
    if a.get("auth_ok"):
        return "✓ 就绪" + (" (仅内核运行/无GUI)" if a.get("orphan_core") else "")
    if a.get("sandbox_blocked"):
        return "⚠ 当前沙箱拦截了本地网络连接 (WinError 10013)"
    if a.get("controller_reachable"):
        if a.get("is_mihomo") is False:
            return "⚠ 端口被非 Mihomo 服务占用"
        return "⚠ 可达但 secret 鉴权失败"
    if a.get("process_running"):
        return "⚠ 运行中但 controller 不可达（请运行 enable-controller）"
    return "— 未运行"


# --------------------------------------------------------------------------- #
# 命令实现
# --------------------------------------------------------------------------- #
def cmd_status(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.status(getattr(args, "app", None))
    if args.json:
        emit(args, data)
        return
    emit(args, data, _format_status(data))


def _format_status(data: dict[str, Any]) -> str:
    lines: list[str] = []
    active_key = data.get("active_app")
    sp = data.get("system_proxy") or {}
    sp_desc = (
        f"开启 ({sp.get('server')})" if sp.get("enabled") else "关闭"
    ) if sp.get("supported") else "不支持"

    if active_key is None:
        lines.append("当前没有可连接的代理软件。")
        lines.append(f"系统代理: {sp_desc}")
        for a in data.get("apps", []):
            lines.append(
                f"  - {a['name']} ({a['app']}): {_app_state_label(a)}  "
                f"controller={a['controller']}  secret={'已配置' if a['secret_configured'] else '未配置'}"
            )
        lines.append("提示：用 `switch-app <名称>` 启动，或 `detect` 查看详情。")
        return "\n".join(lines)

    lines.append(f"活跃软件: {data.get('app_name')} ({active_key})")
    if data.get("active_subscription"):
        lines.append(f"当前套餐: {data['active_subscription']}")
    lines.append(f"出站模式: {data.get('mode')}")
    lines.append(f"TUN 模式: {'开启' if data.get('tun_enabled') else '关闭'}")
    lines.append(f"本地代理: {data.get('proxy_url') or '未开启本地端口'}  (mixed-port={data.get('mixed_port')})")
    lines.append(f"系统代理: {sp_desc}")
    v = data.get("version") or {}
    lines.append(f"内核版本: {v.get('version')}")
    chain = data.get("node_chain") or []
    chain_str = " → ".join(chain) if len(chain) > 2 else ""
    lines.append(
        f"主代理组: {data.get('main_group')}  当前选中: {data.get('current_node')}  "
        f"实际落地: {data.get('effective_node')}"
        + (f"  ({chain_str})" if chain_str else "")
    )
    if data.get("warning"):
        lines.append(f"⚠ 警告: {data['warning']}")
    lines.append("代理组:")
    for g in data.get("groups", []):
        lines.append(f"  - [{g['type']}] {g['name']} → {g['now']}  (共 {len(g.get('all', []))} 个成员)")
    return "\n".join(lines)


def cmd_list_apps(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.list_apps()
    if args.json:
        emit(args, data)
        return
    lines = ["已配置的代理软件："]
    for a in data["apps"]:
        sec = svc.cfg.apps[a["app"]].secret if a["app"] in svc.cfg.apps else ""
        lines.append(
            f"  [{a['app']}] {a['name']}: {_app_state_label(a)}  "
            f"controller={a['controller']}  secret={mask_secret(sec)}"
        )
    sp = data.get("system_proxy") or {}
    if sp.get("supported"):
        lines.append(f"系统代理: {'开启 (' + sp.get('server', '') + ')' if sp.get('enabled') else '关闭'}")
    emit(args, data, "\n".join(lines))


def cmd_switch_app(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.switch_app(args.app)
    target = data.get("target") or args.app
    app_name = svc.cfg.apps[target].name if target in svc.cfg.apps else target
    human = f"已切换到 {app_name}" if data["ok"] else f"切换失败：{data.get('error')}"
    emit(args, data, human)


def cmd_stop_app(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.stop_app(getattr(args, "app", None))
    if data["ok"]:
        target = data.get("app") or "全部代理软件"
        extra = f"（已自动关闭残留系统代理 {data['cleaned_proxy_server']}）" if data.get("system_proxy_cleaned") else ""
        human = f"已停止：{target}{extra}"
    else:
        human = f"停止失败：{data.get('error')}"
    emit(args, data, human)


def cmd_list_subs(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.list_subs()
    if args.json:
        emit(args, data)
        return
    subs = data["subscriptions"]
    if not subs:
        emit(args, data, "暂无订阅套餐，请在客户端添加订阅或运行 `init`。")
        return
    lines = ["订阅套餐："]
    for s in subs:
        mark = "● 当前" if s["active"] else ("◐ 已选中(未激活)" if s.get("selected_in_app") else "○")
        tags: list[str] = []
        if s.get("source") == "live":
            tags.append("实时发现")
        if not s.get("exists", True):
            tags.append("客户端已删除")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"  {mark} {s['name']}  (软件={s.get('app')}, profile={s.get('profile')}){tag_str}")
    emit(args, data, "\n".join(lines))


def cmd_switch_sub(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.switch_sub(args.name)
    sub_label = data.get("subscription") or args.name
    if data["ok"]:
        note = "（当前已处于该套餐，无需重启）" if data.get("already_active") else ""
        human = f"已切换到套餐：{sub_label}{note}"
    else:
        human = f"切换失败：{data.get('error')}"
    emit(args, data, human)


def cmd_sync_sub(args: argparse.Namespace) -> None:
    svc = ProxyService()
    if getattr(args, "all", False):
        data = svc.sync_all_subs(via=args.via, reload_client=False)
        if args.json:
            emit(args, data)
            return
        lines = [
            f"全部订阅同步完成：成功 {data['synced_count']}，跳过 {data['skipped_count']}，失败 {data['failed_count']}"
        ]
        for item in data.get("results", []):
            if item.get("ok"):
                lines.append(
                    f"  ✓ {item.get('subscription')}（通道={item.get('via')}，{item.get('proxy_count', 0)} 个节点）"
                )
            else:
                lines.append(f"  ✗ {item.get('subscription')}：{item.get('error')}")
        emit(args, data, "\n".join(lines))
        return

    data = svc.sync_sub(
        name=args.name or "",
        via=args.via,
        reload_client=not args.no_reload,
    )
    if data["ok"]:
        sub_label = data.get("subscription") or args.name or "当前套餐"
        reload_str = "，已重载客户端" if data.get("reloaded") else ""
        human = (
            f"已同步订阅：{sub_label}（通道={data.get('via')}，共 {data.get('proxy_count', 0)} 个节点{reload_str}）"
        )
    else:
        human = f"同步订阅失败：{data.get('error')}"
    emit(args, data, human)


def cmd_list_nodes(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.list_nodes(
        group=args.group or "",
        app=args.app or "",
        include_info=getattr(args, "all", False),
    )
    if args.json:
        emit(args, data)
        return
    key = data["app"]
    lines = [
        f"软件={svc.cfg.apps[key].name}  代理组={data['group']} [{data.get('group_type')}]  "
        f"当前={data['current']}  落地={data.get('effective_node')}",
        "节点：",
    ]
    for n in data["nodes"]:
        mark = "◀" if n == data["current"] else " "
        lines.append(f"  {mark} {n}")
    if data.get("filtered_info_count"):
        lines.append(f"（已自动隐藏 {data['filtered_info_count']} 个流量/公告伪节点，加 --all 查看全部）")
    emit(args, data, "\n".join(lines))


def cmd_switch_node(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.switch_node(
        node=args.node,
        group=args.group or "",
        app=args.app or "",
        close_connections=not getattr(args, "keep_connections", False),
    )
    if data["ok"]:
        human = (
            f"已将 [{data['group']}] 切换到：{data['current']}"
            + ("（已打断存量旧连接）" if data.get("connections_closed") else "")
        )
    else:
        human = f"切换节点失败：{data.get('error')}"
        if data.get("candidates"):
            human += "\n匹配到的候选节点：\n  - " + "\n  - ".join(data["candidates"])
    emit(args, data, human)


def cmd_best_node(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.select_best_node(
        region=args.region or "",
        keyword=args.keyword or "",
        group=args.group or "",
        url=args.url,
        timeout=args.timeout,
        app=args.app or "",
        dry_run=args.dry_run,
        close_connections=not args.keep_connections,
    )
    if args.json:
        emit(args, data)
        return
    if not data["ok"]:
        emit(args, data, f"智能选节点失败：{data.get('error')}")
        return
    action_str = "推荐最优节点（dry-run 未切换）" if data.get("dry_run") else "已自动切换到最优节点"
    lines = [
        f"{action_str}：{data['selected']}  ({data['delay_ms']}ms)",
        f"代理组={data['group']}  可用/总数={data['alive_count']}/{data['tested_count']}  测试目标={data['test_url']}",
        "前五候选：",
    ]
    for item in data.get("top_candidates", []):
        lines.append(f"  - {item['node']}: {item['delay']}ms")
    emit(args, data, "\n".join(lines))


def cmd_set_mode(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.set_mode(
        args.mode,
        app=args.app or "",
        close_connections=not getattr(args, "keep_connections", False),
    )
    emit(args, data, f"出站模式已切换为：{data['mode']}")


def cmd_set_tun(args: argparse.Namespace) -> None:
    svc = ProxyService()
    enable = args.state in ("on", "true", "1", "yes")
    data = svc.set_tun(enable, app=args.app or "")
    emit(args, data, f"TUN 模式已{'开启' if data['tun_enabled'] else '关闭'}")


def cmd_test_node(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.test_node(
        node=args.node or "",
        group=args.group or "",
        url=args.url,
        timeout=args.timeout,
        app=args.app or "",
    )
    if args.json or not data["ok"]:
        emit(args, data, None if args.json else f"测速失败：{data.get('error')}")
        return
    key = data["app"]
    lines = [
        f"并发测速（软件={svc.cfg.apps[key].name}，组={data['group']}，"
        f"可用 {data['alive_count']}/{data['tested_count']}）："
    ]
    for r in data["results"]:
        d = r.get("delay")
        line = (
            f"  {r['node']}: {d}ms"
            if r.get("ok") and d is not None
            else f"  {r['node']}: 失败 ({r.get('error', '超时')})"
        )
        lines.append(line)
    if data.get("fastest"):
        f_node = data["fastest"]
        lines.append(f"最快节点: {f_node['node']} ({f_node['delay']}ms)")
    emit(args, data, "\n".join(lines))


def cmd_verify(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.verify_connectivity(url=args.url, timeout=args.timeout, app=args.app or "")
    if args.json:
        emit(args, data)
        return
    if data["ok"]:
        ip_part = (
            f"出口 IP={data['exit_ip']}"
            + (f" ({data['exit_country']})" if data.get("exit_country") else "")
            if data.get("exit_ip")
            else "出口 IP=(未获取)"
        )
        human = (
            f"✓ 连通性正常：HTTP {data['status_code']} ({data['latency_ms']}ms)  {ip_part}\n"
            f"  通道={data['via_proxy']}  软件={data['active_app']}  节点={data.get('effective_node')}"
        )
    else:
        human = f"✗ 连通性验证失败：{data.get('error')}  (通道={data.get('via_proxy')}, 节点={data.get('effective_node')})"
    emit(args, data, human)


def cmd_detect(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.detect()
    if args.json:
        emit(args, data)
        return
    lines = [f"配置文件: {data['config_path']}", ""]
    lines.append("=== 当前环境 ===")
    for a in data["environment"]:
        lines.append(f"[{a['app']}] {a['name']}: {_app_state_label(a)}")
        if a.get("error"):
            lines.append(f"     错误: {a['error']}")
    sp = data.get("system_proxy") or {}
    if sp.get("supported"):
        lines.append(f"系统代理: {'开启 (' + sp.get('server', '') + ')' if sp.get('enabled') else '关闭'}")
    lines.append("")
    lines.append("=== 自动发现（可用于 init 填充配置）===")
    discovered = data["auto_discovered"]
    for k, v in discovered.get("apps", {}).items():
        lines.append(
            f"[{k}] controller={v.get('controller')} secret={v.get('secret') or '(空)'} "
            f"exe={v.get('exe_path') or '(未找到)'}"
        )
    if discovered.get("subscriptions"):
        lines.append("发现套餐: " + ", ".join(discovered["subscriptions"].keys()))
    if data["warnings"]:
        lines.append("")
        lines.append("=== 配置警告 ===")
        for w in data["warnings"]:
            lines.append(f"  - {w}")
    lines.append("")
    lines.append("提示：运行 `init` 可将自动发现结果安全合并入 config.json。")
    emit(args, data, "\n".join(lines))


def cmd_init(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.init_config()
    if args.json:
        emit(args, data)
        return
    lines = [f"配置已写入: {data['config_path']}", ""]
    cfg_dict = data["config"]
    for key, app in cfg_dict.get("apps", {}).items():
        lines.append(f"[{key}] {app.get('name')}")
        lines.append(f"    controller = {app.get('controller') or '(空)'}")
        lines.append(f"    secret     = {app.get('secret') or '(空)'}")
        lines.append(f"    exe_path   = {app.get('exe_path') or '(空，需手动填写)'}")
        lines.append(f"    config_dir = {app.get('config_dir') or '(空)'}")
    if cfg_dict.get("subscriptions"):
        lines.append("")
        lines.append("套餐: " + ", ".join(cfg_dict["subscriptions"].keys()))
    if data["warnings"]:
        lines.append("")
        lines.append("配置提示:")
        for w in data["warnings"]:
            lines.append(f"  - {w}")
    emit(args, data, "\n".join(lines))


def cmd_enable_controller(args: argparse.Namespace) -> None:
    svc = ProxyService()
    data = svc.enable_controller(app=args.app, secret=args.secret, port=args.port)
    if args.json:
        emit(args, data)
        return
    lines = ["External Controller 开启结果："]
    for key, r in data["results"].items():
        if r.get("ok"):
            note = f"  ({r['note']})" if r.get("note") else ""
            lines.append(
                f"  [{key}] 成功  controller={r.get('controller')}  secret={r.get('secret', '')}{note}"
            )
        else:
            lines.append(f"  [{key}] 失败：{r.get('error')}")
    lines.append(f"配置已更新: {data['config_path']}")
    emit(args, data, "\n".join(lines))


def cmd_config_show(args: argparse.Namespace) -> None:
    svc = ProxyService()
    emit(args, svc.config_show())


def cmd_watchdog(args: argparse.Namespace) -> None:
    from src import watchdog as wd

    action = args.watchdog_action
    if action == "run":
        watchdog = wd.ProxyWatchdog()
        try:
            data = watchdog.run(
                once=getattr(args, "once", False),
                ignore_idle=getattr(args, "ignore_idle", False),
            )
        finally:
            watchdog.close()
    elif action == "start":
        data = wd.start_watchdog()
    elif action == "stop":
        data = wd.stop_watchdog()
    elif action == "status":
        data = {"ok": True, **wd.read_watchdog_state()}
    elif action == "install":
        data = wd.install_watchdog_autostart(auto_start=not getattr(args, "no_start", False))
    elif action == "uninstall":
        data = wd.uninstall_watchdog_autostart()
    else:
        fail(args, f"未知 watchdog 操作：{action}")
        return

    if args.json:
        emit(args, data)
        return
    if not data.get("ok", True):
        emit(args, data, f"watchdog 操作失败：{data.get('error')}")
        return
    if action == "status":
        human = (
            f"Watchdog：{'运行中' if data.get('running') else '未运行'}  "
            f"PID={data.get('pid') or '-'}  健康状态={data.get('health_state') or '-'}\n"
            f"最后巡检={data.get('last_check_at') or '-'}  "
            f"连续失败={data.get('consecutive_failures', 0)}  "
            f"逃生舱={'是' if data.get('in_emergency_mode') else '否'}"
        )
    elif action == "run":
        human = f"巡检完成：{data.get('action')}（{data.get('health_state')}）"
    else:
        human = json.dumps(data, ensure_ascii=False, indent=2)
    emit(args, data, human)


# --------------------------------------------------------------------------- #
# argparse
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="proxy-switcher",
        description="统一控制 FlClash / Clash Verge：切换软件、套餐、节点、智能择优、出站模式、TUN 与真实连通性校验。",
    )
    p.add_argument("--json", action="store_true", help="以 JSON 输出（供 Agent 解析）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="查看当前活跃软件、模式、TUN、代理端口、主组与落地节点")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.set_defaults(func=cmd_status)

    sub.add_parser("list-apps", help="列出已配置软件及运行/可达状态").set_defaults(func=cmd_list_apps)
    sub.add_parser("list-subs", help="列出订阅套餐（含客户端实时同步列表）与激活状态").set_defaults(func=cmd_list_subs)
    sub.add_parser("detect", help="探测当前环境并展示自动发现结果（secret 自动脱敏）").set_defaults(func=cmd_detect)
    sub.add_parser("init", help="自动发现并安全补全 config.json").set_defaults(func=cmd_init)
    sub.add_parser("config-show", help="显示当前配置（secret 脱敏）").set_defaults(func=cmd_config_show)

    sp = sub.add_parser("enable-controller", help="开启 External Controller（本地 REST API）")
    sp.add_argument("--app", choices=["flclash", "clash-verge"], help="仅处理某个软件（默认两个都处理）")
    sp.add_argument("--secret", help="指定 controller secret")
    sp.add_argument("--port", type=int, help="自定义 controller 端口")
    sp.set_defaults(func=cmd_enable_controller)

    sp = sub.add_parser("switch-app", help="切换代理软件（前置校验 + 严格互斥 + 失败回滚）")
    sp.add_argument("app", help="软件标识，如 flclash / clash-verge")
    sp.set_defaults(func=cmd_switch_app)

    sp = sub.add_parser("stop-app", help="停止指定或全部代理软件，并自动清理残留本机系统代理")
    sp.add_argument("app", nargs="?", default="all", help="软件标识（省略或填 all 则停止全部代理软件）")
    sp.set_defaults(func=cmd_stop_app)

    sp = sub.add_parser("switch-sub", help="切换订阅套餐（支持模糊匹配、跨软件切换与零重启短路）")
    sp.add_argument("name", help="套餐名称或唯一关键词")
    sp.set_defaults(func=cmd_switch_sub)

    sp = sub.add_parser("sync-sub", help="拉取远程订阅最新配置 YAML 并安全覆盖重载（默认同步当前活跃套餐）")
    sp.add_argument("name", nargs="?", default="", help="套餐名称或唯一关键词（省略则同步当前活跃套餐）")
    sp.add_argument("--all", action="store_true", help="同步所有远程订阅（静默落盘，不重启当前客户端）")
    sp.add_argument("--via", choices=["auto", "direct", "proxy"], default="auto", help="拉取通道（默认 auto：先直连失败再借道代理）")
    sp.add_argument("--no-reload", action="store_true", help="仅写入本地配置文件，不重启重载客户端")
    sp.set_defaults(func=cmd_sync_sub)

    sp = sub.add_parser("list-nodes", help="列出某组可选节点（默认过滤流量/到期伪节点）")
    sp.add_argument("--group", help="代理组名（默认智能识别当前生效主组）")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.add_argument("--all", action="store_true", help="包含剩余流量/到期时间等公告伪节点")
    sp.set_defaults(func=cmd_list_nodes)

    sp = sub.add_parser("switch-node", help="切换某组选中节点（支持模糊匹配，默认自动打断存量旧连接）")
    sp.add_argument("node", help="节点名称或唯一关键词（如 '日本01' / '美国 x2'）")
    sp.add_argument("--group", help="代理组名")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.add_argument("--keep-connections", action="store_true", help="保留存量长连接不打断")
    sp.set_defaults(func=cmd_switch_node)

    sp = sub.add_parser("best-node", help="按地区/关键词并发测速并一键切换到最低延迟可用节点")
    sp.add_argument("--region", help="地区代码或名称（如 US/JP/SG/HK/TW/KR 或 美国/日本/新加坡/香港）")
    sp.add_argument("--keyword", help="节点名称额外筛选关键词（如 IPLC / DMIT）")
    sp.add_argument("--group", help="代理组名（默认当前生效主组）")
    sp.add_argument("--url", default="https://www.gstatic.com/generate_204", help="测速目标 URL（如 https://api.openai.com）")
    sp.add_argument("--timeout", type=int, default=5000, help="单节点测速超时毫秒数（默认 5000）")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.add_argument("--dry-run", action="store_true", help="仅测速选出最优节点但不执行切换")
    sp.add_argument("--keep-connections", action="store_true", help="切换后保留存量长连接不打断")
    sp.set_defaults(func=cmd_best_node)

    sp = sub.add_parser("set-mode", help="切换出站模式（默认打断存量旧连接）")
    sp.add_argument("mode", choices=["rule", "global", "direct"])
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.add_argument("--keep-connections", action="store_true", help="保留存量长连接不打断")
    sp.set_defaults(func=cmd_set_mode)

    sp = sub.add_parser("set-tun", help="开启/关闭 TUN 模式")
    sp.add_argument("state", choices=["on", "off"])
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.set_defaults(func=cmd_set_tun)

    sp = sub.add_parser("test-node", help="并发测试节点延迟（不指定节点则并发测整组）")
    sp.add_argument("node", nargs="?", default="__all__", help="节点名称或关键词（省略则并发测默认组全部节点）")
    sp.add_argument("--group", help="代理组名")
    sp.add_argument("--url", default="https://www.gstatic.com/generate_204", help="测速目标 URL")
    sp.add_argument("--timeout", type=int, default=5000, help="超时毫秒数（默认 5000）")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.set_defaults(func=cmd_test_node)

    sp = sub.add_parser("verify", help="端到端数据面连通性与真实出口 IP/国家验证")
    sp.add_argument("--url", default="https://www.gstatic.com/generate_204", help="要实测访问的目标 URL")
    sp.add_argument("--timeout", type=float, default=8.0, help="请求超时秒数（默认 8.0）")
    sp.add_argument("--app", help="指定软件（默认当前活跃）")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("watchdog", help="无人值守断网自愈守护：巡检、后台启停与开机自启")
    wd_sub = sp.add_subparsers(dest="watchdog_action", required=True)
    wd_run = wd_sub.add_parser("run", help="前台运行守护循环；--once 仅执行一次巡检")
    wd_run.add_argument("--once", action="store_true", help="仅执行一次巡检后退出")
    wd_run.add_argument("--ignore-idle", action="store_true", help="单次巡检时忽略键鼠空闲时长限制")
    wd_run.set_defaults(func=cmd_watchdog)
    for wd_action, wd_help in (
        ("start", "后台无窗口启动守护进程（幂等）"),
        ("stop", "优雅停止后台守护进程"),
        ("status", "查看守护状态与最近自愈事件"),
        ("uninstall", "移除 Windows 登录自启计划任务"),
    ):
        wd_parser = wd_sub.add_parser(wd_action, help=wd_help)
        wd_parser.set_defaults(func=cmd_watchdog)
    wd_install = wd_sub.add_parser("install", help="注册 Windows 登录自启计划任务并立即后台启动")
    wd_install.add_argument("--no-start", action="store_true", help="仅注册计划任务，不立即启动后台守护")
    wd_install.set_defaults(func=cmd_watchdog)
    for wd_parser in wd_sub.choices.values():
        wd_parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_watchdog)

    for _sp in sub.choices.values():
        _sp.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    return p


def main(argv: list[str] | None = None) -> None:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    force_json = "--json" in raw
    args = parser.parse_args(raw)
    if force_json:
        args.json = True

    try:
        args.func(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except SystemExit:
        raise
    except (ConfigError, ControllerError, ProfileError) as e:
        fail(args, str(e))
    except Exception as e:  # noqa: BLE001
        import traceback

        if not getattr(args, "json", False):
            traceback.print_exc()
        fail(args, f"未预期错误：{e}")


if __name__ == "__main__":
    main()
