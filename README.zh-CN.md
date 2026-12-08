# Codex Orchestrator

[English](./README.md) | 简体中文

零依赖、跨平台的 **Antigravity 插件** 与 **MCP Stdio 桥接服务**。让 **Antigravity** 承担主架构师与验收官（调研、拆解任务书、核查 `git diff` 与运行测试），自动将中大型编码、单测编写、多轮打回修复和独立代码审查委派给本机 **OpenAI Codex CLI** 执行。

## 闭环工作流

```mermaid
flowchart LR
    A["Antigravity（架构师与验收官）"] -->|"1. 调研代码并起草任务书"| B{"改动规模 / 复杂度"}
    B -->|"轻量（<= 2 文件且 <= 50 行）"| C["Antigravity 直接修改"]
    B -->|"中大型（>= 3 文件或 > 50 行）"| D["codex_exec（model: default / strong）"]
    D -->|"返回 running（超过 120s）"| E["codex_wait 分段续等"]
    E -->|"完成"| F["Antigravity 独立核查 git diff 与测试"]
    D -->|"完成"| F
    F -->|"未通过（最多 3 轮）"| G["codex_resume 精准打回返工"]
    G --> F
    F -->|"通过"| H["按需 codex_review 交叉审查并交付"]
```

## 核心特性

- **零第三方依赖**：MCP Stdio Server 与安装脚本均基于纯 Python 3（`>= 3.10`）标准库实现，拉取即用。
- **规避 3 分钟 MCP 超时**：采用有界等待分片（`wait_seconds` 默认 `120s`、上限 `150s`）与后台 Job 注册表；长任务自动返回 `status="running"` 与 `job_id`，通过 `codex_wait` 断点续等。
- **并发不阻塞**：每次 `tools/call` 在独立工作线程中执行，支持 `wait_seconds=0` 并发派发多模块任务，同时保持 `ping` 与 `codex_wait(job_id="list")` 即时响应。
- **逻辑模型档位解耦**：规则与 Skill 使用账号无关的 `"default"` / `"strong"` 逻辑档位，通过环境变量 `CODEX_DEFAULT_MODEL` / `CODEX_STRONG_MODEL` 映射实际模型（也可随时指定具体模型名原样透传）。
- **全平台支持**：兼容 macOS、Linux 与 Windows（自动探测 `codex` / `codex.cmd` / `codex.exe`，POSIX 下用 `os.killpg`、Windows 下用 `taskkill /T /F` 清理整棵进程树）。

## 目录结构

```text
codex-orchestrator/
├── .github/workflows/ci.yml      # 三平台自动 CI（Ubuntu / macOS / Windows）
├── .gitignore                    # 忽略本机生成的 mcp_config.json 与缓存目录
├── LICENSE                       # MIT 开源协议
├── README.md                     # 英文说明文档
├── README.zh-CN.md               # 简体中文说明文档
├── install.py                    # 跨平台一键安装与安全卸载脚本
├── mcp_config.example.json       # 去硬编码的 MCP 配置模板
├── plugin.json                   # Antigravity 插件清单
├── rules/
│   └── AGENTS.md                 # 自动分流阈值与模型档位策略
├── scripts/
│   ├── codex_mcp_server.py       # 纯 Python 标准库实现的 MCP Stdio Server
│   └── test_codex_mcp_server.py  # 零额度消耗的 mock 端到端单测
└── skills/
    └── codex-orchestrator/
        └── SKILL.md              # 派单、验收与打回返工 SOP
```

## 快速安装与使用

### 1. 前置条件

确保本机已安装 Python 3（`>= 3.10`）与 `@openai/codex` CLI，并完成登录：

```bash
codex login status
```

### 2. 一键安装

克隆仓库并运行 `install.py`，脚本会自动探测当前 Python 解释器与 `codex` 可执行文件路径，将插件安装到 `~/.gemini/config/plugins/codex-orchestrator` 并生成本机 `mcp_config.json`：

```bash
git clone https://github.com/mianmiansiyuandao/codex-orchestrator.git
cd codex-orchestrator
python3 install.py
```

如需将逻辑档位 `default` / `strong` 绑定为你账号可用的模型，可在安装时指定：

```bash
python3 install.py --default-model <你的主力模型> --strong-model <你的强模型>
```

常用参数：

- `--target-dir <路径>`：安装到自定义插件目录。
- `--python <路径>` / `--codex <路径>`：手动覆盖自动探测的可执行文件路径。
- `--dry-run`：仅预览目标路径与即将生成的 `mcp_config.json`，不修改磁盘。
- `--uninstall`：安全卸载目标目录下的已安装插件（若目录缺少 `plugin.json` 或 `mcp_config.json` 会拒绝删除）。

> 安装完成或修改 `mcp_config.json` 后，请重启/重连 `codex-orchestrator` MCP Server（或重启客户端）以加载最新配置与工具定义。

## 模型档位与环境变量

| 环境变量 | 作用 | 未配置时的回退行为 |
| :--- | :--- | :--- |
| `CODEX_BIN` | 指定 `codex` / `codex.cmd` / `codex.exe` 绝对路径 | 自动从 `PATH` 及常见工具目录（`nvm`、`fnm`、`volta`、`npm`、Homebrew）探测 |
| `CODEX_DEFAULT_MODEL` | `model="default"` 或未传 `model` 时使用的主力模型 | 沿用本机 Codex CLI 默认配置（`~/.codex/config.toml`） |
| `CODEX_STRONG_MODEL` | `model="strong"` 时使用的强模型（复杂重构、疑难缺陷、返工升级、高风险审查） | 回退 `CODEX_DEFAULT_MODEL` 或本机 Codex CLI 默认配置 |

若在调用时直接传入具体模型名称（或在对话中口头指定），会原样透传给 Codex CLI。

## 提供的 MCP 工具

| 工具名称 | 功能说明 |
| :--- | :--- |
| `codex_exec` | 非交互执行 `codex exec`，通过 stdin 传入任务书，支持有界等待 `wait_seconds`（`0..150`，默认 `120`）、沙箱策略、可选 `worktree` / `add_dirs` 与 `model` 指定。 |
| `codex_resume` | 基于 `session_id`（或 `"last"`）恢复会话，传入精确报错/审查意见打回返工或升级模型。 |
| `codex_review` | 调用 `codex review` 对 `uncommitted` / `base` / `commit` 变更做独立审查，支持通过 `model` 参数覆盖模型（`-c model=...`）。 |
| `codex_wait` | 续等处于 `running` 状态的 `job_id` 直到完成，或传入 `job_id="list"` 查看全部任务状态。 |
| `codex_cancel` | 强杀指定 `job_id` 的后台进程树，确保人工接管前彻底终止后台写入，避免文件冲突。 |

## 本地开发与测试

全部单元测试基于本地 mock 脚本运行，不调用真实 API、不消耗额度：

```bash
python3 scripts/test_codex_mcp_server.py -v
```

## 常见问题

- **提示找不到 `codex`**：确认终端中 `codex --version` 可执行，或安装时传入 `--codex /path/to/codex`。
- **认证或额度异常**：在终端运行 `codex login status` 检查当前登录状态与额度。
- **修改服务端后参数未更新**：重启或重连 `codex-orchestrator` MCP Server，使宿主重新拉取 `tools/list`。

## 开源协议

基于 [MIT License](./LICENSE) 开源。
