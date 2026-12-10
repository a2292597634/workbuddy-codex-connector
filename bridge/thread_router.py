"""Select and continue local Codex conversations from the private WorkBuddy assistant."""
from contextlib import closing, contextmanager, ExitStack, suppress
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


class ConnectionLost(RouteError):
    pass


def normalized_text(text):
    text = re.sub(r"^交给\s*Codex[\s，,。:：]*", "", text.strip(), count=1, flags=re.IGNORECASE)
    if re.fullmatch(r"(?:/codex\s+status|codex\s*状态)", text, flags=re.IGNORECASE):
        return "/status"
    return text


def is_task_message(text):
    return bool(text) and not text.startswith("/") and text.lower() not in {"退出 codex", "退出codex"}


def turn_lock_path(database):
    return database.with_suffix(".turn-lock.sqlite3")


def try_turn_lock(connection):
    try:
        connection.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return False
        raise


def status_reply(database, db, state, *, saved=False):
    host = f"执行电脑：{socket.gethostname()}"
    if not state.get("project"):
        heading = f"正在查看：{state['browse_label']}\n" if state.get("browse_label") else ""
        return f"{heading}尚未选中 Codex 对话。发送 /open 选择项目。\n{host}"
    info = state.get("project_info")
    if not info or not Path(info["root"]).is_dir():
        return f"原项目目录不再可用，已保留对话选择。\n{host}"
    number, status = "T0", "已选中新对话，第一条任务会创建并绑定"
    if state.get("id"):
        row = db.execute("SELECT number FROM aliases WHERE thread_id=?", (state["id"],)).fetchone()
        if not row:
            return None
        number, status = f"T{row[0]}", "已选中"
        active = db.execute("SELECT 1 FROM active_turn WHERE singleton=1 AND thread_id=?", (state["id"],)).fetchone()
        lock = turn_lock_path(database)
        if active:
            status = "上轮连接已结束，执行结果待核对"
            if lock.exists():
                with closing(sqlite3.connect(lock, timeout=0)) as test:
                    if not try_turn_lock(test):
                        status = "执行中，完成后返回结果"
    mode = "读写（目录内直接执行）" if info["writable"] else "只读"
    browsing = f"\n正在查看：{state['browse_label']}" if state.get("browse_label") else ""
    source = "（执行前复核）" if saved else ""
    return f"〔{info['label']} · {state['title']}〕\n编号：{number}\n权限：{mode}{source}\n状态：{status}\n{host}{browsing}"


def saved_status(database):
    if not database.is_file():
        return status_reply(database, None, {})
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='selected'").fetchone():
            return None
        row = db.execute("SELECT data FROM selected WHERE singleton=1").fetchone()
        state = json.loads(row[0]) if row else {}
        # Older databases acquire their display metadata through one live lookup.
        if state.get("project") and not state.get("project_info"):
            return None
        return status_reply(database, db, state, saved=True)


