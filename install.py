"""Install this local MCP + Skill connector in a WorkBuddy user profile."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

PACKAGE = Path(__file__).resolve().parent
sys.path.insert(0, str(PACKAGE / "bridge"))

from discovery import find_codex


ID = "workbuddy-codex"
SKILL = "codex-thread-routing"
START = "<!-- workbuddy-codex-connector:start -->"
END = "<!-- workbuddy-codex-connector:end -->"
OLD_CLAW_PARAGRAPH = (
    "收到微信消息时，使用 `codex-thread-routing` 技能，把本轮原文交给本地 `route_codex`，"
    "再按工具处理结果回复当前聊天。项目目录跟随本机 Codex 的项目列表。选中可直接读写的项目对话后，用户发任务即可开始。"
)
RULE = (
    "收到微信的普通任务、/open、/status、Codex 状态或退出 Codex 时，第一个工具调用直接使用 "
    "mcp__workbuddy-codex__route_codex，传入本轮原文 text。本段已包含这些操作的完整规则。"
    "如果工具未在当前列表中显示，只按上述全名执行一次 ToolSearch，随后调用它。Skill 手册用于用户询问使用方法时查阅。"
    "网页或文件任务可在调用工具的同一轮先简短告知正在转交，随即调用并等待最终结果。"
    "/status 只能查询 Codex 桥接，避免使用 WorkBuddy 的 TaskList。"
    "工具返回 handled=true 时原样回复 reply；只有返回 handled=false 才按 WorkBuddy 的普通流程处理。"
    "超时和执行失败同样按 reply 回复并结束本轮。"
    "工具出错时告知连接问题。以工具实际结果确认对话状态。"
)


def json_file(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def safe_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".codex-connector-", delete=False) as file:
        staged = Path(file.name)
        file.write(data)
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def assistant_rule(existing):
    block = f"{START}\n{RULE}\n{END}"
    text = existing.decode("utf-8-sig")
    # Remove only the exact obsolete instruction shipped by the early local installation.
    text = "".join(line for line in text.splitlines(keepends=True) if line.rstrip("\r\n") != OLD_CLAW_PARAGRAPH)
    if START in text or END in text:
        if text.count(START) != 1 or text.count(END) != 1 or text.index(START) >= text.index(END):
            raise ValueError("助理规则中的连接器区块不完整，请核对 CODEBUDDY.md。")
        text = text[:text.index(START)] + block + text[text.index(END) + len(END):]
    else:
        text += ("\n\n" if text and not text.endswith("\n\n") else "") + block + "\n"
    prefix = b"\xef\xbb\xbf" if existing.startswith(b"\xef\xbb\xbf") else b""
    return prefix + text.encode("utf-8")


def verify_mcp(settings):
    def request(identifier, method, params):
        return json.dumps({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
    messages = "\n".join([
        request(1, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "connector-setup", "version": "1"}}),
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        request(2, "tools/list", {}),
    ]) + "\n"
    result = subprocess.run(
        [settings["command"], *settings["args"]], input=messages, capture_output=True,
        encoding="utf-8", timeout=20, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    responses = {row["id"]: row["result"] for row in map(json.loads, result.stdout.splitlines())}
    if "route_codex" not in {tool["name"] for tool in responses[2]["tools"]}:
        raise ValueError("安装检查未找到 route_codex 工具。")


def install(data, claw, codex, codex_home):
    workbuddy_config = data / "mcp.json"
    connector_config = json_file(workbuddy_config, {})
    servers = connector_config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("现有 WorkBuddy MCP 配置格式无法识别。")
    store = data / "codex-connector"
    bridge_root = store / "app"
    runtime = bridge_root / "runtime"
    install_marker = bridge_root / "connector-id"
    target_skill = data / "skills" / SKILL / "SKILL.md"
    skill = (PACKAGE / "skills" / SKILL / "SKILL.md").read_bytes()
    current = servers.get(ID)
    owned = isinstance(current, dict) and str(bridge_root / "bridge/bridge.py") in current.get("args", [])
    if current is not None and not owned:
        raise ValueError("本机已有同名的自定义 Codex 连接器。请保留或备份现有安装，再决定是否切换。")
    if target_skill.is_file() and target_skill.read_bytes() != skill and not owned:
        raise ValueError("本机已有不同版本的同名 Skill，请先在 WorkBuddy 中处理原有安装。")

    rule = claw / "CODEBUDDY.md"
    old_rule = rule.read_bytes() if rule.is_file() else b""
    new_rule = assistant_rule(old_rule)
    fallback = store / "workspace"
    fallback.mkdir(parents=True, exist_ok=True)
    if not bridge_root.is_dir():
        with TemporaryDirectory(prefix="setup-", dir=store) as temp:
            staged = Path(temp) / "app"
            for part in ("bridge", "runtime"):
                shutil.copytree(PACKAGE / part, staged / part)
            (staged / "connector-id").write_text(ID, encoding="ascii")
            os.replace(staged, bridge_root)
    elif owned or (install_marker.is_file() and install_marker.read_text(encoding="ascii") == ID):
        for part in ("bridge.py", "thread_router.py", "discovery.py"):
            safe_write(bridge_root / "bridge" / part, (PACKAGE / "bridge" / part).read_bytes())
    else:
        raise ValueError("已发现未登记的连接器安装目录，请核对该目录后继续。")

    settings = json_file(PACKAGE / "mcp.json")["mcpServers"][ID]
    settings["command"] = str(runtime / "python.exe")
    settings["args"] = [
        "-B", str(bridge_root / "bridge/bridge.py"), "--codex", str(codex),
        "--codex-home", str(codex_home), "--workspace", str(fallback),
        "--protect", str(data), "--protect", str(claw),
    ]
    verify_mcp(settings)
    servers[ID] = settings
    new_mcp = (json.dumps(connector_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    changes = ((target_skill, skill), (rule, new_rule), (workbuddy_config, new_mcp))
    originals = {path: path.read_bytes() if path.is_file() else None for path, _ in changes}
    if any(originals[path] not in (None, body) for path, body in changes):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        backup = store / "backups" / stamp
        for path, _ in changes:
            if originals[path] is not None:
                safe_write(backup / path.name, originals[path])
    completed = []
    try:
        for path, contents in changes:
            actual = path.read_bytes() if path.is_file() else None
            if actual != originals[path]:
                raise ValueError("WorkBuddy 配置正在变化。请退出 WorkBuddy 后再运行安装。")
            if actual != contents:
                safe_write(path, contents)
                completed.append((path, contents))
    except (OSError, ValueError):
        for path, contents in reversed(completed):
            if path.read_bytes() == contents:
                if originals[path] is None:
                    path.unlink()
                else:
                    safe_write(path, originals[path])
        raise
    return settings


def main():
    parser = argparse.ArgumentParser(description="安装 WorkBuddy + Codex 私人微信连接器")
    parser.add_argument("--workbuddy-home", type=Path, default=Path.home() / ".workbuddy")
    parser.add_argument("--claw-dir", type=Path)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--codex-home", type=Path)
    args = parser.parse_args()
    data = args.workbuddy_home.expanduser().resolve()
    if not data.is_dir():
        raise ValueError("找不到 WorkBuddy 数据目录。请先安装、打开并退出 WorkBuddy。")
    config = json_file(data / "app/app-config.json", {})
    workspace = Path(config.get("defaultWorkspacePath") or Path.home() / "WorkBuddy")
    if not workspace.is_absolute():
        raise ValueError("WorkBuddy 默认任务目录不是绝对路径，请通过 --claw-dir 指定助理目录。")
    claw = (args.claw_dir or workspace / "Claw").expanduser().resolve()
    codex = find_codex(args.codex)
    home = (args.codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")).expanduser().resolve()
    install(data, claw, codex, home)
    print("安装完成，已验证 MCP 工具可启动。")
    print(f"WorkBuddy 配置目录  {data}")
    print(f"微信助理工作目录  {claw}")
    print("打开 WorkBuddy 和 Codex，使用自己的账号登录并绑定微信。在微信里发送 /open。")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"安装未完成。{error}")
        sys.exit(1)
