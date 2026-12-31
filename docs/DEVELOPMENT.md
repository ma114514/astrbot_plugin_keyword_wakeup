# 开发与验证

[返回使用说明](../README.md)

本版以 [AstrBot v4.30.4](https://github.com/AstrBotDevs/AstrBot/releases/tag/v4.30.4) 和 Python 3.12 为基线。插件运行时只导入标准库和 `astrbot.api`。版本号以 `metadata.yaml` 为准，构建脚本从中读取名称和版本。

## 消息处理

[唤醒检查](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/astrbot/core/pipeline/waking_check/stage.py)在插件处理器执行前就会把过滤通过的事件标为 `is_wake`。因此，群聊、aiocqhttp 和目标群过滤器先排除无关事件。自定义过滤器只读取当前配置，不缓存消息，也不调用模型。历史条数为零时，未命中的普通消息不激活本插件。

开启历史时，目标群的普通文本也会进入后续流程，受核心限流等规则约束。群消息通过核心检查后才进入处理器。处理器仅提取 `Plain` 文本段，用换行分隔，避免把适配器拼入的 @ 昵称和账号当作关键词。群号取自 `get_group_id()`，会话标识只用于读取会话配置和选择当前模型。

缓存按平台实例、机器人账号、实际群号隔离。同群不同成员共享上下文。每条历史文本最多保留 2000 个字符，当前消息保留全文。已由核心唤醒的消息可供后续判断参考。命中时先复制此前的历史，再加入当前消息，全部在首次异步等待前完成。并发请求各用自己的快照，不保证回复顺序。重载或停用后，旧请求即使返回肯定结果也不能唤醒。

## 管理员诊断与并发控制

`/关键词诊断` 只在 aiocqhttp 群聊中处理，要求 AstrBot 管理员身份。诊断优先于历史处理器，读取本次事件原有的 `call_llm` 后禁止本条指令的默认模型请求，回复后停止传播。群列表为空、配置无效、非目标群和会话 AI 关闭时也能诊断。没有通过宿主白名单等检查的事件不会进入处理器。

`max_concurrent_judgments` 默认 2，范围 0 到 32，0 表示不限。并发和计数按历史的同一组键隔离，关闭历史时仍有效。在首次异步等待前占用名额，涵盖提供商查找和两种判断方式，结束、异常、超时和取消都释放名额。达到上限时不排队，当前消息按原配置写入历史。

近 10 分钟的计数按单调时钟逐秒合并，最多保留 600 个时间段，只统计进入本插件处理器的关键词消息。判断前或等待期间观察到禁止标记都会计数。其他插件稍后设置的标记、被核心或过滤器提前排除的消息无法统计。诊断只读取本群数据，不写入聊天历史。重载、停用或重启清空统计。

## 模型接口

两种判断方式共用当前消息、命中词、机器人账号和历史。消息包含接收时间、发送者 ID、昵称和文本。判断规则与数据分开传入，超时覆盖提供商选择及模型调用。

- `chat` 使用 [Context.llm_generate](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/astrbot/core/star/context.py#L196)。模型留空时通过 `get_current_chat_provider_id(umo=...)` 获取当前聊天模型。请求不附带会话历史或工具。按该版本聊天提供商接口设置 `request_max_retries=1`，含首次请求。只接受单个 JSON 对象，格式为 `{"should_reply":true}` 或 `{"should_reply":false}`。重复键、多余字段、非布尔值、解释、代码块或工具调用均不放行。
- `decision` 使用 [Context.decision.yes_no](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/astrbot/core/provider/decision.py#L125)。把规则作为问题，消息数据以字典传入 `state`。模型留空时使用默认判断提供商。肯定概率达到阈值时返回真。阈值允许 0.01 到 1，默认 0.7。提供商负责验证概率格式。

仅当判断结果为真且事件仍允许回答时，插件设置 `event.is_at_or_wake_command = True`，由 [ProcessStage](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/astrbot/core/pipeline/process_stage/stage.py) 触发默认 Agent。关键词判断处理器不发送消息、不覆盖原文、不设置 `provider_request`，也不把判断历史注入正式会话。失败只记录群号和错误类型，插件不重试或切换模型。

## 本地验证

准备 [v4.30.4 源码](https://github.com/AstrBotDevs/AstrBot/tree/v4.30.4) 并在 AstrBot 源码目录运行 `uv sync --python 3.12 --no-install-project`。回到插件源码目录，把下方路径换成实际的 AstrBot 源码路径。测试使用独立临时目录。

```bash
export ASTRBOT_SRC=/path/to/AstrBot
export PYTHONPATH="$ASTRBOT_SRC"
"$ASTRBOT_SRC/.venv/bin/ruff" check .
"$ASTRBOT_SRC/.venv/bin/ruff" format --check .
"$ASTRBOT_SRC/.venv/bin/python" build_package.py
"$ASTRBOT_SRC/.venv/bin/python" -m unittest discover -s tests -v
"$ASTRBOT_SRC/.venv/bin/python" tests/integration_astrbot.py ../astrbot_plugin_keyword_wakeup_v1.2.0.zip
```

单元测试使用 AstrBot 事件、过滤器与模型响应对象，检查群范围、关键词、上下文、权限、统计过期、突发限流、异常和取消后的名额释放、WebUI 配置定义及安装包内容。集成测试通过插件管理器安装 ZIP、保存配置、重载和停用插件。模拟 OneBot 输入走实际的 aiocqhttp 适配器、配置路由、白名单、消息流水线与 Agent 输入检查。聊天模型使用替身，专用判断模型通过真实的 OpenAI 判断适配器连接本地模拟传输。模拟 OneBot 对端检查管理员诊断的发送次数、群号和内容，覆盖普通成员拒绝、禁止标记、并发跳过和超时。非法概率、缺失提供商和超时用例会产生预期警告。

## 真实群聊验收

以下步骤需要实际 QQ 群、WebUI 和模型服务。离线测试不覆盖这些外部服务。

1. 在测试群配置“小助手”和“机器人”，默认聊天模式下比较直接提问与只提到名字的消息。确认同一条消息含两个关键词时最多放行一次。
2. 改用天气规则，比较天气问题、算术问题和缺少关键词的后续提问。检查 @ 和普通前缀仍按原设置工作。
3. 用另一个群、私聊、机器人自身消息和 @ 其他同名群友的消息，确认没有额外判断。
4. 开启专用判断模型，分别试用指定实例和默认实例。调整阈值并核对提供商记录。模拟模型不可用，确认不改用聊天模型。
5. 将历史条数改为零，重载后确认判断请求不含之前的消息。清空群列表或关键词后，确认插件停止触发。
6. 用管理员和普通成员各发送一次 `/关键词诊断`，确认只有管理员能查询。把每群上限设为 1，在首个判断未结束时发送第二条命中消息，核对跳过计数及后续名额释放。
