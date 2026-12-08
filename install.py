#!/usr/bin/env python3
"""
跨平台安装脚本（纯 Python 3 标准库，支持 macOS / Linux / Windows）。

将 codex-orchestrator 插件安装到 Antigravity 插件目录，并自动探测本机
Python 3 与 codex CLI 路径，生成去硬编码的 mcp_config.json；也支持安全卸载。
"""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_TARGET_DIR = Path.home() / ".gemini" / "config" / "plugins" / "codex-orchestrator"
DISTRIBUTABLE_FILES = (
    "plugin.json",
    "README.md",
    "README.zh-CN.md",
    "LICENSE",
    "mcp_config.example.json",
    ".gitignore",
    "install.py",
)
DISTRIBUTABLE_DIRS = ("rules", "skills")
DISTRIBUTABLE_SCRIPTS = ("codex_mcp_server.py", "test_codex_mcp_server.py")


def _detect_codex_bin(source_dir: Path, explicit_codex: Optional[str] = None) -> tuple[str, bool]:
    """探测本机 codex 可执行文件路径，返回 (路径或命令名, 是否探测到真实路径)。"""
    if explicit_codex and explicit_codex.strip():
        candidate = str(Path(explicit_codex.strip()).expanduser())
        return candidate, True

    scripts_dir = source_dir / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import codex_mcp_server

    try:
        return codex_mcp_server._resolve_codex_bin(), True
    except FileNotFoundError:
        return "codex", False


def _build_env(
    codex_bin: str,
    codex_found: bool,
    default_model: Optional[str],
    strong_model: Optional[str],
) -> Dict[str, str]:
    """构造 mcp_config.json 中的 env 字段。"""
    env: Dict[str, str] = {}
    if codex_found:
        env["CODEX_BIN"] = codex_bin
        codex_dir = str(Path(codex_bin).parent)
        base_path = os.environ.get("PATH", "")
        path_parts = [p for p in base_path.split(os.pathsep) if p] if base_path else []
        if codex_dir and codex_dir not in path_parts:
            path_parts.insert(0, codex_dir)
        if path_parts:
            env["PATH"] = os.pathsep.join(path_parts)

    if default_model and default_model.strip():
        env["CODEX_DEFAULT_MODEL"] = default_model.strip()
    if strong_model and strong_model.strip():
        env["CODEX_STRONG_MODEL"] = strong_model.strip()
    return env


def _copy_plugin_files(source_dir: Path, target_dir: Path) -> None:
    """将可分发文件复制到目标插件目录，跳过本机配置与缓存文件。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel_file in DISTRIBUTABLE_FILES:
        src = source_dir / rel_file
        if src.is_file():
            shutil.copy2(src, target_dir / rel_file)

    ignore = shutil.ignore_patterns("__pycache__", "*.py[cod]", ".DS_Store", ".pytest_cache", ".git")
    for rel_dir in DISTRIBUTABLE_DIRS:
        src_dir = source_dir / rel_dir
        if src_dir.is_dir():
            shutil.copytree(src_dir, target_dir / rel_dir, dirs_exist_ok=True, ignore=ignore)

    target_scripts = target_dir / "scripts"
    target_scripts.mkdir(parents=True, exist_ok=True)
    for script_name in DISTRIBUTABLE_SCRIPTS:
        src_script = source_dir / "scripts" / script_name
        if src_script.is_file():
            shutil.copy2(src_script, target_scripts / script_name)


def install_plugin(
    *,
    source_dir: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    python_bin: Optional[str] = None,
    codex_bin: Optional[str] = None,
    default_model: Optional[str] = None,
    strong_model: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """安装插件并生成本机 mcp_config.json，返回安装详情与生成的配置。"""
    src = (source_dir or Path(__file__).resolve().parent).resolve()
    dst = (target_dir or DEFAULT_TARGET_DIR).expanduser().resolve()
    py_path = (python_bin or sys.executable).strip()
    resolved_codex, codex_found = _detect_codex_bin(src, codex_bin)

    config: Dict[str, Any] = {
        "mcpServers": {
            "codex-orchestrator": {
                "command": py_path,
                "args": ["-u", str(dst / "scripts" / "codex_mcp_server.py")],
                "env": _build_env(resolved_codex, codex_found, default_model, strong_model),
            }
        }
    }

    if not dry_run:
        if src != dst:
            _copy_plugin_files(src, dst)
        else:
            dst.mkdir(parents=True, exist_ok=True)
        config_path = dst / "mcp_config.json"
        config_path.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return {
        "source_dir": str(src),
        "target_dir": str(dst),
        "config_path": str(dst / "mcp_config.json"),
        "codex_found": codex_found,
        "codex_bin": resolved_codex,
        "dry_run": dry_run,
        "config": config,
    }


def uninstall_plugin(
    *,
    target_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """安全卸载已安装的插件目录，拒绝删除系统根目录、家目录或非插件目录。"""
    dst = (target_dir or DEFAULT_TARGET_DIR).expanduser().resolve()
    home = Path.home().resolve()
    if dst.parent == dst or dst == home:
        raise ValueError(f"安全拒绝：禁止卸载受保护目录: {dst}")

    if not dst.exists():
        return {
            "target_dir": str(dst),
            "exists": False,
            "removed": False,
            "dry_run": dry_run,
        }

    if not dst.is_dir():
        raise ValueError(f"安全拒绝：目标路径不是目录: {dst}")

    has_marker = (dst / "plugin.json").is_file() or (dst / "mcp_config.json").is_file()
    if not has_marker:
        raise ValueError(
            f"安全拒绝：目标目录缺少 plugin.json 或 mcp_config.json，疑似非插件目录: {dst}"
        )

    if not dry_run:
        shutil.rmtree(dst)

    return {
        "target_dir": str(dst),
        "exists": True,
        "removed": not dry_run,
        "dry_run": dry_run,
    }


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="安装或卸载 codex-orchestrator 插件，并生成本机 mcp_config.json。"
    )
    parser.add_argument(
        "--target-dir",
        type=Path,
        default=DEFAULT_TARGET_DIR,
        help=f"目标插件目录（默认: {DEFAULT_TARGET_DIR}）",
    )
    parser.add_argument(
        "--python",
        dest="python_bin",
        default=sys.executable,
        help="Python 3 可执行文件路径（默认: 当前解释器 sys.executable）",
    )
    parser.add_argument(
        "--codex",
        dest="codex_bin",
        default=None,
        help="codex CLI 可执行文件路径（默认: 自动探测）",
    )
    parser.add_argument(
        "--default-model",
        default=None,
        help="可选：写入 CODEX_DEFAULT_MODEL 的默认主力模型名",
    )
    parser.add_argument(
        "--strong-model",
        default=None,
        help="可选：写入 CODEX_STRONG_MODEL 的高复杂度强模型名",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="安全卸载指定目标目录下的已安装插件",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅预览目标路径与操作结果，不写入或删除磁盘文件",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    if args.uninstall:
        result = uninstall_plugin(
            target_dir=args.target_dir,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    result = install_plugin(
        target_dir=args.target_dir,
        python_bin=args.python_bin,
        codex_bin=args.codex_bin,
        default_model=args.default_model,
        strong_model=args.strong_model,
        dry_run=args.dry_run,
    )
    if not result["codex_found"]:
        sys.stderr.write(
            "[codex-orchestrator] 警告: 未自动探测到 codex 可执行文件，已回退默认命令名 'codex'，"
            "请确认已安装 @openai/codex 或通过 --codex 指定路径。\n"
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
