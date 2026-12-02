# Proxy Switcher

一个让电脑上的 AI Agent（Codex、Claude Code、Antigravity、Trae、Cursor、豆包、WorkBuddy 等）统一控制本机代理的工具。深度封装 FlClash 与 Clash Verge（Mihomo External Controller API + 客户端本地存储），支持：

- **切换代理软件**（FlClash ⇄ Clash Verge，前置校验、严格互斥启停、启动失败自动回滚、残留系统代理自愈、后台静默拉起不抢焦点）
- **停止全部或指定代理**（自动清理因进程强杀残留的本机死端口 Windows 系统代理，防止全机断网）
- **切换订阅套餐（Profile）**（实时同步客户端新增/删除的订阅，支持模糊关键词匹配与已在目标套餐时的零重启秒回）
- **切换代理节点 & 一键智能择优 (`best-node`)**（支持模糊名称匹配、自动过滤「剩余流量/到期时间」伪节点、按国家/地区高并发测速选最快可用节点、切换后自动打断旧长连接立即生效）
- **切换出站模式**（`Rule` / `Global` / `Direct`，智能识别当前生效主代理组，自动打断旧连接）
- **开启 / 关闭 TUN 模式**（自动补齐安全路由默认项）
- **数据面端口暴露 & 端到端真实网络验证 (`verify`)**（直接输出 `mixed_port` / `proxy_env`，实测目标 URL HTTP 状态码、延迟及真实出口 IP 与所属国家）

同时提供 **CLI**（所有 Agent 通用，通过 shell 调用）和 **MCP Server**（支持 MCP 的 Agent 可结构化调用）。

---

## 1. 安装

需要 Python 3.10+（已在 Python 3.13 上验证）。

```powershell
cd proxy-switcher
python -m pip install -r requirements.txt
# 可选：以可编辑包方式安装，直接获得 proxy-switcher / proxy-switcher-mcp 命令
python -m pip install -e .
```

依赖：`requests`、`pyyaml`、`mcp`。

---

## 2. ⚠️ 关键前置：开启 External Controller

本工具通过 Mihomo 的 **External Controller**（本地 REST API）实现切节点 / 切模式 / 开关 TUN / 测速。两个软件默认都未开启 TCP 控制器。

### 方式一：一条命令自动开启（推荐）

```powershell
python -m src.cli enable-controller
```

它会：
- **FlClash**：安全修改 `shared_preferences.json` 的 `patchClashConfig` 写入 `external-controller=127.0.0.1:9090` 和 `secret`（原子写入并保留 `.bak` 备份）
- **Clash Verge**：将 `verge.yaml` 的 `enable_external_controller` 设为 `true`（兼容读取 `clash-verge.yaml` / `config.yaml`）
- **严格单客户端互斥**：若你正在运行其中一个代理，给另一个离线代理写入控制器配置时**不会强行双开抢占路由**，下次切换到该软件时自动生效
- 自动把 controller / secret 回填到 `config.json`

只处理单个软件可加 `--app flclash` 或 `--app clash-verge`；指定口令与端口可用 `--secret 你的口令 --port 9090`。

> 仅监听 `127.0.0.1`，不对局域网/公网暴露；所有 CLI `--json` 与 MCP 输出均自动对 `secret` 脱敏，防止密钥泄露到云端大模型上下文。

### 方式二：在 GUI 手动开启

- **FlClash**：设置 → **External Controller / 外部控制**，监听 `127.0.0.1:9090`，设置 secret。
- **Clash Verge**：设置 →「Clash 设置 / Clash Core」→ 开启外部控制并设置 **Secret / 密钥**。

开启后运行 `detect` 确认活跃客户端 `auth_ok` 为 `true`：

```powershell
python -m src.cli detect
```

---

## 3. 快速开始

```powershell
# 1) 自动发现并安全合并配置（不覆盖你已填写的非空字段）
python -m src.cli init

# 2) 查看当前状态（含活跃软件、套餐、主组、落地节点、mixed_port 与系统代理）
python -m src.cli status

# 3) 一键测试并切到延迟最低的日本/美国节点（可指定要访问的目标网站）
python -m src.cli best-node --region JP
python -m src.cli best-node --region US --url https://api.openai.com

# 4) 模糊匹配切节点 / 切套餐 / 切模式 / 关 TUN
python -m src.cli switch-node "新加坡01"
python -m src.cli switch-sub "快雷"
python -m src.cli set-mode rule
python -m src.cli set-tun off

# 5) 端到端真实连通性与出口 IP 验证
python -m src.cli verify --url https://www.google.com
```

Windows 下也可直接用 `run_cli.bat`（自动优先使用 `.venv` 环境），例如 `run_cli.bat status`。

---

## 4. 命令参考

所有命令都支持 **`--json`** 输出（供 Agent 解析），可放在子命令前或后。成功退出码 `0`，失败非 `0`。

