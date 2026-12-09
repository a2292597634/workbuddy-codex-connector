# WorkBuddy Codex 连接器

这个 Windows 安装包一次安装 WorkBuddy Skill 和本机 MCP。微信消息经 WorkBuddy 转到本机 Codex，任务结果回到同一个微信聊天。

## 在另一台电脑上测试

从 [GitHub Releases](https://github.com/a2292597634/workbuddy-codex-connector/releases/latest) 下载 `WorkBuddy-Codex-Connector-Windows-x64-v1.0.0.zip`，解压后运行 `Install.cmd`。Release 安装包包含 Python 运行时。本仓库保存连接器源码，GitHub 的 Source code 压缩包适合查看源码。

## 项目结构

- `bridge/` 是本机 MCP 服务，通过 Codex App Server 查询项目、续接对话并执行任务。
- `skills/` 是 WorkBuddy 的消息路由说明。`install.py` 和 `Install.cmd` 将两者注册到本机 WorkBuddy。

## 安装

1. 安装并至少打开一次 WorkBuddy 和官方 Codex Windows 桌面应用。使用你自己的账号登录。此包包含 Python 运行时，适用于支持 Codex MXC 沙箱的 Windows 11（x64）。
2. 退出托盘里的 WorkBuddy，把整个 ZIP 解压到普通文件夹，双击 `Install.cmd`。安装器会检测本机路径、复制连接器和 Skill，并将 MCP 配置合并到现有配置中。安装时以当前 Windows 用户运行。
3. 重新打开 WorkBuddy，在「助理」设置里扫码绑定你自己的微信。已绑定的账号可以沿用。在微信助理里发送 `/open` 验收。

这是本机私有分发版，使用 `Install.cmd` 注册连接器。WorkBuddy 市场安装是另一条发布渠道，需要履行平台的审核流程。包内的 `mcp.json` 是安装器用的模板，安装时会写入实际路径。

## 在微信中使用

- `/open` 查看本机 Codex 的项目列表，`/open 2` 选择对应编号的项目。
- `/open T0 项目测试` 新建对话，`/open T1` 续接菜单里已有的对话。
- 选中后直接发任务。`/status` 查看当前选择，发送「退出 Codex」结束转发。
- 新建本机 Codex 项目后，再发 `/open` 刷新列表。可以直接在所选项目内写入，项目外写入由 Codex 沙箱拦截。权限由同一个本机 Windows 账号执行。微信身份由你绑定的 WorkBuddy 助理识别，请用于自己的私聊。

## 自定义路径

通常使用系统检测结果。如果应用装在自定义目录，打开命令提示符后，以自己的路径替换示例。

```bat
Install.cmd --workbuddy-home "D:\WorkBuddyData" --claw-dir "D:\WorkBuddyTasks\Claw"
Install.cmd --codex "D:\Tools\codex.exe" --codex-home "D:\MyCodexData"
```

WorkBuddy 数据目录默认是当前 Windows 用户的 `.workbuddy`。安装器在其下的 `codex-connector` 保存本机程序和配置备份。当已有不同的同名连接器时，安装器会提示冲突，原有安装仍可使用。

## 随包运行时

包含 [Python 3.13.17 Windows x64 嵌入式运行时](https://www.python.org/downloads/release/python-31317/)，许可见 `runtime/LICENSE.txt`。包内无需提供 API 密钥、账号文件或会话记录。
