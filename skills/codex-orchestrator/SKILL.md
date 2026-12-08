---
name: codex-orchestrator
description: >-
  当用户要求 Antigravity 指挥、委派或调度 OpenAI Codex 干活（例如“让 Codex 写代码”“全自动指挥 Codex 实现/修复”“交给 Codex 做代码审查”），或依据插件自动路由规则（rules/AGENTS.md）判定当前中大型编码/重构任务应自动委派给 Codex 执行时启用本技能。定义架构师（Antigravity）与执行工程师（Codex）之间的全自动派单、独立验收与闭环返工流程。
---

# 全自动指挥 Codex 编排规范

本技能通过 `codex-orchestrator` MCP 服务提供的 `codex_exec`、`codex_resume`、`codex_review`、`codex_wait` 和 `codex_cancel` 五个工具，将 **Antigravity**（架构与验收）和 **Codex CLI**（编码与修复）串联为全自动闭环。

## 1. 角色分工

- **Antigravity（主架构师 & 验收官）**：负责阅读代码、定位根因、拆解任务、起草结构化任务书、审查 Codex 产出的 `git diff`、亲自跑测试验证、决定打回返工或验收交付。
- **Codex（执行工程师）**：负责按照任务书修改文件、补充单测、执行自检并在收到反馈后定向返工。

## 2. 全自动闭环流程

### 第一步：派单前调研与拆解（Antigravity 亲自做）
禁止把模糊的一句话直接丢给 Codex。派单前必须先用自身只读工具了解相关文件与约定，并整理一份结构化任务书：
1. **目标与背景**：要解决什么问题或实现什么行为。
2. **涉及文件与边界**：明确列出要改哪些文件、不要改哪些无关文件。
3. **具体实现与接口契约**：函数签名、返回值、错误码、边界条件与项目规范（如中文注释、复用已有工具函数等）。
4. **验证标准**：Codex 完成后必须自跑的测试/检查命令。

### 第二步：派单给 Codex（`codex_exec` + `codex_wait`）
- 调用 `codex_exec`：
  - `cwd`：传入项目根目录绝对路径。
  - `sandbox`：需要改代码默认 `"workspace-write"`；仅做只读调研或排查分析用 `"read-only"`。
  - `model`：按任务复杂度显式选择逻辑档位 `"default"`（默认，由 `CODEX_DEFAULT_MODEL` 映射，适合常规中大型编码/单测/多文件迁移/大上下文任务）或 `"strong"`（由 `CODEX_STRONG_MODEL` 映射，适合跨模块核心重构、复杂并发/状态机/权限/一致性、疑难缺陷修复）；用户指定具体模型名时原样透传，并在派单前向用户简告选用的档位/模型与理由。
  - `worktree`：涉及高风险大改或希望先隔离分支验证时可设为 `true`。
  - `wait_seconds`：默认 `120`（上限 `150`，严格低于 Antigravity 宿主 3 分钟客户端调用超时）。若同时向多个模块/仓库派单，可传 `wait_seconds=0` 立即并发启动再分别续等。
- **长任务分段续等（关键）**：
  - 若 `codex_exec`（或 `codex_resume` / `codex_review`）返回 `status="running"`，这是为了避开 MCP 3 分钟超时的**正常分段返回，绝不能当成失败或直接降级手改**。
  - 应先简短告知用户正在续等进度，随后继续调用 `codex_wait(job_id=<返回的 job_id>)` 等待完成，直至 `status` 进入终态（`completed` / `failed` / `timed_out` / `cancelled`）。
  - 如果确实需要中途放弃等待并由 Antigravity 直接接管，**必须先调用 `codex_cancel(job_id=<job_id>)`** 终止后台进程，严禁让 Codex 进程与 Antigravity 同时改写同一工作区。
- 记下返回结果中的 **`session_id`**，以便后续打回返工沿用上下文。

### 第三步：独立验收（Antigravity 亲自把关）
**绝不盲信 Codex 自述的“已完成/测试全过”。**
`codex_exec` 返回后，Antigravity 必须亲自执行：
1. 查看工作区变更：`git status` 与 `git diff`，检查是否有越界修改、重复逻辑、遗漏边界或代码风格问题。
2. 亲自运行相关单测、构建或 lint 命令，核实真实输出结果。

### 第四步：不通过则精准打回返工（`codex_resume`）
如果验收发现缺陷、测试失败、遗漏需求或存在多余修改：
- 调用 `codex_resume(session_id=<上一步的 session_id>, cwd=<项目路径>, prompt=<返工意见>)`。
- 返工意见必须具体：写清**问题文件路径、行号、真实报错输出、预期行为**。
- 若默认档返工 1 轮后仍无法收敛复杂逻辑缺陷，在下一轮 `codex_resume` 中传入 `model="strong"` 升级接力。
- **收敛上限**：自动返工最多 **3 轮**。若第 3 轮后仍未通过，停止继续调用 Codex，整理当前 diff、报错根因和备选方案向用户汇报。

### 第五步：独立交叉审查（按需 `codex_review`）
当用户要求让 Codex 对现有改动做独立 Code Review 时，调用 `codex_review`（`mode="uncommitted"` / `"base"` / `"commit"`），并由 Antigravity 逐条核实建议的真实性后再汇报给用户。可通过 `model` 参数覆盖审查模型；高风险或核心架构改动优先传 `model="strong"`，常规改动使用 `model="default"`（或透传用户指定的具体模型名）。

## 3. 异常处理与边界

- 若 MCP 返回未登录、认证失效、额度耗尽或网络错误（如 `exit_code != 0` 且 `stderr` 提示认证/网络问题），立即停止派单并明确提示用户在终端检查 `codex login status` 或网络环境，**严禁尝试绕过鉴权或沙箱**。
- 在当前对话中如果有明显更适合并行的小块独立改动，可拆分成多个有明确文件边界的 `codex_exec` 任务，传 `wait_seconds=0` 立即并行派发后逐个 `codex_wait` 回收结果，避免两个任务同时写同一文件造成冲突。
