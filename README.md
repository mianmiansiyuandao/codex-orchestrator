# Codex Orchestrator

English | [简体中文](./README.zh-CN.md)

A zero-dependency, cross-platform **Antigravity plugin** and **MCP stdio bridge** that turns **Antigravity** into the architect and reviewer while delegating multi-file coding, test generation, multi-round fixes, and independent code reviews to your local **OpenAI Codex CLI**.

## How the Workflow Works

```mermaid
flowchart LR
    A["Antigravity (Architect & Reviewer)"] -->|"1. Investigate & draft spec"| B{"Task size / complexity"}
    B -->|"Small (<= 2 files, <= 50 lines)"| C["Edit directly in Antigravity"]
    B -->|"Medium/Large (>= 3 files or > 50 lines)"| D["codex_exec (model: default / strong)"]
    D -->|"Status: running (> 120s)"| E["codex_wait (poll chunk)"]
    E -->|"Done"| F["Antigravity verifies git diff & tests"]
    D -->|"Done"| F
    F -->|"Failed (<= 3 rounds)"| G["codex_resume (with exact errors)"]
    G --> F
    F -->|"Passed"| H["Optional codex_review & deliver"]
```

## Key Features

- **Zero External Dependencies**: Pure Python 3 standard library (`>= 3.10`) for both the MCP stdio server and the installer.
- **Bypasses the 3-Minute MCP Timeout**: Uses bounded wait slices (`wait_seconds` defaults to `120`, max `150`) and a background job registry. Long tasks return `status="running"` with a `job_id` so the host can resume with `codex_wait`.
- **Parallel Dispatch Without Head-of-Line Blocking**: Each `tools/call` executes on a worker thread, allowing concurrent `codex_exec` calls (`wait_seconds=0`) and responsive `ping` / `codex_wait(job_id="list")` queries.
- **Logical Model Tiers (`default` vs `strong`)**: Rules and skills stay decoupled from any specific account or model catalog by mapping `"default"` and `"strong"` through `CODEX_DEFAULT_MODEL` / `CODEX_STRONG_MODEL` (or passing explicit model names verbatim).
- **Cross-Platform Process Management**: Supports macOS, Linux, and Windows (`codex` / `codex.cmd` / `codex.exe` discovery, plus process-group / process-tree termination via `os.killpg` on POSIX and `taskkill /T /F` on Windows).

## Repository Structure

```text
codex-orchestrator/
├── .github/workflows/ci.yml      # Cross-platform CI (Ubuntu, macOS, Windows)
├── .gitignore                    # Ignores generated mcp_config.json and caches
├── LICENSE                       # MIT License
├── README.md                     # English documentation
├── README.zh-CN.md               # Simplified Chinese documentation
├── install.py                    # Cross-platform installer & uninstaller
├── mcp_config.example.json       # Portable MCP configuration template
├── plugin.json                   # Antigravity plugin manifest
├── rules/
│   └── AGENTS.md                 # Auto-routing & model-tier selection rules
├── scripts/
│   ├── codex_mcp_server.py       # Zero-dependency MCP stdio server
│   └── test_codex_mcp_server.py  # Mocked end-to-end tests (0 token cost)
└── skills/
    └── codex-orchestrator/
        └── SKILL.md              # Delegation, verification & rework SOP
```

## Quick Start

### 1. Prerequisites

Ensure Python 3 (`>= 3.10`) and `@openai/codex` CLI are installed and authenticated on your machine:

```bash
codex login status
```

### 2. Install the Plugin

Clone the repository and run `install.py`. It automatically detects your Python executable and `codex` binary, copies the plugin into `~/.gemini/config/plugins/codex-orchestrator`, and generates a local `mcp_config.json`:

```bash
git clone https://github.com/mianmiansiyuandao/codex-orchestrator.git
cd codex-orchestrator
python3 install.py
```

Bind your preferred models to the `default` and `strong` tiers during installation if desired:

```bash
python3 install.py --default-model <your-fast-model> --strong-model <your-strong-model>
```

Useful installer options:

- `--target-dir <path>`: Install to a custom plugin directory.
- `--python <path>` / `--codex <path>`: Override auto-detected executable paths.
- `--dry-run`: Preview the target directory and generated `mcp_config.json` without writing files.
- `--uninstall`: Safely remove the installed plugin directory (refuses to delete directories without `plugin.json` or `mcp_config.json`).

> Restart or reconnect the `codex-orchestrator` MCP server (or restart your IDE/client) after installing or modifying `mcp_config.json`.

## Model Tiers & Environment Variables

| Variable | Purpose | Fallback when unset |
| :--- | :--- | :--- |
| `CODEX_BIN` | Explicit path to `codex` / `codex.cmd` / `codex.exe` | Auto-discovered from `PATH` and common managers (`nvm`, `fnm`, `volta`, `npm`, Homebrew) |
| `CODEX_DEFAULT_MODEL` | Model used when `model="default"` or `model` is omitted | Uses your local Codex CLI default config (`~/.codex/config.toml`) |
| `CODEX_STRONG_MODEL` | Model used when `model="strong"` (complex refactors, subtle bugs, escalation, high-risk reviews) | Falls back to `CODEX_DEFAULT_MODEL` or local Codex CLI default |

Passing any concrete model name (or asking Antigravity to use a specific model in chat) forwards that model name directly to Codex CLI.

## MCP Tools

| Tool | Description |
| :--- | :--- |
| `codex_exec` | Starts a non-interactive `codex exec` task with prompt via stdin, bounded `wait_seconds` (`0..150`, default `120`), sandbox mode, optional `worktree` / `add_dirs`, and `model` override. |
| `codex_resume` | Resumes a previous `session_id` (or `"last"`) with concrete review feedback, test errors, or model escalation. |
| `codex_review` | Runs `codex review` against `"uncommitted"`, `"base"`, or `"commit"` changes with optional `model` (`-c model=...`). |
| `codex_wait` | Continues waiting on a `running` `job_id`, or queries all active/recent jobs with `job_id="list"`. |
| `codex_cancel` | Terminates a running background Codex process tree so Antigravity can safely take over without write conflicts. |

## Development & Testing

All unit tests run against a local mock `codex` script and consume zero API quota:

```bash
python3 scripts/test_codex_mcp_server.py -v
```

## Troubleshooting

- **Codex CLI not found**: Verify `codex --version` works in your terminal, or pass `--codex /path/to/codex` to `install.py`.
- **Auth or quota errors**: Run `codex login status` in your terminal to confirm your CLI session is active.
- **Updated tool schema not visible**: Restart or reconnect the `codex-orchestrator` MCP server so the host reloads `tools/list`.

## License

Released under the [MIT License](./LICENSE).
