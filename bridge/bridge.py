import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sqlite3
import threading
import time
from typing import Callable

from discovery import find_codex
from thread_router import (AppServer, ConnectionLost, ReplyTimeout, RouteError, Router, is_task_message,
                           normalized_text, path_identity, project_catalog, saved_status)


PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MAX_PROMPT = 12_000
MAX_REPLY = 3_500
CODEX_TIMEOUT = 90
CHILD_ENVIRONMENT = {
    "APPDATA", "LOCALAPPDATA", "OS", "COMSPEC", "PATH", "PATHEXT",
    "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "USERDOMAIN",
    "USERNAME", "USERPROFILE", "WINDIR", "HTTP_PROXY", "HTTPS_PROXY",
    "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
}
TOOL = {
    "name": "run_codex",
    "description": (
        "旧版 Codex 入口。微信任务与状态查询请优先调用 route_codex。"
        "当本机已有选中的 Codex 对话时，此入口也会续接该对话。"
        "没有选中对话时，可以使用它进行独立的只读分析。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"prompt": {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT}},
        "required": ["prompt"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False},
}


@dataclass(frozen=True)
class Options:
    codex: str
    codex_home: Path
    workspace: Path
    protected_paths: tuple[Path, ...] = ()
    state_directory: Path | None = None
    catalog_server: AppServer | None = None
    progress: Callable[[str], None] | None = None
    workspace_runner: Callable | None = None


class CodexRunError(RuntimeError):
    def __init__(self, message, event):
        super().__init__(message)
        self.event = event


def run_codex(options, prompt):
    environment = {key: value for key, value in os.environ.items() if key.upper() in CHILD_ENVIRONMENT}
    environment["CODEX_HOME"] = str(options.codex_home)
    command = [
        options.codex, "--ask-for-approval", "never", "exec",
        "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
        "--sandbox", "read-only", "--cd", str(options.workspace),
        "--color", "never",
        "-c", "features.shell_tool=false",
        "-c", "features.apps=false",
        "-c", "features.hooks=false",
        "-c", 'web_search="disabled"',
        "-",
    ]
    try:
        completed = subprocess.run(
            command, input=prompt, cwd=options.workspace, env=environment,
            capture_output=True, encoding="utf-8", errors="replace", timeout=CODEX_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        raise CodexRunError("Codex 超时，请用较短的任务重试。", "timeout") from error
    except OSError as error:
        raise CodexRunError("本机无法启动 Codex，请检查电脑上的 Codex 安装。", "launch-error") from error

    if completed.returncode != 0:
        error_summary = completed.stderr.lower()
        if any(term in error_summary for term in ("not logged in", "refresh token", "unauthorized", "401 unauthorized")):
            raise CodexRunError("本机 Codex 登录状态需要检查，请在电脑上重新登录后试一次。", "auth-error")
        raise CodexRunError("本机 Codex 执行失败，请在电脑上检查 Codex 是否可用。", f"exit-{completed.returncode}")
    reply = completed.stdout.strip()
    if not reply:
        raise CodexRunError("Codex 没有返回结果，请重试。", "empty-reply")
    if len(reply) > MAX_REPLY:
        return reply[:MAX_REPLY] + "\n\n（结果过长，请让 Codex 分段回答。）"
    return reply


def record_event(options, event):
    # Keep status only. Do not record prompts, results, or credentials.
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        folder = options.state_directory or Path(__file__).resolve().parent
        with (folder / "bridge-status.log").open("a", encoding="utf-8") as log:
            log.write(f"{timestamp} {event}\n")
    except OSError:
        pass


def text_result(value, is_error=False):
    return {"content": [{"type": "text", "text": value}], "isError": is_error}


ROUTE_TOOL = {
    "name": "route_codex",
    "description": (
        "WorkBuddy 私人微信助理每轮消息的首选入口。收到 /open、/new、/status、Codex 状态、"
        "退出 Codex 或助理的普通文字时，把用户原文交给本工具且只调用一次。"
        "项目跟随本机 Codex 项目清单，选中可用项目的对话后可在项目目录内直接执行。"
        "handled=true 时把 reply 原样回给用户；handled=false 时继续 WorkBuddy 自己的处理。"
        "超时仍是 handled=true，应结束本轮并等待用户下一条消息。"
        "用户明确说交给 Codex 且没有已选对话时，仍可使用原有 run_codex。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT}},
        "required": ["text"],
        "additionalProperties": False,
    },
}


def metadata_server(options):
    env = {key: value for key, value in os.environ.items() if key.upper() in CHILD_ENVIRONMENT}
    env["CODEX_HOME"] = str(options.codex_home)
    return AppServer(options.codex, options.codex_home, options.workspace, env)


def config_stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


@contextmanager
def connected_options(options):
    with metadata_server(options) as catalog, ExitStack() as scoped:
        native = None
        last_key = None

        def workspace_runner(path):
            nonlocal native, last_key
            key = (path_identity(path), config_stamp(options.codex_home / "auth.json"), config_stamp(options.codex_home / "config.toml"),
                   config_stamp(path / ".codex" / "config.toml"))
            if key != last_key or native is None or native.process is None or native.process.poll() is not None:
                scoped.close()
                native = scoped.enter_context(catalog.with_native_workspace(path))
                last_key = key
            return nullcontext(native)

        yield replace(options, catalog_server=catalog, workspace_runner=workspace_runner)


@contextmanager
def open_router(options, base=None):
    base = base if base is not None else options.state_directory or Path(__file__).resolve().parent
    config = base / "wechat-projects.json"
    known = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
    shared = options.catalog_server
    with (nullcontext(shared) if shared else metadata_server(options)) as codex:
        if shared is not None:
            stamp = (config_stamp(options.codex_home / "config.toml"), config_stamp(options.codex_home / "auth.json"))
            if getattr(shared, "settings_stamp", stamp) != stamp:
                shared.__exit__(None, None, None)
            shared.settings_stamp = stamp
        warm = shared is not None and shared.process is not None
        if warm:
            codex.events.clear()
        try:
            entries = project_catalog(options.codex_home, codex)
        except (ConnectionLost, ReplyTimeout):
            if not warm:
                raise
            # Only retry the read-only lookup after a dropped idle connection.
            codex.__exit__(None, None, None)
            entries = project_catalog(options.codex_home, codex)
        projects, catalog, writable = catalog_workspaces(options, known, entries)
        yield Router(base / "wechat-sessions.sqlite3", projects, codex,
                     lambda: catalog, native_workspaces=writable, progress=options.progress,
                     workspace_runner=options.workspace_runner)


def catalog_workspaces(options, known, entries):
    # Preserve aliases stored in existing selections. The live catalog controls access.
    aliases = {path_identity(entry["path"]): key for key, entry in known.items() if key != "lab"}
    projects = {"lab": (options.workspace, "Codex联调")}
    catalog, writable = [], set()
    bridge = Path(__file__).resolve().parent
    protected = (options.codex_home.resolve(), bridge, (bridge.parent / "Data").resolve(),
                 *(path.resolve() for path in options.protected_paths))
    for catalog_id, label, paths in entries:
        roots = tuple(dict.fromkeys(path.resolve() for path in paths))
        for root in roots:
            identity = path_identity(root)
            suffix = hashlib.sha256(identity.encode()).hexdigest()[:12]
            directory_id = f"{catalog_id}:root:{suffix}" if len(roots) > 1 else catalog_id
            directory_label = f"{label} · {root.name}" if len(roots) > 1 else label
            catalog.append((directory_id, directory_label, (root,)))
            if root == Path(root.anchor) or root == options.workspace.resolve() or not root.is_dir():
                continue
            if any(root.is_relative_to(item) or item.is_relative_to(root) for item in protected):
                continue
            projects.setdefault(aliases.get(identity, f"project-{suffix}"), (root, directory_label))
            writable.add(root)
    return projects, catalog, writable


def route_message(options, text):
    if normalized_text(text) == "/status":
        folder = options.state_directory or Path(__file__).resolve().parent
        answer = saved_status(folder / "wechat-sessions.sqlite3")
        if answer is not None:
            return Router.result(answer)
    with open_router(options) as router:
        return router.handle(text)


def has_saved_route(options):
    folder = options.state_directory or Path(__file__).resolve().parent
    database = folder / "wechat-sessions.sqlite3"
    if not database.is_file():
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
        row = db.execute("SELECT data FROM selected WHERE singleton=1").fetchone()
        return bool(row and json.loads(row[0]).get("project"))


def dispatch_route(envelope, arguments, options):
    if not isinstance(arguments, dict) or set(arguments) != {"text"}:
        return {**envelope, "result": text_result("请求只支持一个 text 参数。", True)}
    content = arguments["text"]
    if not isinstance(content, str) or not content.strip() or len(content) > MAX_PROMPT:
        return {**envelope, "result": text_result("请求文本为空或超出长度限制。", True)}
    start = time.monotonic()
    try:
        routed = route_message(options, content)
    except sqlite3.Error as error:
        message = "Codex 路由正在处理上一条消息，请稍后再试。" if "locked" in str(error).lower() else "无法读取本地会话选择，请检查桥接目录。"
        routed = Router.result(message)
    except RouteError as error:
        routed = Router.result(str(error))
    except (OSError, ValueError, KeyError, TypeError):
        routed = Router.result("本机路由配置或 Codex 返回数据异常，请在电脑上核对。")
    if len(routed["reply"]) > MAX_REPLY:
        routed["reply"] = routed["reply"][:MAX_REPLY] + "\n\n（结果过长，请分段追问。）"
    log_route = routed["handled"] and bool(routed["reply"])
    if log_route:
        record_event(options, f"route-handled elapsed_ms={round((time.monotonic() - start) * 1000)}")
    result = text_result(json.dumps(routed, ensure_ascii=False))
    result["structuredContent"] = routed
    return {**envelope, "result": result}


def respond(request, options):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in request:
        return None

    envelope = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return {**envelope, "error": {"code": -32602, "message": "Invalid params"}}

    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "workbuddy-codex", "version": "2.0.0"},
            "instructions": (
                "在 WorkBuddy 私人微信助理中，每条消息首先调用 route_codex 并传用户原文。"
                "/status 和 Codex 状态必须经此工具查询。handled=true 时原样回复 reply。"
            ),
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL, ROUTE_TOOL]}
    elif method == "tools/call":
        arguments = params.get("arguments")
        if params.get("name") == ROUTE_TOOL["name"]:
            return dispatch_route(envelope, arguments, options)
        prompt = arguments.get("prompt") if isinstance(arguments, dict) else None
        if params.get("name") != TOOL["name"] or not isinstance(arguments, dict) or set(arguments) != {"prompt"}:
            return {**envelope, "result": text_result("请求只支持一个 prompt 文本参数。", True)}
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT:
            return {**envelope, "result": text_result("请求文本为空或超出 12000 字符。", True)}
        if re.fullmatch(r"(?:/status|/codex\s+status|codex\s*状态)", prompt.strip(), flags=re.IGNORECASE):
            return dispatch_route(envelope, {"text": prompt}, options)
        try:
            if has_saved_route(options):
                return dispatch_route(envelope, {"text": prompt}, options)
        except (OSError, ValueError, sqlite3.Error):
            return {**envelope, "result": text_result("当前无法读取 Codex 对话选择，请稍后查询 Codex 状态。", True)}
        record_event(options, "started")
        if options.progress:
            options.progress("正在提交单次 Codex 任务")
        try:
            result = text_result(run_codex(options, prompt))
            record_event(options, "success")
        except CodexRunError as error:
            result = text_result(str(error), True)
            record_event(options, error.event)
    else:
        return {**envelope, "error": {"code": -32601, "message": "Method not found"}}
    return {**envelope, "result": result}


