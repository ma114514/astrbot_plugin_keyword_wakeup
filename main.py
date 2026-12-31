"""指定 QQ 群内的关键词唤醒。只决定是否放行，回复交给 AstrBot。"""

import asyncio
import json
from collections import defaultdict, deque
from dataclasses import dataclass
from time import monotonic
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
WINDOW_MINUTES = 10
type GroupKey = tuple[str, str, str]


@dataclass(slots=True)
class _Counts:
    second: int
    timeouts: int = 0
    limited: int = 0
    blocked: int = 0


class _Activity:
    """按单调时钟的整秒合并计数，突发消息不会逐条占用内存。"""

    def __init__(self):
        self.running = 0
        self.recent: deque[_Counts] = deque()

    def _expire(self) -> int:
        now = int(monotonic())
        while self.recent and self.recent[0].second <= now - WINDOW_MINUTES * 60:
            self.recent.popleft()
        return now

    def current(self) -> _Counts:
        now = self._expire()
        if not self.recent or self.recent[-1].second != now:
            self.recent.append(_Counts(now))
        return self.recent[-1]

    def totals(self) -> _Counts:
        total = _Counts(self._expire())
        for item in self.recent:
            total.timeouts += item.timeouts
            total.limited += item.limited
            total.blocked += item.blocked
        return total


def _ai_prefix(cfg: AstrBotConfig) -> str:
    # 和 AgentRequestSubStage 一样，先扣除普通前缀，再检查 AI 额外前缀。
    prefix = cfg["provider_settings"]["wake_prefix"]
    for wake_prefix in cfg["wake_prefix"]:
        prefix = prefix.removeprefix(wake_prefix)
    return prefix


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
        self._history: dict[GroupKey, deque[dict]] = {}
        self._activity: dict[GroupKey, _Activity] = defaultdict(_Activity)
        self._disabled_reason = "配置无效，请检查插件配置"

    async def initialize(self) -> None:
        try:
            settings = Settings.read(self.config)
        except (KeyError, ValueError) as exc:
            self.logger.warning("关键词唤醒已停用，配置无效。%s", exc)
            return
        if not settings.groups or not settings.keywords:
            self._disabled_reason = "请填写群列表和关键词"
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
        self._activity.clear()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.command("关键词诊断", priority=110)
    async def diagnose(self, event: AstrMessageEvent):
        """查看本群关键词唤醒配置和最近的判断统计。"""
        if not event.is_admin() or event.is_stopped():
            return
        # 先读进入插件时的标记，再阻止这条管理指令触发默认聊天。
        blocked = event.call_llm
        event.should_call_llm(True)
        group = str(event.get_group_id())
        settings = self.settings
        if settings is None:
            status = f"已停用，{self._disabled_reason}"
        elif group not in settings.groups:
            status = "未启用，本群不在群列表中"
        else:
            status = "已配置"
        cfg = self.context.get_config(umo=event.unified_msg_origin)
        enabled = cfg["provider_settings"]["enable"]
        lines = [
            f"本群关键词唤醒{status}",
            f"当前会话 AI {'已开启' if enabled else '已关闭'}，"
            f"{'需要' if _ai_prefix(cfg) else '无需'}额外唤醒前缀",
            f"本条指令处理前的默认请求禁止标记{'已设置' if blocked else '未设置'}",
        ]
        if settings is not None and group in settings.groups:
            key = (event.get_platform_id(), event.get_self_id(), group)
            activity = self._activity.get(key) or _Activity()
            counts = activity.totals()
            limit = settings.max_concurrent or "不限"
            lines.extend(
                [
                    f"判断中 {activity.running}，并发上限 {limit}",
                    f"近 {WINDOW_MINUTES} 分钟判断超时 {counts.timeouts} 次，"
                    f"并发已满跳过 {counts.limited} 次，默认请求被禁止 {counts.blocked} 次",
                ]
            )
        yield event.plain_result("\n".join(lines)).use_markdown(False)
        event.stop_event()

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
        key = (event.get_platform_id(), bot, group)
        current = {
            "received_at": event.created_at,
            "sender_id": event.get_sender_id(),
            "sender_name": event.get_sender_name(),
            "text": text,
        }
        matched = []
        if not event.is_at_or_wake_command:
            matched = [word for word in settings.keywords if word in text]

        # 只为需要判断的消息复制历史，在首次 await 前固定快照并记录当前消息。
        history = []
        if settings.history_size:
            buffer = self._history[key]
            if matched and not event.call_llm:
                history = list(buffer)
            buffer.append({**current, "text": text[:HISTORY_TEXT_LIMIT]})
        if not matched:
            return

        activity = self._activity[key]
        if event.call_llm:
            activity.current().blocked += 1
            return
        prefix = _ai_prefix(self.context.get_config(umo=event.unified_msg_origin))
        if prefix and not event.get_message_str().startswith(prefix):
            return

        # 在首次 await 前检查并占用名额，不为超出上限的消息创建等待队列。
        if settings.max_concurrent and activity.running >= settings.max_concurrent:
            activity.current().limited += 1
            return
        state = {
            "bot_id": bot,
            "matched_keywords": matched,
            "history": history,
            "current_message": current,
        }
        activity.running += 1
        try:
            async with asyncio.timeout(settings.timeout):
                reply = await self._judge(settings, state, event.unified_msg_origin)
        except TimeoutError:
            activity.current().timeouts += 1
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
        finally:
            activity.running -= 1
            if event.call_llm:
                activity.current().blocked += 1

        if reply is not True:
            self.logger.debug("群 %s 的消息未通过回复判断。", group)
        elif (
            self.settings is settings and not event.call_llm and not event.is_stopped()
        ):
            event.is_at_or_wake_command = True
