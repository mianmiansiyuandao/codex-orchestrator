#!/usr/bin/env python3
"""
端到端单元测试：通过真实 Stdio JSON-RPC 子进程 + 本地 mock codex 脚本，
验证 codex_mcp_server.py 的并发分发、防 3 分钟分段等待、codex_wait、codex_cancel 与超时强杀行为。
不调用真实 Codex CLI，也不消耗 API 额度。
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = Path(__file__).resolve().parent / "codex_mcp_server.py"
PYTHON_BIN = sys.executable

MOCK_CODEX_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
import time

args = sys.argv[1:]
subcmd = args[0] if args else ""

out_file = None
if "-o" in args:
    idx = args.index("-o")
    if idx + 1 < len(args):
        out_file = args[idx + 1]

stdin_data = sys.stdin.read() if "-" in args else ""
prompt_text = stdin_data.strip()

mode = "fast"
sleep_sec = 0.0
for token in prompt_text.split():
    if token.startswith("SLEEP="):
        sleep_sec = float(token.split("=", 1)[1])
        mode = "slow"
    elif token == "HANG":
        mode = "hang"

if subcmd == "review":
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    print(f"review ok: {' '.join(args)}")
    sys.exit(0)

# exec / resume
is_resume = len(args) >= 2 and args[1] == "resume"
sid = "sess-mock-123"
if is_resume:
    for a in args[2:]:
        if not a.startswith("-") and a != "-":
            sid = a
            break

print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
print(
    json.dumps({
        "type": "item.completed",
        "item": {"type": "command_execution", "command": "pytest -q", "status": "completed"},
    }),
    flush=True,
)

if mode == "hang":
    time.sleep(60)
elif sleep_sec > 0:
    time.sleep(sleep_sec)

if prompt_text == "ECHO_ARGS":
    msg = f"args:{' '.join(args)}"
else:
    msg = f"done:{'resume' if is_resume else 'exec'}:{prompt_text}"
if out_file:
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(msg)
print(
    json.dumps({
        "type": "item.completed",
        "item": {"type": "agent_message", "text": msg},
    }),
    flush=True,
)
sys.exit(0)
"""


class McpClient:
    """轻量 JSON-RPC NDJSON 客户端。"""

    def __init__(
        self,
        mock_bin: Path,
        workdir: Path,
        extra_env: Dict[str, str] | None = None,
        clear_model_env: bool = True,
    ) -> None:
        env = os.environ.copy()
        if clear_model_env:
            env.pop("CODEX_DEFAULT_MODEL", None)
            env.pop("CODEX_STRONG_MODEL", None)
        env["CODEX_BIN"] = str(mock_bin)
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [PYTHON_BIN, "-u", str(SERVER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=str(workdir),
        )
        self._next_id = 1

    def send(self, method: str, params: Dict[str, Any] | None = None) -> int:
        assert self.proc.stdin is not None
        msg_id = self._next_id
        self._next_id += 1
        req: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        return msg_id

    def notify(self, method: str, params: Dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        req: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()

    def recv(self) -> Dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr_left = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"MCP server EOF unexpectedly. stderr={stderr_left!r}")
        return json.loads(line)

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        req_id = self.send("tools/call", {"name": name, "arguments": arguments})
        while True:
            resp = self.recv()
            if resp.get("id") == req_id:
                result = resp["result"]
                payload = json.loads(result["content"][0]["text"])
                payload["_isError"] = result["isError"]
                return payload

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)


class CodexMcpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmpdir.name)
        self.mock_py = self.workdir / "mock_codex.py"
        self.mock_py.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
        self.mock_py.chmod(self.mock_py.stat().st_mode | stat.S_IXUSR)
        if os.name == "nt":
            self.mock_bin = self.workdir / "mock_codex.cmd"
            self.mock_bin.write_text(
                f'@echo off\r\n"{PYTHON_BIN}" "{self.mock_py}" %*\r\n',
                encoding="utf-8",
            )
        else:
            self.mock_bin = self.mock_py
        self.client = McpClient(self.mock_bin, self.workdir)

        init_id = self.client.send("initialize", {"protocolVersion": "2024-11-05"})
        init_resp = self.client.recv()
        self.assertEqual(init_resp["id"], init_id)
        self.assertEqual(init_resp["result"]["serverInfo"]["version"], "1.2.0")

    def tearDown(self) -> None:
        self.client.close()
        self.tmpdir.cleanup()

    def test_tools_list_includes_wait_cancel_and_bounded_wait_seconds(self) -> None:
        req_id = self.client.send("tools/list")
        resp = self.client.recv()
        self.assertEqual(resp["id"], req_id)
        tools = {t["name"]: t for t in resp["result"]["tools"]}
        self.assertEqual(
            set(tools.keys()),
            {"codex_exec", "codex_resume", "codex_review", "codex_wait", "codex_cancel"},
        )
        for name in ("codex_exec", "codex_resume", "codex_review", "codex_wait"):
            wait_prop = tools[name]["inputSchema"]["properties"]["wait_seconds"]
            self.assertEqual(wait_prop["maximum"], 150)
            self.assertEqual(wait_prop["default"], 120)
        self.assertIn("model", tools["codex_review"]["inputSchema"]["properties"])

    def test_fast_exec_and_resume_and_review_complete_directly(self) -> None:
        exec_res = self.client.call_tool(
            "codex_exec",
            {"prompt": "hello fast", "cwd": str(self.workdir), "wait_seconds": 10},
        )
        self.assertFalse(exec_res["_isError"])
        self.assertTrue(exec_res["ok"])
        self.assertEqual(exec_res["status"], "completed")
        self.assertEqual(exec_res["session_id"], "sess-mock-123")
        self.assertEqual(exec_res["last_message"], "done:exec:hello fast")

        resume_res = self.client.call_tool(
            "codex_resume",
            {
                "session_id": exec_res["session_id"],
                "prompt": "fix nit",
                "cwd": str(self.workdir),
                "wait_seconds": 10,
            },
        )
        self.assertFalse(resume_res["_isError"])
        self.assertEqual(resume_res["status"], "completed")
        self.assertEqual(resume_res["last_message"], "done:resume:fix nit")

        review_res = self.client.call_tool(
            "codex_review",
            {"cwd": str(self.workdir), "mode": "uncommitted", "wait_seconds": 10},
        )
        self.assertFalse(review_res["_isError"])
        self.assertEqual(review_res["status"], "completed")
        self.assertIn("review ok:", review_res["output"])

    def test_review_supports_model_override_and_rejects_empty_model(self) -> None:
        review_res = self.client.call_tool(
            "codex_review",
            {
                "cwd": str(self.workdir),
                "mode": "uncommitted",
                "model": "custom-review-model",
                "wait_seconds": 10,
            },
        )
        self.assertFalse(review_res["_isError"])
        self.assertTrue(review_res["ok"])
        self.assertEqual(review_res["status"], "completed")
        self.assertEqual(review_res["model"], "custom-review-model")
        self.assertIn('-c model="custom-review-model"', review_res["output"])

        bad_res = self.client.call_tool(
            "codex_review",
            {"cwd": str(self.workdir), "mode": "uncommitted", "model": "   "},
        )
        self.assertTrue(bad_res["_isError"])
        self.assertFalse(bad_res["ok"])
        self.assertIn("model", bad_res["error"])

    def test_model_tier_mapping_via_env_vars(self) -> None:
        tiered_client = McpClient(
            self.mock_bin,
            self.workdir,
            extra_env={
                "CODEX_DEFAULT_MODEL": "model-fast",
                "CODEX_STRONG_MODEL": "model-strong",
            },
        )
        try:
            init_id = tiered_client.send("initialize", {"protocolVersion": "2024-11-05"})
            init_resp = tiered_client.recv()
            self.assertEqual(init_resp["id"], init_id)

            implicit_default = tiered_client.call_tool(
                "codex_exec",
                {"prompt": "ECHO_ARGS", "cwd": str(self.workdir), "wait_seconds": 10},
            )
            self.assertFalse(implicit_default["_isError"])
            self.assertEqual(implicit_default["model"], "model-fast")
            self.assertIn("-m model-fast", implicit_default["last_message"])

            explicit_default = tiered_client.call_tool(
                "codex_exec",
                {"prompt": "ECHO_ARGS", "cwd": str(self.workdir), "model": "default", "wait_seconds": 10},
            )
            self.assertEqual(explicit_default["model"], "model-fast")
            self.assertIn("-m model-fast", explicit_default["last_message"])

            explicit_strong = tiered_client.call_tool(
                "codex_exec",
                {"prompt": "ECHO_ARGS", "cwd": str(self.workdir), "model": "strong", "wait_seconds": 10},
            )
            self.assertEqual(explicit_strong["model"], "model-strong")
            self.assertIn("-m model-strong", explicit_strong["last_message"])

            custom_model = tiered_client.call_tool(
                "codex_exec",
                {"prompt": "ECHO_ARGS", "cwd": str(self.workdir), "model": "custom-model-x", "wait_seconds": 10},
            )
            self.assertEqual(custom_model["model"], "custom-model-x")
            self.assertIn("-m custom-model-x", custom_model["last_message"])

            review_strong = tiered_client.call_tool(
                "codex_review",
                {"cwd": str(self.workdir), "mode": "uncommitted", "model": "strong", "wait_seconds": 10},
            )
            self.assertEqual(review_strong["model"], "model-strong")
            self.assertIn('-c model="model-strong"', review_strong["output"])
        finally:
            tiered_client.close()

    def test_model_tier_fallback_when_env_unset(self) -> None:
        for tier in ("default", "strong"):
            res = self.client.call_tool(
                "codex_exec",
                {"prompt": "ECHO_ARGS", "cwd": str(self.workdir), "model": tier, "wait_seconds": 10},
            )
            self.assertFalse(res["_isError"])
            self.assertNotIn("model", res)
            self.assertNotIn(" -m ", res["last_message"])

    def test_install_script_generates_portable_mcp_config(self) -> None:
        if str(PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(PLUGIN_ROOT))
        import install

        target = self.workdir / "installed-plugin"
        result = install.install_plugin(
            source_dir=PLUGIN_ROOT,
            target_dir=target,
            python_bin=sys.executable,
            codex_bin=str(self.mock_bin),
            default_model="model-fast",
            strong_model="model-strong",
        )
        self.assertTrue(result["codex_found"])
        self.assertTrue((target / "plugin.json").is_file())
        self.assertTrue((target / "README.md").is_file())
        self.assertTrue((target / "README.zh-CN.md").is_file())
        self.assertTrue((target / "LICENSE").is_file())
        self.assertTrue((target / "rules" / "AGENTS.md").is_file())
        self.assertTrue((target / "skills" / "codex-orchestrator" / "SKILL.md").is_file())
        self.assertTrue((target / "scripts" / "codex_mcp_server.py").is_file())

        cfg_file = target / "mcp_config.json"
        self.assertTrue(cfg_file.is_file())
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        srv = cfg["mcpServers"]["codex-orchestrator"]
        self.assertEqual(srv["command"], sys.executable)
        self.assertEqual(srv["args"], ["-u", str(target.resolve() / "scripts" / "codex_mcp_server.py")])
        self.assertEqual(srv["env"]["CODEX_BIN"], str(self.mock_bin))
        self.assertEqual(srv["env"]["CODEX_DEFAULT_MODEL"], "model-fast")
        self.assertEqual(srv["env"]["CODEX_STRONG_MODEL"], "model-strong")

        example_text = (PLUGIN_ROOT / "mcp_config.example.json").read_text(encoding="utf-8")
        self.assertNotIn("/Users/", example_text)
        self.assertNotIn("homebrew", example_text)

    def test_install_script_uninstall_and_safety_guard(self) -> None:
        if str(PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(PLUGIN_ROOT))
        import install

        target = self.workdir / "plugin-to-remove"
        install.install_plugin(
            source_dir=PLUGIN_ROOT,
            target_dir=target,
            python_bin=sys.executable,
            codex_bin=str(self.mock_bin),
        )
        self.assertTrue(target.is_dir())

        removed = install.uninstall_plugin(target_dir=target)
        self.assertTrue(removed["exists"])
        self.assertTrue(removed["removed"])
        self.assertFalse(target.exists())

        missing = install.uninstall_plugin(target_dir=target)
        self.assertFalse(missing["exists"])
        self.assertFalse(missing["removed"])

        plain_dir = self.workdir / "plain-dir"
        plain_dir.mkdir()
        (plain_dir / "keep.txt").write_text("do not delete", encoding="utf-8")
        with self.assertRaises(ValueError):
            install.uninstall_plugin(target_dir=plain_dir)
        self.assertTrue((plain_dir / "keep.txt").is_file())

    def test_slow_task_splits_cleanly_then_finishes_via_codex_wait(self) -> None:
        start = time.monotonic()
        first = self.client.call_tool(
            "codex_exec",
            {"prompt": "SLEEP=2.2 slow-build", "cwd": str(self.workdir), "wait_seconds": 1},
        )
        elapsed_first = time.monotonic() - start
        self.assertLess(elapsed_first, 2.0)
        self.assertFalse(first["_isError"])
        self.assertTrue(first["ok"])
        self.assertEqual(first["status"], "running")
        self.assertTrue(first["job_id"].startswith("job_"))
        self.assertEqual(first["session_id"], "sess-mock-123")
        self.assertGreaterEqual(first["event_count"], 1)

        # notifications/cancelled（客户端分段放弃时常见通知）不得杀掉后台运行中的任务
        self.client.notify("notifications/cancelled", {"requestId": 999})

        second = self.client.call_tool(
            "codex_wait",
            {"job_id": first["job_id"], "wait_seconds": 10},
        )
        self.assertFalse(second["_isError"])
        self.assertTrue(second["ok"])
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["last_message"], "done:exec:SLEEP=2.2 slow-build")

    def test_parallel_dispatch_has_no_head_of_line_blocking(self) -> None:
        t0 = time.monotonic()
        id1 = self.client.send(
            "tools/call",
            {
                "name": "codex_exec",
                "arguments": {"prompt": "SLEEP=1.5 job1", "cwd": str(self.workdir), "wait_seconds": 0},
            },
        )
        id2 = self.client.send(
            "tools/call",
            {
                "name": "codex_exec",
                "arguments": {"prompt": "SLEEP=1.5 job2", "cwd": str(self.workdir), "wait_seconds": 0},
            },
        )
        ping_id = self.client.send("ping")

        responses = {}
        while len(responses) < 3:
            msg = self.client.recv()
            responses[msg["id"]] = msg

        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(responses[ping_id]["result"], {})
        job1 = json.loads(responses[id1]["result"]["content"][0]["text"])
        job2 = json.loads(responses[id2]["result"]["content"][0]["text"])
        self.assertEqual(job1["status"], "running")
        self.assertEqual(job2["status"], "running")

        listing = self.client.call_tool("codex_wait", {"job_id": "list"})
        self.assertGreaterEqual(len(listing["jobs"]), 2)

        r1 = self.client.call_tool("codex_wait", {"job_id": job1["job_id"], "wait_seconds": 10})
        r2 = self.client.call_tool("codex_wait", {"job_id": job2["job_id"], "wait_seconds": 10})
        self.assertEqual(r1["status"], "completed")
        self.assertEqual(r2["status"], "completed")

    def test_codex_cancel_kills_running_job(self) -> None:
        started = self.client.call_tool(
            "codex_exec",
            {"prompt": "HANG cancel-me", "cwd": str(self.workdir), "wait_seconds": 0},
        )
        self.assertEqual(started["status"], "running")

        cancelled = self.client.call_tool("codex_cancel", {"job_id": started["job_id"]})
        self.assertTrue(cancelled["_isError"])
        self.assertFalse(cancelled["ok"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["exit_code"], -1)
        self.assertFalse(cancelled["timed_out"])

    def test_total_timeout_kills_process_and_marks_timed_out(self) -> None:
        first = self.client.call_tool(
            "codex_exec",
            {
                "prompt": "HANG timeout-me",
                "cwd": str(self.workdir),
                "timeout_seconds": 10,
                "wait_seconds": 1,
            },
        )
        self.assertEqual(first["status"], "running")

        final = self.client.call_tool(
            "codex_wait",
            {"job_id": first["job_id"], "wait_seconds": 15},
        )
        self.assertTrue(final["_isError"])
        self.assertFalse(final["ok"])
        self.assertEqual(final["status"], "timed_out")
        self.assertTrue(final["timed_out"])
        self.assertEqual(final["exit_code"], -1)

    def test_rejects_wait_seconds_exceeding_150(self) -> None:
        bad = self.client.call_tool(
            "codex_exec",
            {"prompt": "hi", "cwd": str(self.workdir), "wait_seconds": 200},
        )
        self.assertTrue(bad["_isError"])
        self.assertFalse(bad["ok"])
        self.assertIn("0..150", bad["error"])


if __name__ == "__main__":
    unittest.main()
