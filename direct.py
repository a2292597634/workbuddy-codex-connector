"""Start the MCP connector directly from WorkBuddy's custom connector settings."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install import PACKAGE, SKILL, assistant_rule, find_codex, json_file, safe_write
from bridge import Options, serve

PREVIOUS_SKILL = "9e1a2cf8ec3807a8528aadcf21ccbe812af8298c8a04166daa456dbac6c29ce5"


def skill_hash(content):
    return sha256(content.replace(b"\r\n", b"\n")).hexdigest()


def prepare(data, claw):
    if not data.is_dir():
        raise ValueError("找不到 WorkBuddy 数据目录，请先打开 WorkBuddy。")
    config = json_file(data / "app/app-config.json", {})
    workspace = Path(config.get("defaultWorkspacePath") or Path.home() / "WorkBuddy")
    if claw is None and not workspace.is_absolute():
        raise ValueError("WorkBuddy 默认任务目录不是绝对路径，请在 MCP 参数里指定 --claw-dir。")
    claw = (claw or workspace / "Claw").expanduser().resolve()
    state = data / "codex-connector-direct"
    state.mkdir(parents=True, exist_ok=True)
    rule = claw / "CODEBUDDY.md"
    existing = rule.read_bytes() if rule.is_file() else b""
    updated = assistant_rule(existing)
    skill = data / "skills" / SKILL / "SKILL.md"
    bundled = (PACKAGE / "skills" / SKILL / "SKILL.md").read_bytes()
    marker = state / "skill-sha256"
    installed = skill.read_bytes() if skill.is_file() else b""
    previous = marker.read_text(encoding="ascii").strip() if marker.is_file() else PREVIOUS_SKILL
    if not skill.exists() or skill_hash(installed) == previous:
        if installed != bundled:
            safe_write(skill, bundled)
        if previous != skill_hash(bundled):
            safe_write(marker, skill_hash(bundled).encode("ascii"))
    if updated != existing:
        safe_write(rule, updated)
    return claw, state


def main():
    parser = argparse.ArgumentParser(description="启动 WorkBuddy Codex MCP")
    parser.add_argument("--workbuddy-home", type=Path, default=Path.home() / ".workbuddy")
    parser.add_argument("--claw-dir", type=Path)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--codex-home", type=Path)
    args = parser.parse_args()
    data = args.workbuddy_home.expanduser().resolve()
    codex = find_codex(args.codex)
    home = (args.codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")).expanduser().resolve()
    claw, state = prepare(data, args.claw_dir)
    fallback = state / "workspace"
    fallback.mkdir(exist_ok=True)
    serve(Options(str(codex), home, fallback, (data, claw), state))


if __name__ == "__main__":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"WorkBuddy Codex MCP 启动失败。{error}", file=sys.stderr)
        sys.exit(1)
