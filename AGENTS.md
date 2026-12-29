# AGENTS.md — Proxy Switcher

面向所有接手本项目的 AI Agent（Codex、Claude Code、Antigravity、Trae、Cursor 等）的仓库协作指南。

> 若本机存在 `HANDOFF.md`（已加入 `.gitignore`，不随公开仓库提交），接手当前进度与本地运行时状态时请先阅读它。

---

## 1. 项目概览

`proxy-switcher` 是一个运行在 **Windows** 上的本地代理控制工具，统一封装 **FlClash** 与 **Clash Verge Rev**（Mihomo External Controller REST API + 客户端本地配置存储），同时提供：

- **CLI**（`src/cli.py`，所有子命令支持 `--json`，成功退出码 `0`，失败非 `0`）
- **MCP Server**（`src/mcp_server.py`，stdio 传输，暴露 19 个工具）
- **Watchdog 自愈守护进程**（`src/watchdog.py`，后台无窗口常驻，区分物理宽带断网与代理死锁，按三级+订阅同步阶梯自愈）

---

## 2. 架构与模块职责

```text
CLI (src/cli.py)  ─┐
                   ├─► ProxyService (src/service.py) ─► 业务唯一事实来源
MCP (src/mcp_server.py) ─┘          │
                                    ├─► AppManager (src/app_manager.py)          进程检测、前置校验、互斥启停、回滚
                                    ├─► ProfileManager (src/profile_manager.py)  订阅实时同步、切换、远程 YAML 拉取校验
                                    ├─► MihomoController (src/controller.py)     REST API、主组解析、并发测速、清连接、TUN 排除
                                    ├─► enable_controller.py                     一键开启 External Controller
                                    ├─► config.py                                配置加载/自动发现/环境探测/默认项
                                    ├─► win_system.py                            Win32 进程快照、系统代理自愈、键鼠空闲检测
                                    └─► utils.py                                 BOM 安全读写、原子写入、脱敏、模糊匹配、地区识别
Watchdog (src/watchdog.py) ─────────┴─► 状态机、单实例锁、轮转日志、计划任务自启
```

关键运行时文件（均位于 `~/.proxy-switcher/`，不入库）：
- `config.json`（可选用户级配置，优先级高于项目根目录 `config.json`）
- `watchdog.lock`（OS 字节锁，Windows 用 `msvcrt.locking`）
- `watchdog_state.json`（原子写入的状态快照与最近 20 条事件）
- `watchdog.log`（UTF-8 轮转日志，2 MiB × 4 个文件）
- `watchdog.stop`（优雅停止信号文件）

---

## 3. 常用命令

```powershell
# 运行全部单元测试（无需联网，兼容无网络沙箱）
python -m unittest discover -s tests -v

# 语法检查
python -m compileall -q src tests

# CLI 常用检查
python -m src.cli status --json
python -m src.cli detect --json
python -m src.cli watchdog status --json
python -m src.cli watchdog run --once --ignore-idle --json
python -m src.cli sync-sub --all --json

# 校验 MCP 工具列表
python -c "import src.mcp_server as m; print(len(m.mcp._tool_manager._tools), list(m.mcp._tool_manager._tools.keys()))"
```

---

## 4. 开发红线与 Windows 踩坑清单（严禁回退）

1. **禁止使用环境代理访问本地控制器**
   - `MihomoController` 必须维持 `self._session.trust_env = False`。终端里残留 `HTTP_PROXY` / `ALL_PROXY=socks5://...` 或失效系统代理时，默认 `requests` 会劫持 `127.0.0.1` 请求。
2. **禁止在 `rule` 模式下把 `GLOBAL` 当默认主组**
   - 仅 `mode == "global"` 时操作 `GLOBAL`；`rule` 模式下必须走 `resolve_main_group`（配置非 `GLOBAL` 默认组 → `/rules` 最后一条 `Match` → 常见主组名 → `GLOBAL.all` 声明顺序首个含真实节点的 Selector）。
3. **禁止在 `test_delay` 中硬性截断超时**
   - 保持 `http_timeout if http_timeout is not None else (timeout / 1000.0 + 3.0)`。Watchdog 自己传 `timeout=3500, http_timeout=5.0`。
4. **禁止把 IPv6 CIDR 写入 `inet4-route-exclude-address`**
   - 所有排除网段写入 `route-exclude-address`；仅当原 `inet4-route-exclude-address` 非空时才合并纯 IPv4（不含 `:`）网段；严禁在 Windows 使用仅限 Android 的 `exclude-package`。
5. **禁止混用 `DETACHED_PROCESS (0x08)` 与 `CREATE_NO_WINDOW (0x08000000)`，禁止硬编码 `CREATE_BREAKAWAY_FROM_JOB (0x01000000)` 无回退**
   - IDE / Agent 受管终端处于禁止 Breakaway 的 Job Object 内，会直接抛 `PermissionError: [WinError 5]`。必须优先走 WMI `Win32_Process.Create`（环境变量传参、显式 `CurrentDirectory`），失败再按 `pythonw.exe` / `python.exe` 各自降级 flag 列表重试。
6. **禁止对 `schtasks` / `taskkill` 使用 `text=True`**
   - 中文 Windows CP936 + `PYTHONUTF8=1` 会导致读取线程抛 `UnicodeDecodeError`、`stderr` 变成 `None`。必须捕获原始 `bytes` 后用 `_decode_console_bytes`（`utf-8` → `gbk` → `mbcs`）。
7. **禁止仅凭 `_pid_alive(pid)` 判断守护进程存活或执行强杀**
   - 必须结合 `watchdog.lock` 字节锁与 `_is_python_process(pid)` 映像名核验，防止断电重启后 PID 复用造成假运行或误杀无辜进程。
8. **文件读写与 Python 3.12+ 权限安全**
   - 修改客户端核心配置与状态快照一律使用 `atomic_write_text`（临时文件 + `os.replace` + 可选 `.bak`），读取使用 `read_text_utf8`（`utf-8-sig`），路径判断使用 `safe_exists` / `safe_is_file` / `check_file_accessible`（吞掉 `WinError 5`）。
9. **远程订阅同步必须校验内容**
   - 拉取后必须通过 `ProfileManager.validate_subscription_yaml`（非空、非 HTML、合法 YAML、含非空 `proxies` 或 `proxy-providers`）才允许覆盖本地 YAML。
10. **切换软件/套餐必须前置校验 + 严格互斥 + 防止双开**
    - 停止旧软件前先验证目标 `exe_path` 可访问；若旧软件因管理员权限停止失败（`permission_denied`），严禁继续启动新软件。
11. **安全与脱敏**
    - 禁止提交 `config.json`、`*.bak`、`*.tmp`（已在 `.gitignore` 忽略）。
    - CLI `--json`、MCP 返回值与 `watchdog.log` 中严禁输出明文 `secret`，统一通过 `redact_secrets` / `mask_secret`。
12. **单测要求与分层**
    - 新业务逻辑放在 `ProxyService` / 底层 manager 中，`cli.py` 与 `mcp_server.py` 只做薄封装。
    - 任何涉及状态机、进程启停、计划任务、订阅同步的修改，都要在 `tests/` 补齐离线 Mock 回归测试并跑通全部用例。