| 命令 | 说明 | 示例 |
|------|------|------|
| `status [--app A]` | 当前活跃软件、套餐、模式、TUN、代理端口(`proxy_env`)、系统代理与落地节点 | `python -m src.cli status --json` |
| `list-apps` | 已配置软件的 GUI/内核运行状态、可达性与鉴权状态 | `list-apps` |
| `switch-app <app>` | 切换代理软件（前置校验 + 严格互斥 + 失败自动回滚） | `switch-app clash-verge` |
| `stop-app [app\|all]` | 停止指定或全部代理软件，并自动清理死端口系统代理 | `stop-app` |
| `list-subs` | 列出订阅套餐（自动同步客户端实时新增/删除状态） | `list-subs` |
| `switch-sub <name>` | 切换订阅套餐（支持模糊匹配、跨软件切换、零重启幂等短路） | `switch-sub 快雷GO` |
| `list-nodes [--group G] [--all]` | 列出可选节点（默认过滤流量/到期伪节点，`--all` 显示全部） | `list-nodes` |
| `switch-node <node> [--group G]` | 切换节点（支持模糊匹配，默认打断旧长连接立即生效） | `switch-node "日本01"` |
| `best-node [--region R] [--url U]` | 按地区/关键词高并发测速并自动切换到最低延迟节点 | `best-node --region SG` |
| `set-mode <rule\|global\|direct>` | 切换出站模式并默认清理存量旧连接 | `set-mode rule` |
| `set-tun <on\|off>` | 开启 / 关闭 TUN 模式 | `set-tun on` |
| `test-node [node] [--url U]` | 并发测速（省略节点则高并发测整组，数秒完成） | `test-node` |
| `verify [--url U]` | 端到端实测数据面连通性、延迟及真实出口 IP/国家 | `verify --url https://api.openai.com` |
| `detect` | 探测当前环境 + 自动发现结果（secret 脱敏） | `detect` |
| `init` | 自动发现并补全 `config.json` | `init` |
| `enable-controller` | 一键开启 External Controller | `enable-controller` |
| `config-show` | 显示当前配置（secret 脱敏） | `config-show` |

---

## 5. 给 AI Agent 的最佳实践流程

如果你是被调用的 Agent，按以下流程操作最快、最稳：

1. **先校准状态**：调用 `status`（或 MCP `proxy_status`），获取 `active_app`、`mode`、`tun_enabled`、`proxy_env`、`main_group` 和 `effective_node`。
   - 若 `tun_enabled` 为 `false`，你在终端执行 `curl` / `git` / `pip` / `npm` 等子命令时，可直接把返回结果里的 `proxy_env`（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`）注入子进程环境变量。
2. **遇到超时 / 403 / 地区限制需要换节点**：直接调用 **`best-node --region <US|JP|SG|HK>`**（或 MCP `select_best_node`），可传入 `--url <目标网站>` 针对性测速并一步切换到最快可用节点，无需手动拉取全部节点列表逐个挑选。
3. **指定切换某节点或某套餐**：`switch-node` 与 `switch-sub` 均支持**唯一关键词模糊匹配**（如 `"美国1"`），且切换节点后会自动清空 Mihomo 存量长连接池，确保重试请求立刻走新节点。
4. **验证真实效果**：切换完成后调用 `verify --url <目标网址>`（或 MCP `verify_connectivity`），确认真实 HTTP 状态码与出口 IP 归属国符合预期。

---

## 6. MCP 接入

把本工具作为 MCP Server 接入支持 MCP 的 Agent（Claude Code、Trae、Cursor、Antigravity 等）：

```json
{
  "mcpServers": {
    "proxy-switcher": {
      "command": "D:\\MyCode\\projects\\proxy-switcher\\run_mcp.bat"
    }
  }
}
```

或显式使用 Python 模块启动：

```json
{
  "mcpServers": {
    "proxy-switcher": {
      "command": "python",
      "args": ["-m", "src.mcp_server"],
      "cwd": "D:\\MyCode\\projects\\proxy-switcher",
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

暴露的 14 个 MCP 工具：
`proxy_status`、`list_apps`、`switch_app`、`stop_app`、`list_subscriptions`、`switch_subscription`、`list_nodes`、`switch_node`、`select_best_node`、`set_mode`、`set_tun`、`test_node`、`verify_connectivity`、`detect`。

---

## 7. 配置文件 `config.json`

位置：优先读取用户级 `~/.proxy-switcher/config.json`，其次读取项目根目录 `config.json`（参考模板 `config.example.json`）。

- `extra_processes`：已内置 `FlClashCore` 与 Clash Verge 的 `verge-mihomo` / `verge-mihomo-alpha`，确保停止软件时彻底清理伴随内核进程。
- `default_group`：默认 `"PROXY"`；在 `rule` 模式下若当前订阅不存在该组名，工具会自动通过 Mihomo `/rules` 路由表与声明顺序精准定位真实主代理组（兼容机场自定义组名与 ACL4SSR「漏网之鱼 → 节点选择」二跳结构）。

> 安全提醒：`config.json` 已加入 `.gitignore`，请勿强制提交至公开仓库。

---

## 8. 运行自动化测试

```powershell
python -m unittest discover -s tests -v
```
