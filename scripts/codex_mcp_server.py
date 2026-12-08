#!/usr/bin/env python3
"""
零依赖 MCP Stdio Server：将本机 OpenAI Codex CLI（exec / resume / review）暴露为 MCP 工具，
供 Antigravity 自主拆解派单、审查验收及多轮打回返工。

设计要点：
1. 纯 Python 3 标准库；stdout 严格只输出合法单行 JSON-RPC 2.0 消息（全局锁保护），日志写 stderr。
2. 并发请求分发：tools/call 在独立工作线程执行，消除并行派单或查询时的队头阻塞。
3. 有界等待分片 + 后台 Job 注册表：单次 MCP 调用默认最多阻塞 120s（严格低于宿主 180s 超时红线），
   超时未完成则返回 status="running" 与 job_id，配合 codex_wait / codex_cancel 实现任意时长任务的断点续等与安全中止。
"""

import atexit
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SERVER_NAME = "codex-orchestrator"
SERVER_VERSION = "1.2.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_TEXT_CHARS = 24000
MAX_ACTIVITY_ITEMS = 8
MAX_FINISHED_JOBS = 50
DEFAULT_WAIT_SECONDS = 120
MAX_WAIT_SECONDS = 150
VALID_SANDBOXES = {"workspace-write", "read-only", "danger-full-access"}
VALID_REVIEW_MODES = {"uncommitted", "base", "commit"}
MODEL_TIER_DEFAULT_ALIASES = {"default", "fast"}
MODEL_TIER_STRONG_ALIASES = {"strong", "high"}

_STDOUT_LOCK = threading.Lock()


def _log(msg: str) -> None:
    """向 stderr 输出诊断日志，避免污染 MCP stdout 协议流。"""
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def _truncate(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    """按字符上限截断超长文本，保留头部上下文并标明截断长度。"""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n\n...[truncated {omitted} chars]"


def _is_executable_file(path: str) -> bool:
    """判断路径是否为可执行文件（Windows 下检查普通文件即可）。"""
    if not path or not os.path.isfile(path):
        return False
    if os.name == "nt":
        return True
    return os.access(path, os.X_OK)


def _resolve_codex_bin() -> str:
    """解析本机 codex 可执行文件路径：优先 CODEX_BIN，再查 PATH，最后回退常见安装目录。"""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if _is_executable_file(env_bin):
        return env_bin

    which_names = ("codex.cmd", "codex.exe", "codex") if os.name == "nt" else ("codex",)
    for name in which_names:
        which_bin = shutil.which(name)
        if which_bin:
            return which_bin

    candidates: List[str] = []
    home = Path.home()
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        if appdata:
            candidates.extend(
                [
                    str(Path(appdata) / "npm" / "codex.cmd"),
                    str(Path(appdata) / "npm" / "codex.exe"),
                ]
            )
        if localappdata:
            candidates.append(str(Path(localappdata) / "Volta" / "bin" / "codex.exe"))
        candidates.append(str(home / ".volta" / "bin" / "codex.exe"))
    else:
        candidates.extend(
            sorted(
                glob.glob(str(home / ".nvm/versions/node/*/bin/codex")),
                reverse=True,
            )
        )
        candidates.extend(
            sorted(
                glob.glob(str(home / ".fnm/node-versions/*/installation/bin/codex")),
                reverse=True,
            )
        )
        candidates.extend(
            [
                str(home / ".volta/bin/codex"),
                str(home / ".npm-global/bin/codex"),
                "/opt/homebrew/bin/codex",
                "/usr/local/bin/codex",
            ]
        )

    for candidate in candidates:
        if _is_executable_file(candidate):
            return candidate

    raise FileNotFoundError(
        "未找到 codex 可执行文件，请检查 CODEX_BIN 环境变量或确认已安装 @openai/codex。"
    )


def _resolve_model(raw_model: Any) -> Optional[str]:
    """解析模型参数，支持逻辑档位（default/strong）到环境变量的映射与具体模型名透传。"""
    if raw_model is not None and (not isinstance(raw_model, str) or not raw_model.strip()):
        raise ValueError("参数 model 若提供则必须是非空字符串")

    default_model = os.environ.get("CODEX_DEFAULT_MODEL", "").strip() or None
    strong_model = os.environ.get("CODEX_STRONG_MODEL", "").strip() or None

    if raw_model is None:
        return default_model

    val = raw_model.strip()
    lower = val.lower()
    if lower in MODEL_TIER_DEFAULT_ALIASES:
        return default_model
    if lower in MODEL_TIER_STRONG_ALIASES:
        return strong_model or default_model
    return val


def _validate_cwd(cwd: Any) -> str:
    """校验并返回存在的目录绝对路径。"""
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("参数 cwd 必须是非空目录路径")
    resolved = Path(cwd).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"工作目录不存在或不是目录: {resolved}")
    return str(resolved)


