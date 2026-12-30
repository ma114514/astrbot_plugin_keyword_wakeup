"""指定 QQ 群内的关键词唤醒。只决定是否放行，回复交给 AstrBot。"""

import asyncio
import json
from collections import defaultdict, deque
from typing import ClassVar

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star

from .settings import Settings

OUTPUT_RULE = (
    '\n只返回 {"should_reply":true} 或 {"should_reply":false}。'
    "不要解释、使用 Markdown 或直接回答群消息。"
)
HISTORY_TEXT_LIMIT = 2000


def parse_decision(text: str) -> bool:
    # 保留键值对才能拒绝重复的 should_reply，避免 JSON 解析器默认取最后一个。
    pairs = json.loads(text, object_pairs_hook=tuple)
    if isinstance(pairs, tuple) and len(pairs) == 1:
        key, value = pairs[0]
        if key == "should_reply" and type(value) is bool:
            return value
    raise ValueError("判断结果应只包含一个布尔字段 should_reply")


def _plain_text(event: AstrMessageEvent) -> str:
    # aiocqhttp 的 message_str 可能包含自动拼入的 @ 昵称和账号。
    return "\n".join(c.text for c in event.get_messages() if isinstance(c, Plain))


class TargetGroup(filter.CustomFilter):
    # AstrBot 在导入模块时实例化过滤器，加载插件后才注入配置。
    # 过滤阶段只读取当前模块的不可变配置，不在白名单检查前留存消息。
    active: ClassVar[Settings | None] = None

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        settings = self.active
        if (
            settings is None
            or event.event_kind != "message"
            or str(event.get_group_id()) not in settings.groups
            or not event.get_sender_id()
            or event.get_sender_id() == event.get_self_id()
            or not cfg.get("provider_settings", {}).get("enable", True)
        ):
            return False
        if settings.history_size:
            return any(
                isinstance(c, Plain) and c.text.strip() for c in event.get_messages()
            )
        if event.is_at_or_wake_command or event.call_llm:
            return False
        text = _plain_text(event)
        return any(word in text for word in settings.keywords)


class KeywordWakeupPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.settings: Settings | None = None
        self._history: dict[tuple[str, str, str], deque[dict]] = {}

    async def initialize(self) -> None:
        try:
            settings = Settings.read(self.config)
        except (KeyError, ValueError) as exc:
            self.logger.warning("关键词唤醒已停用，配置无效。%s", exc)
            return
        if not settings.groups or not settings.keywords:
            self.logger.info("请填写群列表和关键词后启用关键词唤醒。")
            return
        self.settings = settings
        self._history = defaultdict(lambda: deque(maxlen=settings.history_size))
        TargetGroup.active = settings

    async def terminate(self) -> None:
        if TargetGroup.active is self.settings:
            TargetGroup.active = None
        self.settings = None
        self._history.clear()

    async def _judge(self, settings: Settings, state: dict, umo: str) -> bool:
        if settings.threshold is not None:
            return await self.context.decision.yes_no(
                question=settings.question,
                state=state,
                threshold=settings.threshold,
                provider_id=settings.provider_id or None,
            )

        provider_id = (
            settings.provider_id
            or await self.context.get_current_chat_provider_id(umo=umo)
        )
        response = await self.context.llm_generate(
            chat_provider_id=provider_id,
            system_prompt=settings.question + OUTPUT_RULE,
            prompt=json.dumps(state, ensure_ascii=False, separators=(",", ":")),
            contexts=[],
            tools=None,
            request_max_retries=1,
        )
        if response.role != "assistant" or response.tools_call_name:
            raise ValueError("聊天模型未返回普通回答")
        return parse_decision(response.completion_text)

    @filter.custom_filter(TargetGroup)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=100)
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        """从已通过核心检查的群消息中判断是否需要回复。"""
        settings = self.settings
        if settings is None or event.is_stopped():
            return
        group = str(event.get_group_id())
        text = _plain_text(event)
        if not text.strip():
            return

        bot = event.get_self_id()
        current = {
            "received_at": event.created_at,
            "sender_id": event.get_sender_id(),
            "sender_name": event.get_sender_name(),
            "text": text,
        }
        matched = []
        if not event.is_at_or_wake_command and not event.call_llm:
            matched = [word for word in settings.keywords if word in text]

        # 只为需要判断的消息复制历史，在首次 await 前固定快照并记录当前消息。
        history = []
        if settings.history_size:
            buffer = self._history[event.get_platform_id(), bot, group]
            if matched:
                history = list(buffer)
            buffer.append({**current, "text": text[:HISTORY_TEXT_LIMIT]})
        if not matched:
            return

        # 和 AgentRequestSubStage 一样，先扣除普通前缀，再检查 AI 额外前缀。
        cfg = self.context.get_config(umo=event.unified_msg_origin)
        prefix = cfg["provider_settings"]["wake_prefix"]
        for wake_prefix in cfg["wake_prefix"]:
            prefix = prefix.removeprefix(wake_prefix)
        if prefix and not event.get_message_str().startswith(prefix):
            return

        state = {
            "bot_id": bot,
            "matched_keywords": matched,
            "history": history,
            "current_message": current,
        }
        try:
            async with asyncio.timeout(settings.timeout):
                reply = await self._judge(settings, state, event.unified_msg_origin)
        except TimeoutError:
            self.logger.warning("群 %s 判断超时，请检查模型或调整等待时间。", group)
            return
        except Exception as exc:
            # 提供商异常可能包含请求、凭据或模型输出，只记录异常类型。
            self.logger.warning(
                "群 %s 判断失败（%s），请检查模型和判断规则。",
                group,
                type(exc).__name__,
            )
            return

        if reply is not True:
            self.logger.debug("群 %s 的消息未通过回复判断。", group)
        elif (
            self.settings is settings and not event.call_llm and not event.is_stopped()
        ):
            event.is_at_or_wake_command = True
