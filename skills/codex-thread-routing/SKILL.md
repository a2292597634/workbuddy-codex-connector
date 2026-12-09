---
name: codex-thread-routing
description: "在 WorkBuddy 微信助理中选择或续接本机 Codex 对话，在 Codex 已登记的本地项目目录内直接执行任务。"
---

# Codex 会话路由

- 保留用户当前消息原文，调用本机 MCP 工具 `route_codex`，传入 `text`。每条消息只调用一次。
- 工具返回 `handled=true` 时，按原样回复 `reply`。包含项目和对话标题时保留该行。
- 工具返回 `handled=false` 时，按平常的 WorkBuddy 流程处理；用户明确说「交给 Codex」且未选中对话时，可以继续调用原有 `run_codex`。
- `/open` 列出 Codex 当前的项目目录，`/open 2` 选编号为 2 的目录，`/open T0` 在当前目录新建对话，`/open T0 标题` 可带标题，`/open T1` 续接选中目录的 T1 对话。`/status` 查看当前对话，「退出 Codex」解除选择。
- 新增的本地项目随 Codex 项目列表同步。选中可直接读写的项目对话后，发任务即可开始，无需逐对话授权或验证码。以桥接返回的目录和执行状态为准。
- 手机普通文字从已选对话续聊。使用工具提供的当前状态，勿用旧聊天内容猜测绑定。发生错误时直接告知用户。