def _clamp_int(name: str, value: Any, default: int, minimum: int, maximum: int) -> int:
    """校验并返回指定闭区间内的整数参数。"""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"参数 {name} 必须是整数")
    if value < minimum or value > maximum:
        raise ValueError(f"参数 {name} 必须在 {minimum}..{maximum} 之间")
    return value


def _extract_session_id(obj: Any) -> Optional[str]:
    """从 Codex --json 事件对象中提取 session_id / thread_id。"""
    if not isinstance(obj, dict):
        return None
    for key in ("session_id", "thread_id", "sessionId", "threadId"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("session", "thread", "data", "payload"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_session_id(nested)
            if found:
                return found
    return None


def _extract_agent_text(obj: Any) -> Optional[str]:
    """从 JSONL 事件中兜底提取最后一条 agent 文本消息。"""
    if not isinstance(obj, dict):
        return None
    item = obj.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type", "")).lower()
        if item_type in ("agent_message", "assistant_message", "message"):
            text = item.get("text") or item.get("content")
            if isinstance(text, str) and text.strip():
                return text.strip()
    for key in ("last_agent_message", "final_message", "message", "text"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _summarize_event(event: Any) -> Optional[str]:
    """将 Codex JSONL 事件压缩成短进度摘要，供等待分片时观测进展。"""
    if not isinstance(event, dict):
        return None
    item = event.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type", "")).lower()
        if item_type == "command_execution":
            cmd = str(item.get("command") or "").strip()
            status = str(item.get("status") or "").strip()
            if cmd:
                prefix = f"[{status}] " if status else ""
                return _truncate(f"cmd {prefix}{cmd}".replace("\n", " "), 180)
        if item_type == "file_change":
            changes = item.get("changes")
            if isinstance(changes, list) and changes:
                paths = [str(c.get("path", "")).strip() for c in changes if isinstance(c, dict)]
                paths = [p for p in paths if p]
                if paths:
                    return _truncate(f"edit {', '.join(paths)}", 180)
        if item_type in ("agent_message", "assistant_message", "message"):
            text = item.get("text") or item.get("content")
            if isinstance(text, str) and text.strip():
                return _truncate(f"msg {text.strip().splitlines()[0]}", 180)
        if item_type:
            return item_type

    ev_type = str(event.get("type") or "").strip()
    if ev_type:
        return ev_type
    return None


def _is_ignored_stderr_line(line: str) -> bool:
    """过滤无害的 PATH alias 警告噪声。"""
    return "WARNING: proceeding, even though we could not create PATH aliases" in line


def _kill_process_group(proc: Optional[subprocess.Popen[str]]) -> None:
    """跨平台终止子进程及其子孙进程组，确保不会遗留孤儿进程。"""
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
            return

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


@dataclass
class CodexJob:
    """后台运行中的 Codex 任务状态与采集上下文。"""

    job_id: str
    tool: str
    cwd: str
    timeout_seconds: int
    parse_jsonl: bool
    sandbox: Optional[str] = None
    mode: Optional[str] = None
    model: Optional[str] = None
    requested_session_id: Optional[str] = None
    out_path: Optional[str] = None
    status: str = "running"
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    session_id: Optional[str] = None
    event_count: int = 0
    fallback_message: Optional[str] = None
    recent_activity: List[str] = field(default_factory=list)
    stdout_lines: List[str] = field(default_factory=list)
    stderr_lines: List[str] = field(default_factory=list)
    last_message: str = ""
    exit_code: Optional[int] = None
    timed_out: bool = False
    proc: Optional[subprocess.Popen[str]] = None
    done_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def append_activity(self, entry: Optional[str]) -> None:
        if not entry:
            return
        if self.recent_activity and self.recent_activity[-1] == entry:
            return
        self.recent_activity.append(entry)
        if len(self.recent_activity) > MAX_ACTIVITY_ITEMS:
            self.recent_activity = self.recent_activity[-MAX_ACTIVITY_ITEMS:]

    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round(max(0.0, end - self.started_at), 2)

    def resolved_session_id(self) -> Optional[str]:
        if self.session_id:
            return self.session_id
        if self.requested_session_id and self.requested_session_id.lower() != "last":
            return self.requested_session_id
        return None

    def to_payload(self) -> Dict[str, Any]:
        """构造对外返回的结构化字典（自动区分 running 与终态）。"""
        with self.lock:
            elapsed = self.elapsed_seconds()
            sid = self.resolved_session_id()
            if self.status == "running":
                payload: Dict[str, Any] = {
                    "ok": True,
                    "job_id": self.job_id,
                    "status": "running",
                    "tool": self.tool,
                    "cwd": self.cwd,
                    "elapsed_seconds": elapsed,
                    "timeout_seconds": self.timeout_seconds,
                    "event_count": self.event_count,
                    "recent_activity": list(self.recent_activity),
                    "next_action": (
                        f'任务仍在后台运行（已规避 MCP 3 分钟客户端超时）。'
                        f'请调用 codex_wait(job_id="{self.job_id}") 继续等待，'
                        f'或调用 codex_cancel(job_id="{self.job_id}") 中止任务。'
                    ),
                }
                if sid is not None:
                    payload["session_id"] = sid
                if self.sandbox is not None:
                    payload["sandbox"] = self.sandbox
                if self.mode is not None:
                    payload["mode"] = self.mode
                if self.model is not None:
                    payload["model"] = self.model
                return payload

            stderr_text = "\n".join(self.stderr_lines).strip()
            base: Dict[str, Any] = {
                "ok": self.status == "completed",
                "job_id": self.job_id,
                "status": self.status,
                "tool": self.tool,
                "timed_out": self.timed_out,
                "exit_code": self.exit_code if self.exit_code is not None else -1,
                "cwd": self.cwd,
                "elapsed_seconds": elapsed,
                "timeout_seconds": self.timeout_seconds,
            }
            if self.model is not None:
                base["model"] = self.model
            if self.tool == "codex_review":
                base["mode"] = self.mode
                base["output"] = _truncate("\n".join(self.stdout_lines).strip())
                base["stderr"] = _truncate(stderr_text)
                return base

            if self.sandbox is not None:
                base["sandbox"] = self.sandbox
            base["session_id"] = sid
            base["event_count"] = self.event_count
            base["last_message"] = _truncate(self.last_message)
            base["stderr"] = _truncate(stderr_text)
            return base

    def to_summary(self) -> Dict[str, Any]:
        """用于 list 查询的轻量任务摘要。"""
        with self.lock:
            return {
                "job_id": self.job_id,
                "status": self.status,
                "tool": self.tool,
                "cwd": self.cwd,
                "elapsed_seconds": self.elapsed_seconds(),
                "timeout_seconds": self.timeout_seconds,
                "session_id": self.resolved_session_id(),
                "event_count": self.event_count,
            }


class JobManager:
    """管理所有后台 Codex 任务的启动、跟踪、等待、取消与清理。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, CodexJob] = {}

    def _prune_locked(self) -> None:
        finished_ids = [jid for jid, j in self._jobs.items() if j.done_event.is_set()]
        excess = len(finished_ids) - MAX_FINISHED_JOBS
        for jid in finished_ids[: max(0, excess)]:
            self._jobs.pop(jid, None)

    def start_job(
        self,
        *,
        tool: str,
        cmd: List[str],
        cwd: str,
        stdin_text: Optional[str],
        timeout_seconds: int,
        parse_jsonl: bool,
        sandbox: Optional[str] = None,
        mode: Optional[str] = None,
        model: Optional[str] = None,
        requested_session_id: Optional[str] = None,
        out_path: Optional[str] = None,
    ) -> CodexJob:
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        job = CodexJob(
            job_id=job_id,
            tool=tool,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            parse_jsonl=parse_jsonl,
            sandbox=sandbox,
            mode=mode,
            model=model,
            requested_session_id=requested_session_id,
            out_path=out_path,
        )

        popen_kwargs: Dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if creationflags:
                popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        job.proc = proc

        with self._lock:
            self._prune_locked()
            self._jobs[job_id] = job

        writer_thread: Optional[threading.Thread] = None
        if stdin_text is not None and proc.stdin is not None:
            writer_thread = threading.Thread(
                target=self._write_stdin,
                args=(proc.stdin, stdin_text),
                daemon=True,
                name=f"{job_id}-stdin",
            )
            writer_thread.start()

        stdout_thread = threading.Thread(
            target=self._read_stdout,
            args=(job, proc),
            daemon=True,
            name=f"{job_id}-stdout",
        )
        stderr_thread = threading.Thread(
            target=self._read_stderr,
            args=(job, proc),
            daemon=True,
            name=f"{job_id}-stderr",
        )
        stdout_thread.start()
        stderr_thread.start()

        supervisor = threading.Thread(
            target=self._supervise,
            args=(job, proc, writer_thread, stdout_thread, stderr_thread),
            daemon=True,
            name=f"{job_id}-watch",
        )
        supervisor.start()
        return job

    @staticmethod
    def _write_stdin(pipe: Any, text: str) -> None:
        try:
            pipe.write(text)
            pipe.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    @staticmethod
    def _read_stdout(job: CodexJob, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if not job.parse_jsonl:
                    with job.lock:
                        job.stdout_lines.append(line)
                        if line.strip():
                            job.event_count += 1
                            job.append_activity(_truncate(line.strip(), 180))
                    continue

                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue

                sid = _extract_session_id(event)
                msg = _extract_agent_text(event)
                summary = _summarize_event(event)
                with job.lock:
                    job.event_count += 1
                    if job.session_id is None and sid:
                        job.session_id = sid
                    if msg:
                        job.fallback_message = msg
                    job.append_activity(summary)
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    @staticmethod
    def _read_stderr(job: CodexJob, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.rstrip("\r\n")
                if _is_ignored_stderr_line(line):
                    continue
                if line.strip():
                    with job.lock:
                        job.stderr_lines.append(line)
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    @staticmethod
    def _supervise(
        job: CodexJob,
        proc: subprocess.Popen[str],
        writer_thread: Optional[threading.Thread],
        stdout_thread: threading.Thread,
        stderr_thread: threading.Thread,
    ) -> None:
        try:
            try:
                proc.wait(timeout=job.timeout_seconds)
            except subprocess.TimeoutExpired:
                with job.lock:
                    was_cancelled = job.status == "cancelled"
                    if not was_cancelled:
                        job.timed_out = True
                _kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

            if writer_thread is not None:
                writer_thread.join(timeout=1)
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)

            out_message = ""
            if job.out_path and os.path.isfile(job.out_path):
                out_message = Path(job.out_path).read_text(encoding="utf-8", errors="replace").strip()

            with job.lock:
                if not out_message and job.fallback_message:
                    out_message = job.fallback_message
                job.last_message = out_message

                if job.finished_at is None:
                    job.finished_at = time.monotonic()

                if job.status == "cancelled":
                    job.exit_code = -1
                elif job.timed_out:
                    job.status = "timed_out"
                    job.exit_code = -1
                elif proc.returncode == 0:
                    job.status = "completed"
                    job.exit_code = 0
                else:
                    job.status = "failed"
                    job.exit_code = proc.returncode if proc.returncode is not None else -1
        finally:
            if job.out_path:
                try:
                    os.remove(job.out_path)
                except OSError:
                    pass
            job.done_event.set()

    def get(self, job_id: str) -> Optional[CodexJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [j.to_summary() for j in reversed(jobs)]

    def cancel(self, job_id: str) -> CodexJob:
        job = self.get(job_id)
        if job is None:
            raise ValueError(f"未找到指定 job_id: {job_id}")
        with job.lock:
            if job.status == "running":
                job.status = "cancelled"
                job.timed_out = False
                job.exit_code = -1
                job.finished_at = time.monotonic()
                proc = job.proc
            else:
                proc = None
        if proc is not None:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            job.done_event.set()
        return job

    def kill_all_running(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            with job.lock:
                proc = job.proc if job.status == "running" else None
                if proc is not None:
                    job.status = "cancelled"
                    job.exit_code = -1
                    job.finished_at = time.monotonic()
            if proc is not None:
                _kill_process_group(proc)
                job.done_event.set()


_JOB_MANAGER = JobManager()
atexit.register(_JOB_MANAGER.kill_all_running)


def _await_job(job: CodexJob, wait_seconds: int) -> Dict[str, Any]:
    """在有限时间内等待任务结束；未结束则返回可续等的 running 状态。"""
    if wait_seconds > 0:
        job.done_event.wait(timeout=wait_seconds)
    return job.to_payload()


def _handle_codex_exec(args: Dict[str, Any]) -> Dict[str, Any]:
    """启动 codex exec（通过 stdin 传入 prompt），在 wait_seconds 内返回结果或 running 句柄。"""
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("参数 prompt 必须是非空字符串")

    cwd = _validate_cwd(args.get("cwd"))
    sandbox = args.get("sandbox") or "workspace-write"
    if sandbox not in VALID_SANDBOXES:
        raise ValueError(f"参数 sandbox 必须是 {sorted(VALID_SANDBOXES)} 之一")

    resolved_model = _resolve_model(args.get("model"))

    worktree = bool(args.get("worktree", False))
    add_dirs = args.get("add_dirs") or []
    if not isinstance(add_dirs, list) or not all(isinstance(d, str) and d.strip() for d in add_dirs):
        raise ValueError("参数 add_dirs 必须是非空字符串列表")

    timeout_seconds = _clamp_int("timeout_seconds", args.get("timeout_seconds"), 600, 10, 1800)
    wait_seconds = _clamp_int(
        "wait_seconds", args.get("wait_seconds"), DEFAULT_WAIT_SECONDS, 0, MAX_WAIT_SECONDS
    )
    codex_bin = _resolve_codex_bin()

    with tempfile.NamedTemporaryFile(prefix="codex_exec_", suffix=".txt", delete=False) as tf:
        out_path = tf.name

    cmd: List[str] = [
        codex_bin,
        "exec",
        "-C",
        cwd,
        "-s",
        sandbox,
        "-c",
        'approval_policy="never"',
        "--json",
        "-o",
        out_path,
        "--skip-git-repo-check",
    ]
    if resolved_model:
        cmd.extend(["-m", resolved_model])
    if worktree:
        cmd.append("--worktree")
    for extra_dir in add_dirs:
        cmd.extend(["--add-dir", str(Path(extra_dir).expanduser().resolve())])
    cmd.append("-")

    try:
        job = _JOB_MANAGER.start_job(
            tool="codex_exec",
            cmd=cmd,
            cwd=cwd,
            stdin_text=prompt,
            timeout_seconds=timeout_seconds,
            parse_jsonl=True,
            sandbox=sandbox,
            model=resolved_model,
            out_path=out_path,
        )
    except Exception:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise

    return _await_job(job, wait_seconds)


def _handle_codex_resume(args: Dict[str, Any]) -> Dict[str, Any]:
    """启动 codex exec resume 继续指定会话或最近一次会话。"""
    session_id = args.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("参数 session_id 必须是非空字符串（可传 'last'）")

    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("参数 prompt 必须是非空字符串")

    cwd = _validate_cwd(args.get("cwd"))
    resolved_model = _resolve_model(args.get("model"))

    timeout_seconds = _clamp_int("timeout_seconds", args.get("timeout_seconds"), 600, 10, 1800)
    wait_seconds = _clamp_int(
        "wait_seconds", args.get("wait_seconds"), DEFAULT_WAIT_SECONDS, 0, MAX_WAIT_SECONDS
    )
    codex_bin = _resolve_codex_bin()

    with tempfile.NamedTemporaryFile(prefix="codex_resume_", suffix=".txt", delete=False) as tf:
        out_path = tf.name

    sid = session_id.strip()
    # codex exec resume 不接受 -C 参数，因此通过 subprocess cwd 固定工作目录。
    cmd: List[str] = [
        codex_bin,
        "exec",
        "resume",
        "-c",
        'approval_policy="never"',
        "--json",
        "-o",
        out_path,
        "--skip-git-repo-check",
    ]
    if resolved_model:
        cmd.extend(["-m", resolved_model])
    if sid.lower() == "last":
        cmd.append("--last")
    else:
        cmd.append(sid)
    cmd.append("-")

    try:
        job = _JOB_MANAGER.start_job(
            tool="codex_resume",
            cmd=cmd,
            cwd=cwd,
            stdin_text=prompt,
            timeout_seconds=timeout_seconds,
            parse_jsonl=True,
            model=resolved_model,
            requested_session_id=sid,
            out_path=out_path,
        )
    except Exception:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise

    return _await_job(job, wait_seconds)


def _handle_codex_review(args: Dict[str, Any]) -> Dict[str, Any]:
    """启动 codex review 对指定变更进行独立代码审查。"""
    cwd = _validate_cwd(args.get("cwd"))
    mode = args.get("mode") or "uncommitted"
    if mode not in VALID_REVIEW_MODES:
        raise ValueError(f"参数 mode 必须是 {sorted(VALID_REVIEW_MODES)} 之一")

    base = args.get("base")
    commit = args.get("commit")
    prompt = args.get("prompt")
    if prompt is not None and not isinstance(prompt, str):
        raise ValueError("参数 prompt 必须是字符串")
    resolved_model = _resolve_model(args.get("model"))

    timeout_seconds = _clamp_int("timeout_seconds", args.get("timeout_seconds"), 300, 10, 900)
    wait_seconds = _clamp_int(
        "wait_seconds", args.get("wait_seconds"), DEFAULT_WAIT_SECONDS, 0, MAX_WAIT_SECONDS
    )
    codex_bin = _resolve_codex_bin()

    cmd: List[str] = [codex_bin, "review"]
    if resolved_model:
        cmd.extend(["-c", f"model={json.dumps(resolved_model)}"])
    if mode == "uncommitted":
        cmd.append("--uncommitted")
    elif mode == "base":
        if not isinstance(base, str) or not base.strip():
            raise ValueError("mode='base' 时必须提供非空 base 分支名")
        cmd.extend(["--base", base.strip()])
    elif mode == "commit":
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError("mode='commit' 时必须提供非空 commit SHA")
        cmd.extend(["--commit", commit.strip()])

    stdin_text: Optional[str] = None
    if prompt and prompt.strip():
        cmd.append("-")
        stdin_text = prompt.strip()

    job = _JOB_MANAGER.start_job(
        tool="codex_review",
        cmd=cmd,
        cwd=cwd,
        stdin_text=stdin_text,
        timeout_seconds=timeout_seconds,
        parse_jsonl=False,
        mode=mode,
        model=resolved_model,
    )
    return _await_job(job, wait_seconds)


def _handle_codex_wait(args: Dict[str, Any]) -> Dict[str, Any]:
    """继续等待指定 job_id 完成，或传 'list' 查看全部任务摘要。"""
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("参数 job_id 必须是非空字符串（或传 'list' 查询所有任务）")

    jid = job_id.strip()
    if jid.lower() == "list":
        return {
            "ok": True,
            "tool": "codex_wait",
            "jobs": _JOB_MANAGER.list_jobs(),
        }

    job = _JOB_MANAGER.get(jid)
    if job is None:
        raise ValueError(f"未找到指定 job_id: {jid}")

    wait_seconds = _clamp_int(
        "wait_seconds", args.get("wait_seconds"), DEFAULT_WAIT_SECONDS, 0, MAX_WAIT_SECONDS
    )
    return _await_job(job, wait_seconds)


def _handle_codex_cancel(args: Dict[str, Any]) -> Dict[str, Any]:
    """中止仍在运行的后台 Codex 任务并强杀其子进程组。"""
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("参数 job_id 必须是非空字符串")

    job = _JOB_MANAGER.cancel(job_id.strip())
    return job.to_payload()


TOOLS_SPEC = [
    {
        "name": "codex_exec",
        "description": (
            "调用本机 OpenAI Codex CLI 非交互式执行编码、重构或调研任务。"
            "为避免 MCP 3 分钟客户端调用超时，单次调用最多阻塞 wait_seconds（默认 120s，上限 150s）；"
            "若超时未完成会返回 status='running' 与 job_id，请继续调用 codex_wait 等待完成。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "给 Codex 的明确任务说明书（含目标、涉及文件、约束与自检命令）。",
                },
                "cwd": {
                    "type": "string",
                    "description": "目标工作区根目录的绝对路径。",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                    "default": "workspace-write",
                    "description": "沙箱策略：编码改文件用 workspace-write，只读分析用 read-only。",
                },
                "model": {
                    "type": "string",
                    "description": "可选：逻辑档位（\"default\" / \"strong\"，由 CODEX_DEFAULT_MODEL / CODEX_STRONG_MODEL 映射）或具体模型名称。",
                },
                "worktree": {
                    "type": "boolean",
                    "default": False,
                    "description": "可选：是否在新建的托管 Git worktree 中隔离执行。",
                },
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：除主工作区外额外允许写入的目录路径列表。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 1800,
                    "default": 600,
                    "description": "可选：Codex 后台任务总超时秒数（10..1800，默认 600）。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 150,
                    "default": 120,
                    "description": "可选：本次同步等待上限秒数（0..150，默认 120；传 0 可立即并发派单）。",
                },
            },
            "required": ["prompt", "cwd"],
        },
    },
    {
        "name": "codex_resume",
        "description": (
            "恢复之前的 Codex 会话，提交 Antigravity 的审查意见、测试报错或返工指令。"
            "若返回 status='running'，请继续调用 codex_wait(job_id=...) 等待完成。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "codex_exec 返回的 session_id，或传 'last' 恢复最近一次会话。",
                },
                "prompt": {
                    "type": "string",
                    "description": "精准的返工指令、报错堆栈或补充要求。",
                },
                "cwd": {
                    "type": "string",
                    "description": "目标工作区根目录的绝对路径。",
                },
                "model": {
                    "type": "string",
                    "description": "可选：覆盖本次恢复使用的模型（支持 \"default\" / \"strong\" 或具体模型名称）。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 1800,
                    "default": 600,
                    "description": "可选：Codex 后台任务总超时秒数（10..1800，默认 600）。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 150,
                    "default": 120,
                    "description": "可选：本次同步等待上限秒数（0..150，默认 120）。",
                },
            },
            "required": ["session_id", "prompt", "cwd"],
        },
    },
    {
        "name": "codex_review",
        "description": (
            "调用本机 Codex CLI 对当前 Git 仓库变更执行独立非交互代码审查。"
            "若返回 status='running'，请继续调用 codex_wait(job_id=...) 获取审查结论。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "目标 Git 仓库的绝对路径。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["uncommitted", "base", "commit"],
                    "default": "uncommitted",
                    "description": "审查范围：未提交变更 / 相对某基线分支 / 指定 commit。",
                },
                "base": {
                    "type": "string",
                    "description": "mode='base' 时的基线分支名。",
                },
                "commit": {
                    "type": "string",
                    "description": "mode='commit' 时的提交 SHA。",
                },
                "prompt": {
                    "type": "string",
                    "description": "可选：附加的审查重点或规则说明。",
                },
                "model": {
                    "type": "string",
                    "description": "可选：覆盖本次审查使用的模型（支持 \"default\" / \"strong\" 或具体模型名称）。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 900,
                    "default": 300,
                    "description": "可选：审查总超时秒数（10..900，默认 300）。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 150,
                    "default": 120,
                    "description": "可选：本次同步等待上限秒数（0..150，默认 120）。",
                },
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "codex_wait",
        "description": (
            "续等由 codex_exec / codex_resume / codex_review 启动的后台任务直到完成或达到本次等待上限，"
            "返回最新进度或最终报告；传入 job_id='list' 可查看全部任务摘要。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "后台任务返回的 job_id，或传 'list' 查询当前会话所有任务状态。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 150,
                    "default": 120,
                    "description": "可选：本次等待上限秒数（0..150，默认 120；传 0 立即查询当前进度）。",
                },
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "codex_cancel",
        "description": (
            "中止指定 job_id 的后台 Codex 任务并终止其子进程组。"
            "若决定放弃等待由 Antigravity 直接接管编码，必须先调用此工具避免并发写文件冲突。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "要中止的后台任务 job_id。",
                },
            },
            "required": ["job_id"],
        },
    },
]

TOOL_HANDLERS = {
    "codex_exec": _handle_codex_exec,
    "codex_resume": _handle_codex_resume,
    "codex_review": _handle_codex_review,
    "codex_wait": _handle_codex_wait,
    "codex_cancel": _handle_codex_cancel,
}


def _write_message(payload: Dict[str, Any]) -> None:
    """线程安全地向 stdout 写出单行 JSON-RPC 消息并立即 flush。"""
    encoded = json.dumps(payload, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(encoded)
        sys.stdout.flush()


def _send_result(msg_id: Any, result: Dict[str, Any]) -> None:
    _write_message({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _send_error(msg_id: Any, code: int, message: str) -> None:
    _write_message({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def _execute_tool_call(msg_id: Any, tool_name: str, arguments: Dict[str, Any]) -> None:
    """在独立工作线程执行 tools/call，避免阻塞主读取循环或其它并发请求。"""
    try:
        payload = TOOL_HANDLERS[tool_name](arguments)
        is_error = not bool(payload.get("ok", False))
    except Exception as exc:
        payload = {
            "ok": False,
            "tool": tool_name,
            "error": str(exc),
        }
        is_error = True

    _send_result(
        msg_id,
        {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False, indent=2),
                }
            ],
            "isError": is_error,
        },
    )


def _handle_request(req: Dict[str, Any]) -> None:
    """处理单条 JSON-RPC 请求或通知。"""
    method = req.get("method")
    msg_id = req.get("id")
    params = req.get("params") or {}

    # 无 id 属于 JSON-RPC Notification（例如 notifications/cancelled），静默处理；
    # 后台任务生命周期交由 codex_wait / codex_cancel 显式管理，避免单次分段超时误杀进程。
    if "id" not in req or msg_id is None:
        return

    if method == "initialize":
        client_version = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
        _send_result(
            msg_id,
            {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return

    if method == "ping":
        _send_result(msg_id, {})
        return

    if method == "tools/list":
        _send_result(msg_id, {"tools": TOOLS_SPEC})
        return

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if tool_name not in TOOL_HANDLERS:
            _send_error(msg_id, -32602, f"未知工具: {tool_name}")
            return
        if not isinstance(arguments, dict):
            _send_error(msg_id, -32602, "tools/call 的 arguments 必须是 JSON 对象")
            return

        worker = threading.Thread(
            target=_execute_tool_call,
            args=(msg_id, tool_name, arguments),
            daemon=True,
            name=f"rpc-{tool_name}",
        )
        worker.start()
        return

    _send_error(msg_id, -32601, f"不支持的方法: {method}")


def main() -> int:
    """读取 stdin NDJSON 消息循环。"""
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _log(f"忽略非法 JSON 输入: {exc}")
                continue
            if not isinstance(req, dict):
                _log("忽略非对象 JSON-RPC 消息")
                continue
            try:
                _handle_request(req)
            except Exception as exc:
                _log(f"未捕获请求异常: {exc}")
                if "id" in req and req["id"] is not None:
                    _send_error(req["id"], -32603, f"服务器内部错误: {exc}")
    finally:
        _JOB_MANAGER.kill_all_running()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
