# WorkBuddy Codex 连接器

这个 Windows 安装包一次安装 WorkBuddy Skill 和本机 MCP。微信消息经 WorkBuddy 转到本机 Codex，任务结果回到同一个微信聊天。

## 在 WorkBuddy 中直接添加 MCP

适用环境为 Windows 11（x64，支持 Codex MXC 沙箱）、WorkBuddy 5.0 或更新版本，以及已经安装的官方 Codex Windows 桌面应用。打开 Codex，用自己的账号登录，并至少添加一个本地项目。

1. 在 WorkBuddy 打开「专家·技能·连接器 → 连接器 → 自定义连接器」，添加 MCP。复制 [workbuddy-mcp.json](workbuddy-mcp.json) 的完整内容，粘贴到配置框并启用 `workbuddy-codex`。已有同名旧条目时，编辑原条目即可。
2. WorkBuddy 首次启动连接器时会下载 GitHub Release 里固定版本的包。包内含 Python，启动时会在本机补齐缺少的 Skill，并向助理的 `CODEBUDDY.md` 写入或更新自己标记的路由说明。现有同名 Skill、其他规则和 MCP 条目均保留。
3. 在 WorkBuddy 的「助理」设置中绑定自己的微信，发送 `/open` 开始。如果首次添加时助理会话已经打开，重新打开助理或重启 WorkBuddy 以载入新规则。首次下载需要这台电脑能访问 GitHub。

自定义 WorkBuddy 数据目录、助理工作目录或 Codex 路径时，可在 `args` 数组末尾追加 `--workbuddy-home`、`--claw-dir`、`--codex` 或 `--codex-home`，并紧跟对应的绝对路径。

## 项目结构

- `bridge/` 是本机 MCP 服务，通过 Codex App Server 查询项目、续接对话并执行任务。
- `skills/` 是 WorkBuddy 的消息路由说明。`install.py` 和 `Install.cmd` 将两者注册到本机 WorkBuddy。

## ZIP 安装包

Windows 批处理安装方式仍可从 [v1.0.0 发布页](https://github.com/a2292597634/workbuddy-codex-connector/releases/tag/v1.0.0) 下载 `WorkBuddy-Codex-Connector-Windows-x64-v1.0.0.zip`。此方式适用于希望预先下载本地安装包的用户。

1. 安装并至少打开一次 WorkBuddy 和官方 Codex Windows 桌面应用。使用你自己的账号登录。此包包含 Python 运行时，适用于支持 Codex MXC 沙箱的 Windows 11（x64）。
2. 退出托盘里的 WorkBuddy，把整个 ZIP 解压到普通文件夹，双击 `Install.cmd`。安装器会检测本机路径、复制连接器和 Skill，并将 MCP 配置合并到现有配置中。安装时以当前 Windows 用户运行。
3. 重新打开 WorkBuddy，在「助理」设置里扫码绑定你自己的微信。已绑定的账号可以沿用。在微信助理里发送 `/open` 验收。

这是本机私有分发版，使用 `Install.cmd` 注册连接器。WorkBuddy 市场安装是另一条发布渠道，需要履行平台的审核流程。包内的 `mcp.json` 是安装器用的模板，安装时会写入实际路径。

## 在微信中使用

- `/open` 查看本机 Codex 的项目列表，`/open 2` 选择对应编号的项目。
- `/open T0 项目测试` 新建对话，`/open T1` 续接菜单里已有的对话。
- 选中后直接发任务。`/status` 或「Codex 状态」查看当前选择和执行电脑，发送「退出 Codex」结束转发。查看别的项目菜单时，原对话会继续保留，选择 T0 或已有 T 编号后才切换。
- 新建本机 Codex 项目后，再发 `/open` 刷新列表。可以直接在所选项目内写入，项目外写入由 Codex 沙箱拦截。权限由同一个本机 Windows 账号执行。微信身份由你绑定的 WorkBuddy 助理识别，请用于自己的私聊。
- Codex 在已选本机项目中可以使用托管网页搜索读取公开资料。每轮最多等待 5 分钟，超时后可从同一对话核对结果再继续。
- `Codex 状态` 读取本机保存的选择，在长任务期间也能查到执行状态。项目列表与实际派工均核对当前的 Codex 项目。启用 MCP 进度通知的客户端可在最终答复前收到接收、启动、检索等阶段通知。

## 自定义路径

通常使用系统检测结果。如果应用装在自定义目录，打开命令提示符后，以自己的路径替换示例。

```bat
Install.cmd --workbuddy-home "D:\WorkBuddyData" --claw-dir "D:\WorkBuddyTasks\Claw"
Install.cmd --codex "D:\Tools\codex.exe" --codex-home "D:\MyCodexData"
```

WorkBuddy 数据目录默认是当前 Windows 用户的 `.workbuddy`。安装器在其下的 `codex-connector` 保存本机程序和配置备份。当已有不同的同名连接器时，安装器会提示冲突，原有安装仍可使用。

## 随包运行时

包含 [Python 3.13.17 Windows x64 嵌入式运行时](https://www.python.org/downloads/release/python-31317/)，许可见 `runtime/LICENSE.txt`。包内无需提供 API 密钥、账号文件或会话记录。
