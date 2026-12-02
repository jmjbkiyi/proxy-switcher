# Proxy Switcher

> 让 AI Agent 和脚本统一控制 Windows 上的 FlClash 与 Clash Verge Rev。

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB)](https://www.python.org/)
[![Platform Windows](https://img.shields.io/badge/Platform-Windows-0078D6)](https://www.microsoft.com/windows)
[![MCP Server](https://img.shields.io/badge/MCP-Server-6E56CF)](https://modelcontextprotocol.io/)

Proxy Switcher 将代理软件、订阅套餐、节点、出站模式和 TUN 等常用操作封装为 **CLI + MCP Server**。无论是 Codex、Claude Code、Trae、Cursor、豆包、WorkBuddy，还是普通 Shell 脚本，都可以通过统一接口管理本机代理。

你可以直接对 Agent 说：

> 把 FlClash 切到延迟最低的日本节点，保持 Rule 模式，然后验证目标网站能否访问。

Agent 会依次完成状态检查、节点测速与切换、旧连接清理和真实连通性验证，而不需要逐项点击 GUI。

## 核心能力

| 能力 | 说明 |
| --- | --- |
| 双客户端管理 | 自动发现 FlClash 与 Clash Verge Rev；互斥切换、失败回滚、后台静默启动，不抢占窗口焦点 |
| 安全停止 | 停止指定或全部代理软件，并清理进程退出后残留的 Windows 死端口系统代理 |
| 订阅套餐切换 | 实时同步客户端订阅，支持唯一关键词模糊匹配和跨软件切换；目标已生效时直接返回，无需重启 |
| 节点切换与智能择优 | 模糊匹配节点、过滤流量与到期公告伪节点、按地区并发测速并选择最低延迟可用节点 |
| 出站模式与 TUN | 支持 Rule / Global / Direct；切换后默认清理旧长连接，让新配置立即生效 |
| 真实网络验证 | 返回本地代理端口和环境变量，实测目标 URL 的状态码、延迟、出口 IP 与所属国家 |
| CLI + MCP 双入口 | CLI 适合具备 Shell 调用能力的 Agent 与脚本；MCP Server 通过 stdio 提供 14 个结构化工具 |
| 凭据保护 | Controller 仅监听回环地址；JSON 与 MCP 输出自动脱敏；真实配置默认不进入 Git |

## 支持环境

- Windows
- Python 3.10+（已在 Python 3.13 验证）
- FlClash 和 / 或 Clash Verge Rev，使用 Mihomo 内核
- MCP 接入需要支持 stdio 的 MCP 客户端

工作原理：

```text
AI Agent / Shell
        │
        ├── CLI
        └── MCP Server（stdio）
                    │
                    ▼
       Mihomo External Controller + 客户端本地配置
                    │
                    ▼
          FlClash / Clash Verge Rev
```

节点、模式、TUN 和测速通过 Mihomo External Controller 完成；订阅切换与控制器初始化同时结合客户端本地配置实现。

## 快速开始

### 1. 安装

```powershell
git clone https://github.com/jmjbkiyi/proxy-switcher.git
cd proxy-switcher

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

可编辑安装会提供 `proxy-switcher` 和 `proxy-switcher-mcp` 两个命令。

如果不希望安装为包，也可以执行 `python -m pip install -r requirements.txt`，然后将本文中的 `proxy-switcher` 替换为 `python -m src.cli`。Windows 下还可以直接使用 `run_cli.bat`，它会优先选择项目内的 `.venv`。

### 2. 初始化

```powershell
# 自动发现安装路径、配置目录和已有订阅；保留已填写的非空配置
proxy-switcher init

# 为两个客户端配置仅本机可用的 External Controller
proxy-switcher enable-controller

# 检查运行状态、Controller 可达性和鉴权结果
proxy-switcher detect

# 查看当前活跃软件、套餐、模式、TUN、主代理组和实际落地节点
proxy-switcher status
```

只初始化一个客户端：

```powershell
proxy-switcher enable-controller --app flclash
proxy-switcher enable-controller --app clash-verge
```

需要自定义端口或口令时，可追加 `--port 9090` 和 `--secret "你的口令"`。修改后按命令提示重启或切换对应客户端，再运行 `detect` 确认 `auth_ok` 为 `true`。

也可以在 GUI 中手动开启：

- **FlClash**：设置 → External Controller / 外部控制，监听 `127.0.0.1:9090` 并设置 Secret。
- **Clash Verge Rev**：设置 → Clash 设置 / Clash Core，开启外部控制并设置 Secret。

> 请只监听 `127.0.0.1`，不要将带凭据的 Controller 暴露到局域网或公网。

### 3. 常用操作

```powershell
# 测速并切到延迟最低的日本节点
proxy-switcher best-node --region JP

# 针对指定网站测速并选择美国节点
proxy-switcher best-node --region US --url https://api.openai.com

# 用唯一关键词切换节点或订阅
proxy-switcher switch-node "新加坡01"
proxy-switcher switch-sub "快雷"

# 切换客户端、出站模式和 TUN
proxy-switcher switch-app clash-verge
proxy-switcher set-mode rule
proxy-switcher set-tun off

# 验证真实连通性、出口 IP 和国家
proxy-switcher verify --url https://www.google.com
```

## CLI 参考

所有命令均支持 `--json`，且可放在子命令前或后。成功时退出码为 `0`，失败时非 `0`；JSON 输出中的 `ok` 表示业务执行结果，失败详情位于 `error`。

```powershell
proxy-switcher --help
proxy-switcher status --json
proxy-switcher --json status
```

| 命令 | 用途 |
| --- | --- |
| `status [--app APP]` | 查看活跃软件、套餐、模式、TUN、代理端口、系统代理、主组和落地节点 |
| `list-apps` | 查看客户端 GUI / 内核状态、Controller 可达性和鉴权状态 |
| `switch-app APP` | 切换代理软件，执行前置校验、互斥启停和失败回滚 |
| `stop-app [APP]` | 停止指定软件；省略参数或使用 `all` 时停止全部，并清理残留系统代理 |
| `list-subs` | 列出实时同步的订阅套餐及激活状态 |
| `switch-sub NAME` | 按完整名称或唯一关键词切换订阅套餐 |
| `list-nodes [--group G] [--all]` | 列出可选节点；`--all` 包含默认过滤的公告伪节点 |
| `switch-node NODE [--group G]` | 切换节点；默认清理旧连接，`--keep-connections` 可保留 |
| `best-node [--region R] [--url U]` | 按地区或关键词并发测速并自动切换最优节点 |
| `set-mode MODE` | 设置 `rule`、`global` 或 `direct` 模式 |
| `set-tun STATE` | 使用 `on` 或 `off` 开关 TUN |
| `test-node [NODE] [--url U]` | 测试指定节点；省略节点时并发测试当前主组全部节点 |
| `verify [--url U]` | 通过当前代理实测 HTTP 状态、延迟、出口 IP 和国家 |
| `detect` | 诊断客户端、Controller、鉴权、系统代理与自动发现结果 |
| `init` | 自动发现并安全补全本地配置 |
| `enable-controller` | 配置 External Controller；支持 `--app`、`--port`、`--secret` |
| `config-show` | 查看当前配置，Secret 自动脱敏 |

智能择优还支持 `--keyword`、`--group`、`--timeout`、`--dry-run` 等参数。例如，只筛选 IPLC 节点并测速、不实际切换：

```powershell
proxy-switcher best-node --region JP --keyword IPLC --dry-run
```

## MCP 接入

### 方式一：使用启动脚本（推荐）

将下面示例中的路径替换为项目的实际绝对路径：

```json
{
  "mcpServers": {
    "proxy-switcher": {
      "command": "C:\\Tools\\proxy-switcher\\run_mcp.bat"
    }
  }
}
```

启动脚本会自动切换到项目目录、启用 UTF-8，并优先使用 `.venv` 中的 Python，适合大多数 Windows MCP 客户端。

### 方式二：直接调用 Python

```json
{
  "mcpServers": {
    "proxy-switcher": {
      "command": "C:\\Tools\\proxy-switcher\\.venv\\Scripts\\python.exe",
      "args": ["-m", "src.mcp_server"],
      "cwd": "C:\\Tools\\proxy-switcher",
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

保存配置后重启 MCP 宿主。Server 使用 stdio 通信，不需要单独常驻终端，也不会额外开放网络端口。

### MCP 工具

| 分类 | 工具 |
| --- | --- |
| 状态与诊断 | `proxy_status`、`list_apps`、`detect` |
| 客户端控制 | `switch_app`、`stop_app` |
| 订阅管理 | `list_subscriptions`、`switch_subscription` |
| 节点查询与切换 | `list_nodes`、`switch_node`、`select_best_node`、`test_node` |
| 模式与 TUN | `set_mode`、`set_tun` |
| 网络验证 | `verify_connectivity` |

每个工具都返回 JSON 字符串：成功包含 `"ok": true`，失败包含 `"ok": false` 和 `error`。

## 给 AI Agent 的推荐流程

1. **先校准状态**：调用 `status` / `proxy_status`，获取 `active_app`、`mode`、`tun_enabled`、`proxy_env`、`main_group` 和 `effective_node`。
2. **需要换地区或解决超时**：优先调用 `best-node` / `select_best_node`，传入目标地区与目标 URL，一次完成筛选、测速和切换。
3. **需要指定节点或套餐**：使用 `switch-node` / `switch-sub`，传入完整名称或能够唯一定位目标的关键词。
4. **操作后验证结果**：调用 `verify` / `verify_connectivity`，确认 HTTP 状态与出口 IP 归属符合预期。
5. **脚本化调用时检查两层结果**：既检查进程退出码，也检查 JSON 的 `ok`；失败时读取 `error`，不要假定操作已经生效。

当 TUN 关闭时，终端中的 `curl`、`git`、`pip`、`npm` 等命令未必自动走代理。可以将 `status` 返回的 `proxy_env` 注入对应子进程环境，而不是盲目重复切换节点。

## 配置说明

配置读取优先级：

1. 用户级配置：`~/.proxy-switcher/config.json`
2. 项目级配置：项目根目录下的 `config.json`

通常先运行 `init` 即可，无需手工填写。需要手动调整时，可参考 [config.example.json](config.example.json)。

| 字段 | 说明 |
| --- | --- |
| `apps` | 客户端的 Controller、Secret、可执行文件、进程名和配置目录 |
| `apps.*.extra_processes` | 停止客户端时需要一并清理的内核进程；常见进程已内置 |
| `subscriptions` | 订阅名称、所属客户端和 Profile 标识；列表会与客户端实时状态同步 |
| `default_group` | 默认代理组；Rule 模式下也会结合规则路由自动识别真实主代理组 |

真实 `config.json` 已通过 [.gitignore](.gitignore) 排除。不要将其强制提交到公开仓库，也不要把真实 Secret 写入 Issue、日志或截图。

## 常见问题

### `detect` 显示 Controller 不可达或 `auth_ok=false`

运行 `enable-controller`，按提示重启或切换客户端后再次执行 `detect`。如果端口被其他程序占用，可通过 `--port` 指定新端口，并确保 GUI 与本地配置一致。

### 节点找不到，或关键词匹配到多个节点

先运行 `list-nodes` 查看当前实际生效的代理组，再使用完整节点名或更具体的关键词。默认列表会过滤公告伪节点，需要排查时可加 `--all`。

### 切换成功，但请求仍走旧节点

检查 `status` 中的 `main_group`、`current_node` 和 `effective_node`。节点和模式切换默认会清理旧长连接；若主动使用了 `--keep-connections`，已有连接可能不会立即迁移。

### TUN 切换失败

确认客户端支持 TUN，并检查是否具备所需管理员权限。部分客户端还需要在 GUI 中安装或授权服务组件。

### MCP 客户端无法启动 Server

确认 `mcp>=2.0.0` 已安装，配置使用项目的绝对路径，并重启 MCP 宿主。推荐先使用 `run_mcp.bat`，排除 Python 路径和虚拟环境问题。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 项目边界

Proxy Switcher 是客户端控制工具，不提供代理节点或订阅服务，也不替代 FlClash / Clash Verge Rev 本身。当前版本面向 Windows；订阅切换可能触发客户端重启，TUN 与进程管理可能受系统权限和客户端版本影响。
