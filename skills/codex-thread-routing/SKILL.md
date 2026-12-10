---
name: codex-thread-routing
description: "在 WorkBuddy 微信助理中选择或续接本机 Codex 对话，在 Codex 已登记的本地项目目录内直接执行任务。"
---

# Codex 会话路由

- 收到每条微信消息时，先调用本机 MCP 工具 `mcp__workbuddy-codex__route_codex`，把用户本轮原文传入 `text`。包括普通文字、`/open`、`/status`、`Codex 状态`和「退出 Codex」。需要查找工具时，用上述完整名称搜索。每条消息只调用一次。
- 工具返回 `handled=true` 时，按原样回复 `reply` 并结束本轮。超时或执行失败也按这一流程处理，等待用户的下一条消息。
- 工具返回 `handled=false` 时才按 WorkBuddy 的普通流程处理。若工具无法启动或调用，直接报告工具错误。
- `/open` 列出 Codex 当前的项目目录，`/open 2` 选编号为 2 的目录，`/open T0` 在当前目录新建对话，`/open T0 标题` 可带标题，`/open T1` 续接选中目录的 T1 对话。`/status` 查看当前对话，「退出 Codex」解除选择。
- 新增的本地项目随 Codex 项目列表同步。选中可直接读写的项目对话后，发任务即可开始，无需逐对话授权或验证码。以桥接返回的目录和执行状态为准。
- 手机普通文字从已选对话续聊。浏览项目菜单时仍保留当前对话，选中另一条或发「退出 Codex」才解除原选择。T0 是已选中的待新建对话，第一条任务到来时创建。`/status` 和 `Codex 状态` 应查询桥接，WorkBuddy 自己的任务列表不能用来判断 Codex 状态。对话选择由桥接保存。