class AppServer:
    def __init__(self, exe, home, workspace, env, file_root=None):
        self.exe, self.home, self.workspace, self.env = exe, home, workspace, env
        self.file_root = file_root
        self.process = None
        self.next_id = 0
        self.progress = None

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
        threading.Thread(target=self.read_output, args=(self.process.stdout, self.messages), daemon=True).start()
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
        process, self.process = self.process, None
        try:
            try:
                process.stdin.close()
            except OSError:
                pass
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        finally:
            process.stdout.close()

    @staticmethod
    def read_output(stream, messages):
        try:
            for line in stream:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    messages.put(message)
        finally:
            messages.put(None)

    def write(self, message):
        try:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except OSError as error:
            raise ConnectionLost("Codex 连接已关闭，请从 /status 核对后再试。") from error

    def receive(self, deadline):
        while True:
            try:
                message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise ReplyTimeout("等待 Codex 接口响应超时。") from error
            if message is None:
                raise ConnectionLost("Codex 已退出，请检查本机 Codex 登录或运行状态。")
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
    def final_message(events, turn_id, progress=None):
        messages = []
        stages = {"webSearch": "Codex 正在查询公开网页", "commandExecution": "Codex 正在执行项目命令",
                  "fileChange": "Codex 正在处理项目文件"}
        for event in events:
            method, params = event.get("method"), event.get("params", {})
            if progress and method == "item/started" and params.get("turnId") == turn_id:
                stage = stages.get(params.get("item", {}).get("type"))
                if stage:
                    progress(stage)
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
        inputs = [{"type": "text", "text": message}]
        if self.file_root is not None and re.search(r"https?://", message, flags=re.IGNORECASE):
            inputs.append({"type": "text", "text": (
                "【WorkBuddy 本轮环境说明】任务需要公开网页资料时，可直接使用托管网页搜索。"
                "命令沙箱关闭了外网。对已经明确拒绝访问的同一地址，避免反复尝试代理或终端网络命令。"
                "仅将公开资料用于网页检索。若指定来源不可用，请说明实际读到的内容。"
            )})
        turn_id = self.request("turn/start", {
            "threadId": thread_id, "input": inputs,
            "cwd": str(path), "approvalPolicy": "never",
            "sandboxPolicy": sandbox,
        })["turn"]["id"]
        if self.progress:
            self.progress("Codex 已接收任务，正在执行")
        deadline = time.monotonic() + TURN_TIMEOUT_SECONDS

        def events():
            yield from self.events
            while True:
                yield self.receive(deadline)

        try:
            reply = self.final_message(events(), turn_id, self.progress)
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
    def __init__(self, database, projects, codex, catalog, native_workspaces=(), progress=None, workspace_runner=None):
        self.database = database
        self.projects = projects
        self.codex = codex
        self.catalog = catalog
        self.native_workspaces = frozenset(map(path_identity, native_workspaces))
        self.progress = progress
        self.workspace_runner = workspace_runner
        self.keys_by_root = {}
        for key, (path, _) in projects.items():
            self.keys_by_root.setdefault(path_identity(path), key)

    @staticmethod
    def result(reply="", handled=True):
        return {"handled": handled, "reply": reply}

    def project_for(self, path):
        if not path or not Path(path).is_absolute():
            return None
        return self.keys_by_root.get(path_identity(path))

    def uses_native_workspace(self, path):
        return path_identity(path) in self.native_workspaces

    def remember_project(self, state):
        if not state.get("project"):
            return
        entry = self.projects.get(state["project"])
        if entry is None:
            state["project_info"] = None
            return
        root, label = entry
        state["project_info"] = {"root": str(root), "label": label, "writable": self.uses_native_workspace(root)}

    @contextmanager
    def state_store(self):
        with closing(sqlite3.connect(self.database, timeout=1.5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS selected (singleton INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS aliases (number INTEGER PRIMARY KEY, thread_id TEXT UNIQUE NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS project_aliases (number INTEGER PRIMARY KEY, catalog_id TEXT UNIQUE NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS active_turn (singleton INTEGER PRIMARY KEY, thread_id TEXT NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT data FROM selected WHERE singleton=1").fetchone()
            state = json.loads(saved[0]) if saved else {}
            yield db, state
            self.remember_project(state)
            encoded = json.dumps(state, ensure_ascii=False)
            if not saved or saved[0] != encoded:
                db.execute("INSERT OR REPLACE INTO selected VALUES(1, ?)", (encoded,))

    def handle(self, text):
        text = normalized_text(text)
        if is_task_message(text):
            return self.send_selected(text)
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
            self.remember_project(state)
            if state.get("id"):
                self.alias(db, state["id"])
            return self.result(status_reply(self.database, db, state))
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
        return self.result(handled=False)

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

    def send_selected(self, text):
        with ExitStack() as turn:
            with self.state_store() as (db, state):
                key = state.get("project")
                if not key:
                    if state.get("browse_key"):
                        return self.result("先选择对话。发送 /open T0 新建，或 /open 加已有对话编号续接。")
                    return self.result(handled=False)
                if key not in self.projects:
                    return self.result("原项目目录不再可用，已保留对话选择。目录恢复后可继续，也可发 /open 切换项目。")
                lease = turn.enter_context(closing(sqlite3.connect(turn_lock_path(self.database), timeout=0)))
                if not try_turn_lock(lease):
                    return self.result("本机已有 Codex 任务执行中。请等结果后继续，本条任务尚未提交。")
                path = self.projects[key][0]
                fresh = not state.get("id")
                if not fresh:
                    thread = self.codex.read_thread(state["id"])
                    if self.project_for(thread.get("cwd")) != key:
                        return self.result("这条对话的工作目录与当前项目不一致。请用 /open 重新选择。")
                    if (thread.get("status") or {}).get("type") == "active":
                        return self.result("这条 Codex 对话正在执行，请等它完成。")
                runner = self.codex
                if self.uses_native_workspace(path):
                    acquire = self.workspace_runner or self.codex.with_native_workspace
                    runner = turn.enter_context(acquire(path))
                thread_id = runner.start_thread(path) if fresh else state["id"]
                state["id"] = thread_id
                state.pop("draft_id", None)
                self.alias(db, thread_id)
                db.execute("INSERT OR REPLACE INTO active_turn VALUES(1, ?)", (thread_id,))
                tag = self.tag(state)
                title = state["title"] if fresh else None
            # The binding is durable before starting model work. Menus can now use the state DB.
            if self.progress:
                self.progress("正在向选中的 Codex 对话提交任务")
            runner.progress = self.progress
            try:
                result = runner.send(thread_id, path, text, title, fresh=fresh)
            except RouteError as error:
                if self.workspace_runner and isinstance(runner, AppServer):
                    runner.__exit__(None, None, None)
                result = str(error)
            else:
                # A lost connection leaves a marker, never an instruction to replay the turn.
                with suppress(sqlite3.OperationalError), closing(sqlite3.connect(self.database, timeout=0)) as db, db:
                    db.execute("DELETE FROM active_turn WHERE singleton=1 AND thread_id=?", (thread_id,))
        return self.result(tag + "\n" + result)
