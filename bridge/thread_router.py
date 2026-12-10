"""Select and continue local Codex conversations from the private WorkBuddy assistant."""
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import json
import os
import queue
import re
import socket
import sqlite3
import subprocess
import threading
import time
import tomllib


TURN_TIMEOUT_SECONDS = 300


class RouteError(RuntimeError):
    pass


class ReplyTimeout(RouteError):
    pass


class AppServer:
    def __init__(self, exe, home, workspace, env, file_root=None):
        self.exe, self.home, self.workspace, self.env = exe, home, workspace, env
        self.file_root = file_root
        self.process = None
        self.next_id = 0

    def with_native_workspace(self, path):
        root = path.resolve()
        return AppServer(self.exe, self.home, root, self.env, file_root=root)

    def __enter__(self):
        return self

    def connect(self):
        shell_flag = "true" if self.file_root is not None else "false"
        search_mode = "live" if self.file_root is not None else "disabled"
        command = [self.exe, "-c", f"features.shell_tool={shell_flag}", "-c", "features.apps=false",
                   "-c", "features.hooks=false", "-c", f'web_search="{search_mode}"']
        if self.file_root is not None:
            command += ["-c", 'windows.sandbox="mxc"', "-c", 'sandbox_mode="workspace-write"']
        config = self.home / "config.toml"
        servers = {}
        if config.is_file():
            with config.open("rb") as file:
                servers = tomllib.load(file).get("mcp_servers", {})
            for name in servers:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    raise RouteError("本机 MCP 配置名称需要先核对。")
                command += ["-c", f"mcp_servers.{name}.enabled=false"]
        command += ["app-server", "--stdio"]
        try:
            self.process = subprocess.Popen(
                command, cwd=self.workspace, env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            raise RouteError("无法启动本机 Codex，请检查电脑上的 Codex。") from error
        self.messages = queue.Queue()
        self.events = []
        threading.Thread(target=self.read_output, daemon=True).start()
        try:
            self.request("initialize", {
                "clientInfo": {"name": "workbuddy-codex", "version": "2.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.write({"method": "initialized", "params": {}})
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.process is None:
            return
        try:
            self.process.stdin.close()
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()

    def read_output(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.messages.put(message)
        finally:
            self.messages.put(None)

    def write(self, message):
        try:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except OSError as error:
            raise RouteError("Codex 连接已关闭，请从 /status 核对后再试。") from error

    def receive(self, deadline):
        while True:
            try:
                message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise ReplyTimeout("等待 Codex 接口响应超时。") from error
            if message is None:
                raise RouteError("Codex 已退出，请检查本机 Codex 登录或运行状态。")
            if "id" in message and "method" in message:
                self.write({"id": message["id"], "error": {"code": -32601, "message": "This bridge does not grant tool approvals"}})
                continue
            return message

    def request(self, method, params):
        if self.process is None:
            self.connect()
        self.next_id += 1
        identifier = self.next_id
        self.write({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + 12
        while True:
            message = self.receive(deadline)
            if message.get("id") == identifier:
                if "error" in message:
                    raise RouteError({
                        "thread/read": "这条 Codex 对话暂时不可读取，请重新用 /open 查看。",
                        "thread/resume": "这条 Codex 对话暂时无法续接，请在电脑上核对会话与模型。",
                    }.get(method, "Codex 没有接受这次操作，请检查本机 Codex。"))
                return message["result"]
            if "method" in message:
                self.events.append(message)

    def list_projects(self):
        params = {}
        rows = []
        seen = set()
        while True:
            page = self.request("project/list", params)
            rows.extend(page["data"])
            cursor = page.get("nextCursor")
            if not cursor:
                return rows
            if cursor in seen:
                raise RouteError("Codex 项目分页返回了重复游标，请稍后重试。")
            seen.add(cursor)
            params = {"cursor": cursor}

    def list_threads(self, projects):
        return self.request("thread/list", {
            "cwd": [str(path) for path in projects], "limit": 8,
            "sortKey": "updated_at", "sourceKinds": ["cli", "vscode", "exec", "appServer"],
        })["data"]

    def read_thread(self, thread_id):
        return self.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]

    @property
    def sandbox_mode(self):
        return "workspace-write" if self.file_root is not None else "read-only"

    def start_thread(self, path):
        return self.request("thread/start", {
            "cwd": str(path), "sandbox": self.sandbox_mode, "approvalPolicy": "never",
            "ephemeral": False,
        })["thread"]["id"]

    @staticmethod
    def final_message(events, turn_id):
        messages = []
        for event in events:
            method, params = event.get("method"), event.get("params", {})
            if method == "item/completed" and params.get("turnId") == turn_id:
                item = params.get("item", {})
                if item.get("type") == "agentMessage":
                    messages.append(item)
            if method == "turn/completed" and params.get("turn", {}).get("id") == turn_id:
                if params["turn"].get("status") != "completed":
                    raise RouteError("Codex 这轮未完成，请在同一对话里继续。")
                final = [item for item in messages if item.get("phase") in (None, "final_answer")]
                return "\n\n".join(item.get("text", "") for item in final).strip() or "Codex 已完成，未返回文字。"
        raise RouteError("没有收到 Codex 的完成事件。")

    def send(self, thread_id, path, message, title=None, fresh=False):
        if not fresh:
            self.request("thread/resume", {
                "threadId": thread_id, "excludeTurns": True, "cwd": str(path),
                "sandbox": self.sandbox_mode, "approvalPolicy": "never",
            })
        sandbox = {"type": "readOnly"}
        if self.file_root is not None:
            sandbox = {"type": "workspaceWrite", "writableRoots": [str(self.file_root)],
                       "networkAccess": False, "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
        self.events.clear()
        turn_id = self.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": message}],
            "cwd": str(path), "approvalPolicy": "never",
            "sandboxPolicy": sandbox,
        })["turn"]["id"]
        deadline = time.monotonic() + TURN_TIMEOUT_SECONDS

        def events():
            yield from self.events
            while True:
                yield self.receive(deadline)

        try:
            reply = self.final_message(events(), turn_id)
        except ReplyTimeout as error:
            try:
                self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
            except RouteError:
                raise RouteError("Codex 本轮超过 5 分钟，暂时无法确认是否已停止。原对话仍然保留。") from error
            raise RouteError("Codex 本轮超过 5 分钟，已请求停止。原对话仍然保留，请先核对结果再继续。") from error
        if title:
            try:
                self.request("thread/name/set", {"threadId": thread_id, "name": title})
            except RouteError:
                # A rename failure does not retry the completed user turn.
                pass
        return reply


def path_identity(path):
    value = os.path.normcase(str(Path(path).resolve()))
    if value.startswith("\\\\?\\unc\\"):
        return "\\\\" + value[8:]
    return value.removeprefix("\\\\?\\")


def project_catalog(codex_home, codex):
    state_file = Path(codex_home) / ".codex-global-state.json"
    state = json.loads(state_file.read_text(encoding="utf-8-sig")) if state_file.is_file() else {}
    desktop = state.get("local-projects", {})
    if not isinstance(desktop, dict):
        raise RouteError("暂时无法读取 Codex 桌面项目清单。")
    order = list(dict.fromkeys([*state.get("project-order", []), *desktop]))
    items = []
    desktop_roots = set()

    def make_entry(prefix, item_id, name, paths):
        roots = tuple(Path(path) for path in paths
                      if isinstance(path, str) and Path(path).is_absolute())
        if not item_id or not roots:
            return None
        clean_name = " ".join(name.split())[:100] if isinstance(name, str) else ""
        return prefix + item_id, clean_name or roots[0].name, roots

    for key in order:
        row = desktop.get(key)
        if not isinstance(row, dict):
            continue
        entry = make_entry("desktop:", key, row.get("name"), row.get("rootPaths", []))
        if entry:
            items.append(entry)
            desktop_roots.add(frozenset(map(path_identity, entry[2])))

    for row in codex.list_projects():
        roots = [item.get("path") if isinstance(item, dict) else item for item in row.get("roots", [])]
        entry = make_entry("server:", row.get("id"), row.get("name"), roots)
        if entry and frozenset(map(path_identity, entry[2])) not in desktop_roots:
            items.append(entry)
    return items


class Router:
    def __init__(self, database, projects, codex, catalog, native_workspaces=()):
        self.database = database
        self.projects = projects
        self.codex = codex
        self.catalog = catalog
        self.native_workspaces = frozenset(map(path_identity, native_workspaces))

    @staticmethod
    def result(reply="", handled=True):
        return {"handled": handled, "reply": reply}

    def project_for(self, path):
        if not path or not Path(path).is_absolute():
            return None
        normalized = path_identity(path)
        return next((key for key, (root, _) in self.projects.items()
                     if path_identity(root) == normalized), None)

    def uses_native_workspace(self, path):
        return path_identity(path) in self.native_workspaces

    @contextmanager
    def state_store(self):
        with closing(sqlite3.connect(self.database, timeout=1.5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS selected (singleton INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS aliases (number INTEGER PRIMARY KEY, thread_id TEXT UNIQUE NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS project_aliases (number INTEGER PRIMARY KEY, catalog_id TEXT UNIQUE NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT data FROM selected WHERE singleton=1").fetchone()
            state = json.loads(saved[0]) if saved else {}
            yield db, state
            db.execute("INSERT OR REPLACE INTO selected VALUES(1, ?)", (json.dumps(state, ensure_ascii=False),))

    def handle(self, text):
        text = text.strip()
        text = re.sub(r"^交给\s*Codex[\s，,。:：]*", "", text, count=1, flags=re.IGNORECASE)
        if re.fullmatch(r"(?:/codex\s+status|codex\s*状态)", text, flags=re.IGNORECASE):
            text = "/status"
        with self.state_store() as (db, state):
            return self.route(db, state, text)

    @staticmethod
    def alias(db, thread_id):
        db.execute("INSERT OR IGNORE INTO aliases(thread_id) VALUES(?)", (thread_id,))
        return db.execute("SELECT number FROM aliases WHERE thread_id=?", (thread_id,)).fetchone()[0]

    def route(self, db, state, text):
        cmd, _, tail = text.partition(" ")
        arg = tail.strip()
        if text.lower() in {"退出 codex", "退出codex", "/detach"}:
            state.clear()
            return self.result("已退出 Codex。接下来的普通消息由 WorkBuddy 处理。")
        if cmd in {"/grant", "/revoke", "/confirm"}:
            return self.result("当前按 Codex 项目目录直接执行。发 /open 选项目或发 /status 查看当前对话。")
        if cmd in {"/help", "/帮助"}:
            return self.result("/open 列项目，/open 2 选项目，/open T0 在当前项目新建，/open T1 续接。\n"
                               "选中可直接读写的项目对话后，发任务即可执行。/status 查看当前对话和权限。\n"
                               "退出 Codex 即可返回 WorkBuddy。")
        if cmd == "/status" and not arg:
            host = f"执行电脑：{socket.gethostname()}"
            if not state.get("project"):
                heading = f"正在查看：{state['browse_label']}\n" if state.get("browse_label") else ""
                return self.result(f"{heading}尚未选中 Codex 对话。发送 /open 选择项目。\n{host}")
            path = self.projects.get(state.get("project"), (None, None))[0]
            if path is None:
                return self.result(f"原项目目录不再可用，已保留对话选择。\n{host}")
            number = f"T{self.alias(db, state['id'])}" if state.get("id") else "T0"
            status = "已选中" if state.get("id") else "已选中新对话，第一条任务会创建并绑定"
            mode = "读写（目录内直接执行）" if self.uses_native_workspace(path) else "只读"
            browsing = f"\n正在查看：{state['browse_label']}" if state.get("browse_label") else ""
            return self.result(f"{self.tag(state)}\n编号：{number}\n权限：{mode}\n状态：{status}\n{host}{browsing}")
        if cmd == "/open":
            if not arg:
                return self.list_projects(db)
            create = re.fullmatch(r"[Tt]0(?:[ \t]+([^\r\n]*))?", arg)
            if create:
                key = state.get("browse_key") if "browse_label" in state else state.get("project")
                if not key and state.get("browse_label"):
                    return self.result("当前项目目录不再可用。请先选一个可用项目。")
                if key not in self.projects:
                    return self.result("请先用 /open 选择可用项目，再用 /open T0 新建。")
                return self.prepare_thread(state, key, create.group(1) or "")
            if re.fullmatch(r"[Tt][1-9][0-9]{0,8}", arg):
                return self.choose(db, state, arg[1:])
            return self.browse(db, state, arg)
        if cmd == "/new":
            key, _, title = arg.partition(" ")
            if not key and state.get("browse_label") and not state.get("browse_key"):
                return self.result("当前项目目录不再可用。请先选一个可用项目。")
            key = key or state.get("browse_key") or state.get("project") or next(iter(self.projects))
            key = next((p for p, (_, label) in self.projects.items() if key in (p, label)), key)
            if key not in self.projects:
                return self.result("项目未登记。可用项目：" + "、".join(self.projects))
            return self.prepare_thread(state, key, title)
        if text.startswith("/") or not state:
            return self.result(handled=False)
        if not state.get("project") and state.get("browse_label"):
            if state.get("browse_key"):
                return self.result("先选择对话。发送 /open T0 新建，或 /open 加已有对话编号续接。")
            return self.result(handled=False)
        if state.get("project") not in self.projects:
            return self.result("原项目目录不再可用，已保留对话选择。目录恢复后可继续，也可发 /open 切换项目。")
        return self.send_selected(db, state, text)

    def prepare_thread(self, state, key, title):
        state.clear()
        state.update(project=key, title=title.strip()[:80] or "微信新对话")
        return self.result(self.tag(state) + "\n已选中新对话，直接发第一条消息即可开始。")

    def tag(self, state):
        return f"〔{self.projects[state['project']][1]} · {state['title']}〕"

    def list_projects(self, db):
        catalog = self.catalog()
        lines = [f"Codex 项目（{len(catalog)} 个）"]
        listed = set()
        for catalog_id, label, roots in catalog:
            db.execute("INSERT OR IGNORE INTO project_aliases(catalog_id) VALUES(?)", (catalog_id,))
            number = db.execute("SELECT number FROM project_aliases WHERE catalog_id=?", (catalog_id,)).fetchone()[0]
            allowed = {self.project_for(str(path)) for path in roots} - {None}
            listed.update(allowed)
            lines.append(f"{number}. {label}" + ("" if allowed else " · 仅显示"))
        extra = [f"/open {key}" for key in self.projects if key not in listed]
        if extra:
            lines.append("其他可用入口：" + "、".join(extra))
        lines.append("发送 /open 加项目编号。")
        return self.result("\n".join(lines))

    def browse(self, db, state, arg):
        if arg in self.projects:
            key, label = arg, self.projects[arg][1]
        else:
            if not re.fullmatch(r"[Pp]?[1-9][0-9]{0,8}", arg):
                return self.result("请先发 /open 看项目，再发 /open 加项目编号。")
            number = int(arg.lstrip("Pp"))
            row = db.execute("SELECT catalog_id FROM project_aliases WHERE number=?", (number,)).fetchone()
            target = next((entry for entry in self.catalog() if row and entry[0] == row[0]), None)
            if not target:
                return self.result("项目编号已失效。请重新发 /open。")
            _, label, roots = target
            keys = {self.project_for(str(path)) for path in roots} - {None}
            key = next(iter(keys)) if len(keys) == 1 else None
        state.update(browse_label=label, browse_key=key)
        prior = "\n当前对话仍然保留。选择 T0 或已有 T 编号后才切换。" if state.get("project") else ""
        if not key:
            return self.result(f"项目：{label}\n目录不再可用或属于程序保护目录。{prior}")
        menu = self.list_topics(db, key, label)
        menu["reply"] += prior
        return menu

    def list_topics(self, db, key, label):
        rows = []
        path = self.projects[key][0]
        native = self.uses_native_workspace(path)
        for thread in self.codex.list_threads([path]):
            if self.project_for(thread.get("cwd")) != key or not thread.get("id"):
                continue
            number = self.alias(db, thread["id"])
            mode = " · 读写" if native else ""
            rows.append(f"T{number}. {thread.get('name') or '未命名对话'}{mode}")
        return self.result("\n".join([
            f"项目：{label} · 对话",
            *(["选中对话后可在此项目目录内直接读写。"] if native else []),
            "T0. 新建对话",
            *rows,
            "发送 /open T0 新建，或 /open 加已有对话编号续接。",
        ]))

    def choose(self, db, state, arg):
        expected = state.get("browse_key") if "browse_label" in state else state.get("project")
        if not expected:
            return self.result("请先用 /open 选择项目，再选该项目的 T 编号。")
        alias = db.execute("SELECT thread_id FROM aliases WHERE number=?", (int(arg),)).fetchone()
        if not alias:
            return self.result("找不到这个对话编号。请先用 /open 选择项目。")
        thread = self.codex.read_thread(alias[0])
        key = self.project_for(thread.get("cwd"))
        if not key or key != expected:
            return self.result("这条对话不在选中的项目目录中。")
        state.clear()
        state.update(project=key, id=thread["id"], title=thread.get("name") or "未命名对话")
        return self.result(self.tag(state) + "\n已选中，发文字即可续接。")

    def send_selected(self, db, state, text):
        path = self.projects[state["project"]][0]
        fresh = not state.get("id")
        if not fresh:
            thread = self.codex.read_thread(state["id"])
            if self.project_for(thread.get("cwd")) != state["project"]:
                return self.result("这条对话的工作目录与当前项目不一致。请用 /open 重新选择。")
            if (thread.get("status") or {}).get("type") == "active":
                return self.result("这条 Codex 对话正在执行，请等它完成。")
        context = self.codex.with_native_workspace(path) if self.uses_native_workspace(path) else nullcontext(self.codex)
        with context as runner:
            thread_id = runner.start_thread(path) if fresh else state["id"]
            state["id"] = thread_id
            state.pop("draft_id", None)
            try:
                result = runner.send(thread_id, path, text, state["title"] if fresh else None, fresh=fresh)
            except RouteError as error:
                result = str(error)
        return self.result(self.tag(state) + "\n" + result)
