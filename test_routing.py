from contextlib import nullcontext
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from direct import Options
from bridge import process_request, respond, route_message
from thread_router import AppServer, ReplyTimeout, RouteError, Router


class TestCodex:
    def __init__(self, root):
        self.threads = {"existing": {"id": "existing", "cwd": str(root), "name": "已保存对话"}}
        self.calls = []

    def list_threads(self, roots):
        return list(self.threads.values())

    def read_thread(self, identifier):
        return self.threads[identifier]

    def with_native_workspace(self, root):
        return nullcontext(self)

    def start_thread(self, root):
        self.threads["created"] = {"id": "created", "cwd": str(root), "name": "新对话"}
        return "created"

    def send(self, identifier, path, text, title=None, fresh=False):
        self.calls.append((identifier, text))
        return "Codex result"


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.one, self.two = self.root / "one", self.root / "two"
        self.one.mkdir()
        self.two.mkdir()
        self.database = self.root / "wechat-sessions.sqlite3"
        self.projects = {"one": (self.one, "项目一"), "two": (self.two, "项目二")}
        self.codex = TestCodex(self.one)

    def router(self, projects=None):
        entries = self.projects if projects is None else projects
        return Router(self.database, entries, self.codex, lambda: [])

    def select(self):
        self.router().handle("/open one")
        self.router().handle("/open T1")

    def test_browsing_a_different_project_keeps_active_thread(self):
        self.select()
        self.router().handle("/open two")
        self.assertIn("已保存对话", self.router().handle("/status")["reply"])
        self.router().handle("继续原来的任务")
        self.assertEqual(self.codex.calls, [("existing", "继续原来的任务")])
        self.assertIn("项目二", self.router().handle("/open T0")["reply"])

    def test_missing_project_does_not_erase_saved_thread(self):
        self.select()
        reply = self.router({"two": self.projects["two"]}).handle("项目清单正在刷新")
        self.assertTrue(reply["handled"])
        self.assertIn("不再可用", reply["reply"])
        self.router().handle("目录恢复后继续")
        self.assertEqual(self.codex.calls, [("existing", "目录恢复后继续")])

    def test_legacy_mcp_tool_resumes_the_existing_selection(self):
        self.select()
        options = Options("unused", self.root, self.one, state_directory=self.root)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "run_codex", "arguments": {"prompt": "继续原对话"}}}
        with patch("bridge.route_message", side_effect=lambda _, text: self.router().handle(text)), \
             patch("bridge.run_codex", side_effect=AssertionError("Standalone run lost the selected thread")):
            result = respond(request, options)["result"]
        self.assertEqual(self.codex.calls, [("existing", "继续原对话")])
        self.assertIn("Codex result", result["content"][0]["text"])

    def test_exit_clears_selection_even_after_browsing(self):
        self.select()
        self.router().handle("/open two")
        self.router().handle("退出 Codex")
        self.assertFalse(self.router().handle("普通 WorkBuddy 消息")["handled"])

    def test_legacy_mcp_tool_creates_the_selected_t0(self):
        self.router().handle("/open one")
        self.router().handle("/open T0 待创建")
        options = Options("unused", self.root, self.one, state_directory=self.root)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "run_codex", "arguments": {"prompt": "第一条任务"}}}
        with patch("bridge.route_message", side_effect=lambda _, text: self.router().handle(text)), \
             patch("bridge.run_codex", side_effect=AssertionError("Standalone run lost T0")):
            self.assertIn("Codex result", respond(request, options)["result"]["content"][0]["text"])
        self.router().handle("继续")
        self.assertEqual(self.codex.calls, [("created", "第一条任务"), ("created", "继续")])

    def test_turn_has_time_to_finish_after_the_old_cutoff(self):
        app = AppServer("unused", self.root, self.one, {}, file_root=self.one)
        app.events = []
        events = iter([
            {"method": "item/completed", "params": {"turnId": "turn", "item": {"type": "agentMessage", "text": "完成"}}},
            {"method": "turn/completed", "params": {"turn": {"id": "turn", "status": "completed"}}},
        ])

        def receive(deadline):
            self.assertGreater(deadline, 100 + 90)
            return next(events)

        with patch.object(app, "request", return_value={"turn": {"id": "turn"}}), \
             patch.object(app, "receive", side_effect=receive), patch("thread_router.time.monotonic", return_value=100):
            self.assertEqual(app.send("thread", self.one, "长任务", fresh=True), "完成")

    def test_timed_out_turn_gets_an_interrupt(self):
        app = AppServer("unused", self.root, self.one, {}, file_root=self.one)
        app.events = []
        with patch.object(app, "request", side_effect=[{"turn": {"id": "turn"}}, {}]) as rpc, \
             patch.object(app, "receive", side_effect=ReplyTimeout):
            with self.assertRaisesRegex(RouteError, "已请求停止"):
                app.send("thread", self.one, "任务", fresh=True)
            rpc.assert_called_with("turn/interrupt", {"threadId": "thread", "turnId": "turn"})

    def test_status_reads_a_saved_selection_without_launching_codex(self):
        self.select()
        options = Options("unused", self.root, self.one, state_directory=self.root)
        with patch("bridge.open_router", side_effect=AssertionError("unnecessary Codex startup")):
            result = route_message(options, "Codex 状态")
        self.assertIn("已保存对话", result["reply"])
        self.assertIn("T1", result["reply"])

    def test_busy_turn_keeps_state_readable_and_prevents_a_second_submission(self):
        router = self.router()
        router.handle("/open one")
        router.handle("/open T0 首轮")
        entered, finish = threading.Event(), threading.Event()
        def slow_send(*args, **kwargs):
            entered.set()
            if not finish.wait(10):
                raise AssertionError("control operation blocked")
            return "已完成"
        results = []
        with patch.object(self.codex, "send", side_effect=slow_send) as send:
            worker = threading.Thread(target=lambda: results.append(router.handle("开始执行")))
            worker.start()
            try:
                self.assertTrue(entered.wait(4))
                result = self.router().handle("/status")["reply"]
                self.assertIn("执行中", result)
                self.assertNotIn("编号：T0", result)
                self.assertIn("执行中", self.router().handle("第二条")["reply"])
                self.router().handle("/open two")
                self.router().handle("/open T0 新选择")
                self.assertIn("新选择", self.router().handle("/status")["reply"])
            finally:
                finish.set()
                worker.join(5)
            self.assertEqual(send.call_count, 1)
            self.assertIn("首轮", results[0]["reply"])
            self.assertIn("新选择", self.router().handle("/status")["reply"])

    def test_progress_is_opt_in_and_does_not_replace_the_final_reply(self):
        options = Options("unused", self.root, self.one, state_directory=self.root)
        def execute(opts, text):
            opts.progress("Codex 已接收任务")
            opts.progress("Codex 正在检索")
            opts.progress("Codex 正在检索")
            return Router.result("最终答复")

        for meta in ({}, {"progressToken": 0}):
            with self.subTest(meta=meta), patch("bridge.route_message", side_effect=execute):
                request = {"jsonrpc":"2.0", "id":3, "method":"tools/call",
                           "params":{"name":"route_codex", "arguments":{"text":"查资料"}, "_meta":meta}}
                output = []
                process_request(request, options, output.append)
                final = output.pop()
                self.assertEqual(final["id"], 3)
                self.assertEqual(final["result"]["structuredContent"]["reply"], "最终答复")
                self.assertEqual([item["params"]["progress"] for item in output], [1,2,3] if meta else [])
                for item in output:
                    self.assertEqual(item["method"], "notifications/progress")
                    self.assertEqual(item["params"]["progressToken"], 0)

    def test_interrupted_turn_reports_uncertain_result_without_replaying(self):
        self.select()
        with patch.object(self.codex, "send", side_effect=RouteError("连接中断")) as send:
            self.assertIn("连接中断", self.router().handle("开始")["reply"])
            options = Options("unused", self.root, self.one, state_directory=self.root)
            self.assertIn("结果待核对", route_message(options, "/status")["reply"])
            self.assertEqual(send.call_count, 1)
        self.assertIn("Codex result", self.router().handle("下一条任务")["reply"])
        self.assertNotIn("结果待核对", self.router().handle("/status")["reply"])