def requested_text(request):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return None
    if request.get("method") != "tools/call" or "id" not in request:
        return None
    params = request.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    if not isinstance(name, str):
        return None
    key = {"route_codex": "text", "run_codex": "prompt"}.get(name)
    args = params.get("arguments")
    if key and isinstance(args, dict) and set(args) == {key} and isinstance(args[key], str):
        text = args[key]
        if text.strip() and len(text) <= MAX_PROMPT:
            return normalized_text(text)
    return None


def process_request(request, options, emit, ready=None, executing=None):
    text = requested_text(request)
    meta = request["params"].get("_meta") if text is not None else None
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    subscribed = type(token) in (str, int, float)
    stages = set()

    def notify(message):
        if subscribed and message not in stages:
            stages.add(message)
            emit({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                "progressToken": token, "progress": len(stages), "message": message}})

    def progress(message):
        if executing is not None:
            executing.set()
        if ready is not None:
            ready.set()
        notify(message)

    try:
        if text and is_task_message(text):
            notify("桥接已收到消息")
        response = respond(request, replace(options, progress=progress))
        if executing is not None:
            executing.clear()
        if response is not None:
            emit(response)
    finally:
        if executing is not None:
            executing.clear()
        if ready is not None:
            ready.set()


def serve(options):
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    write_lock = threading.Lock()

    def emit(message):
        with write_lock:
            print(json.dumps(message, ensure_ascii=False), flush=True)

    # A task keeps its original RPC open for the final reply. The reader can still service
    # other requests once the selected thread has been saved.
    with connected_options(options) as shared, ThreadPoolExecutor(max_workers=1) as worker:
        task = None
        ready = threading.Event()
        executing = threading.Event()
        for line in sys.stdin:
            try:
                request = json.loads(line)
            except ValueError:
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            text = requested_text(request)
            ordinary = text is not None and is_task_message(text)
            if task is not None:
                ready.wait()
                if task.done() or not executing.is_set():
                    task.result()
                    task = None
            if task is not None and ordinary:
                message = Router.result("本机正在处理上一条任务，本条尚未提交。请等结果后继续。")
                result = text_result(json.dumps(message, ensure_ascii=False))
                result["structuredContent"] = message
                emit({"jsonrpc": "2.0", "id": request["id"], "result": result})
            elif ordinary:
                ready = threading.Event()
                task = worker.submit(process_request, request, shared, emit, ready, executing)
            else:
                process_request(request, options if task is not None else shared, emit)
        if task is not None:
            task.result()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--codex", required=True)
    parser.add_argument("--codex-home", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--protect", action="append", default=[], type=Path)
    arguments = parser.parse_args()
    launcher = Path(arguments.codex)
    if not launcher.is_file():
        try:
            launcher = find_codex()
        except (OSError, ValueError, subprocess.SubprocessError):
            # Keep the connector available so the normal tool can report a launch failure.
            launcher = Path(arguments.codex)
    serve(Options(str(launcher), arguments.codex_home, arguments.workspace, tuple(arguments.protect)))


if __name__ == "__main__":
    main()
