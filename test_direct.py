import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from direct import prepare, skill_hash
from install import OLD_CLAW_PARAGRAPH, assistant_rule


class DirectConnectorTests(unittest.TestCase):
    def test_replaces_only_the_old_instruction_to_reload_the_skill(self):
        original = ("我的助理说明\n\n" + OLD_CLAW_PARAGRAPH + "\n\n自定义的 Skill 规则\n").encode()
        body = assistant_rule(original).decode()
        self.assertNotIn(OLD_CLAW_PARAGRAPH, body)
        self.assertIn("我的助理说明", body)
        self.assertIn("自定义的 Skill 规则", body)
        self.assertIn("第一个工具调用直接使用", body)
        self.assertEqual(assistant_rule(body.encode()).decode(), body)
    def test_first_start_prepares_claw_without_rewriting_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            data = path / "配置目录"
            claw = path / "任务目录" / "Claw"
            data.mkdir()
            claw.mkdir(parents=True)
            app = data / "app"
            app.mkdir()
            (app / "app-config.json").write_text(json.dumps({"defaultWorkspacePath": str(claw.parent)}), encoding="utf-8")
            config = data / "mcp.json"
            config.write_bytes(b'{"mcpServers":{"other":{"command":"example"}}}')
            rules = claw / "CODEBUDDY.md"
            rules.write_bytes(b"# Existing rules\r\n\r\nKeep this text.\r\n")
            result = prepare(data, None)
            self.assertEqual(result, (claw, data / "codex-connector-direct"))
            self.assertEqual(prepare(data, None), result)
            self.assertEqual(config.read_bytes(), b'{"mcpServers":{"other":{"command":"example"}}}')
            self.assertIn(b"Keep this text.", rules.read_bytes())
            self.assertEqual(rules.read_bytes().count(b"workbuddy-codex-connector:start"), 1)
            self.assertTrue((data / "skills/codex-thread-routing/SKILL.md").is_file())

    def test_keeps_existing_custom_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "profile"
            existing = data / "skills/codex-thread-routing/SKILL.md"
            existing.parent.mkdir(parents=True)
            existing.write_text("user skill", encoding="utf-8")
            prepare(data, Path(tmp) / "Claw")
            self.assertEqual(existing.read_text(encoding="utf-8"), "user skill")

    def test_refreshes_the_previous_bundled_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            skill = data / "skills/codex-thread-routing/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_bytes(b"previous bundled skill\r\n")
            with patch("direct.PREVIOUS_SKILL", skill_hash(b"previous bundled skill\n")):
                prepare(data, data / "Claw")
            self.assertIn("Codex 状态", skill.read_text(encoding="utf-8"))
