"""在隔离目录中安装 ZIP，用真实 AstrBot 流水线验证 OneBot 消息和模型路由。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

NAME = "astrbot_plugin_keyword_wakeup"


async def exercise(root: Path, archive: Path):
    from aiocqhttp import Event
    from aiocqhttp.api_impl import ResultStore
    from astrbot import __version__
    from astrbot.api.provider import LLMResponse, Provider
    from astrbot.api.star import Context
    from astrbot.core import astrbot_config as config
    from astrbot.core import db_helper, sp
    from astrbot.core.agent_input import prepare_agent_input
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        InternalAgentSubStage,
    )
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.provider.manager import ProviderManager
    from astrbot.core.provider.sources.openai_decision_source import (
        OpenAIDecisionProvider,
    )
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.core.umop_config_router import UmopConfigRouter
    from astrbot.core.utils.metrics import Metric

    assert __version__ == "4.30.4"
    config["admins_id"] = ["88"]
    config["wake_prefix"] = ["/"]
    config["provider_settings"].update(enable=True, wake_prefix="")
    config["platform_settings"].update(
        enable_id_white_list=True,
        id_whitelist=["123", "789"],
        no_permission_reply=True,
        wl_ignore_admin_on_group=False,
    )
    config["platform_settings"]["rate_limit"]["count"] = 0
    router = UmopConfigRouter(sp)
    await router.initialize()
    profiles = AstrBotConfigManager(config, router, sp)
    await profiles.initialize()
    adapter = AiocqhttpAdapter(
        {"id": "test-qq", "ws_reverse_host": "localhost", "ws_reverse_port": 0},
        {},
        asyncio.Queue(),
    )
    replies = []

    class Peer:
        async def send(self, data):
            op = json.loads(data)
            if op["action"] == "get_group_member_info":
                result = {"card": "小助手"}
            else:
                assert op["action"] == "send_group_msg", op
                params = op["params"]
                text = "".join(
                    part["data"]["text"]
                    for part in params["message"]
                    if part["type"] == "text"
                )
                replies.append((params["group_id"], text))
                result = {"message_id": len(replies)}
            asyncio.get_running_loop().call_soon(
                ResultStore.add,
                {"status": "ok", "retcode": 0, "echo": op["echo"], "data": result},
            )

    adapter.bot._wsr_api_clients["11"] = Peer()
    personas = SimpleNamespace(default_persona="")
    providers = ProviderManager(profiles, db_helper, personas)
    chat = Mock(spec=Provider)
    chat.meta.return_value.id = "local-chat"
    chat.text_chat = AsyncMock(
        return_value=LLMResponse("assistant", '{"should_reply":true}')
    )
    providers.inst_map["local-chat"] = chat
    providers.provider_insts.append(chat)
    requests = []
    probabilities = iter([0.69, 0.7, 1.2, 0.95])

    def decide(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "answers": [
                    {
                        "type": "predicate",
                        "name": "q0",
                        "probability": next(probabilities),
                    }
                ]
            },
        )

    decision = OpenAIDecisionProvider(
        {
            "id": "local-judge",
            "type": "openai_decision",
            "model": "test",
            "api_base": "https://test.invalid/v1",
        },
        {},
        transport=httpx.MockTransport(decide),
    )
    providers.inst_map["local-judge"] = decision
    providers.decision_provider_insts.append(decision)
    context = Context(
        asyncio.Queue(),
        config,
        db_helper,
        providers,
        SimpleNamespace(platform_insts=[adapter]),
        Mock(),
        Mock(),
        personas,
        profiles,
        Mock(),
        Mock(),
    )
    manager = PluginManager(context, config)
    manager.reserved_plugin_path = str(root / "no-builtins")
    copy = root / archive.name
    shutil.copyfile(archive, copy)
    received = []

    async def capture_agent(stage, event, provider_wake_prefix):
        # 在正式请求通过核心准入后截取，不运行外部聊天服务。
        result = await prepare_agent_input(
            context, event, provider_wake_prefix=provider_wake_prefix
        )
        if result is not None:
            received.append(result.event.message_str)
            yield

    async def configure(**fields):
        metadata = context.get_registered_star(NAME)
        old = metadata.star_cls
        metadata.config.update(fields)
        await metadata.config.save_config_async()
        ok, reason = await context.reload_star(NAME)
        assert ok, reason
        assert not old._history and not old._activity
        return context.get_registered_star(NAME).star_cls

    async def dispatch(
        text, group=123, sender=22, mention=None, *, reply=False, veto=False
    ):
        segments = [{"type": "text", "data": {"text": text}}]
        if mention:
            segments.insert(0, {"type": "at", "data": {"qq": mention}})
        raw = Event(
            {
                "time": 1234567890,
                "self_id": 11,
                "post_type": "message",
                "message_type": "group",
                "sub_type": "normal",
                "message_id": next(ids),
                "group_id": group,
                "user_id": sender,
                "sender": {"user_id": sender, "nickname": "小明"},
                "message": segments,
                "raw_message": text,
            }
        )
        message = await adapter.convert_message(raw)
        event = adapter.create_event(message)
        event.session_id = f"{sender}_{group}"
        event.should_call_llm(veto)
        event.send = AsyncMock(wraps=event.send)
        before = len(replies)
        await scheduler.execute(event)
        assert event.send.await_count == int(reply), event.send.await_args_list
        if reply:
            assert len(replies) == before + 1
            assert replies[-1][0] == group
            assert replies[-1][1]

        assert event.get_extra("provider_request") is None
        return event

    ids = iter(range(1, 100))
    try:
        with (
            patch.object(Metric, "upload", new=AsyncMock()),
            patch.object(InternalAgentSubStage, "process", capture_agent),
        ):
            await manager.install_plugin_from_file(str(copy))
            meta = context.get_registered_star(NAME)
            assert meta.initialized and meta.config["group_ids"] == []
            assert Path(meta.module.__file__).is_relative_to(root / "data/plugins")
            scheduler = PipelineScheduler(
                PipelineContext(
                    config, manager, "default", agent_runtimes={"astrbot": Mock()}
                )
            )
            await scheduler.initialize()
            assert not (await dispatch("小助手")).is_wake
            assert meta.config["max_concurrent_judgments"] == 2
            await dispatch("/关键词诊断", sender=88, reply=True)
            assert "请填写群列表和关键词" in replies[-1][1]
            plugin = await configure(
                group_ids=["123", "456"], keywords=["小助手", "Bot"]
            )
            assert not (await dispatch("小助手", group=789)).is_wake
            assert (await dispatch("小助手", group=456)).is_stopped()
            assert not plugin._history
            await dispatch("/关键词诊断", sender=22, reply=True)
            assert "关键词唤醒" not in replies[-1][1]
            await dispatch("/关键词诊断", group=789, sender=88, reply=True)
            assert "本群不在群列表中" in replies[-1][1]
            await dispatch("/关键词诊断", group=456, sender=88)
            admin = await dispatch("/关键词诊断", sender=88, reply=True)
            assert admin.call_llm and admin.is_stopped()
            assert "禁止标记未设置" in replies[-1][1]
            assert "判断中 0，并发上限 2" in replies[-1][1]
            assert not plugin._history and not plugin._activity and not received
            await dispatch("测试", mention="42")
            await dispatch("上一条", sender=33)
            chat.text_chat.assert_not_awaited()
            await dispatch("小助手 Bot 你好")
            chat.text_chat.assert_awaited_once()
            args = chat.text_chat.await_args.kwargs
            assert args["func_tool"] is None and args["contexts"] == []
            assert args["request_max_retries"] == 1
            assert [m["text"] for m in json.loads(args["prompt"])["history"]] == [
                "测试",
                "上一条",
            ]
            assert received == ["小助手 Bot 你好"], received
            await dispatch("/小助手前缀")
            await dispatch("小助手原生", mention="11")
            assert received[1:] == ["小助手前缀", "小助手原生"], received
            chat.text_chat.assert_awaited_once()
            config["provider_settings"]["wake_prefix"] = "AI"
            await dispatch("小助手")
            config["provider_settings"]["wake_prefix"] = ""
            config["provider_settings"]["enable"] = False
            await dispatch("小助手")
            await dispatch("/关键词诊断", sender=88, reply=True, veto=True)
            assert "AI 已关闭" in replies[-1][1]
            assert "禁止标记已设置" in replies[-1][1]
            assert "上一条" not in replies[-1][1] and "小助手" not in replies[-1][1]
            config["provider_settings"]["enable"] = True
            chat.text_chat.assert_awaited_once()
            chat.text_chat.return_value = LLMResponse(
                "assistant", '{"should_reply":false}'
            )
            await dispatch("小助手不回复")
            assert chat.text_chat.await_count == 2 and len(received) == 3
            await configure(judge_mode="decision", decision_provider_id="local-judge")
            for i in range(3):
                await dispatch(f"小助手{i}")
            assert len(requests) == 3 and received[3:] == ["小助手1"], received
            assert requests[0]["input"][0]["content"][0]["data"]["history"] == []
            assert requests[0]["questions"][0]["type"] == "predicate"
            await configure(decision_provider_id="", context_messages=0)
            assert not (await dispatch("普通消息")).is_wake
            await dispatch("Bot")
            assert len(requests) == 4 and received[4:] == ["Bot"]
            await configure(decision_provider_id="missing")
            await dispatch("小助手")
            assert len(received) == 5 and len(requests) == 4
            assert chat.text_chat.await_count == 2
            await configure(judge_mode="chat", max_concurrent_judgments=1)
            started, release = asyncio.Event(), asyncio.Event()

            async def hold(**kwargs):
                started.set()
                await release.wait()
                return LLMResponse("assistant", '{"should_reply":true}')

            chat.text_chat.side_effect = hold
            first = asyncio.create_task(dispatch("小助手第一问"))
            try:
                await asyncio.wait_for(started.wait(), 5)
                await dispatch("小助手第二问", sender=33)
                await dispatch("/关键词诊断", sender=88, reply=True)
                assert "判断中 1，并发上限 1" in replies[-1][1]
                assert "并发已满跳过 1 次" in replies[-1][1]
                assert chat.text_chat.await_count == 3
            finally:
                release.set()
                await first
            assert received[5:] == ["小助手第一问"]
            chat.text_chat.side_effect = TimeoutError
            await dispatch("小助手超时")
            await dispatch("/关键词诊断", sender=88, reply=True)
            assert "判断中 0" in replies[-1][1] and "判断超时 1 次" in replies[-1][1]
            assert len(received) == 6 and chat.text_chat.await_count == 4
            assert len(replies) == 7
            await manager.turn_off_plugin(NAME)
            assert not (await dispatch("小助手")).is_wake
    finally:
        await decision.terminate()


async def run(root, archive):
    from astrbot.core import db_helper, sp

    try:
        await db_helper.initialize()
        await sp.initialize()
        await exercise(root, archive)
    finally:
        await sp.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        for item in ("config", "plugins"):
            (Path(directory) / "data" / item).mkdir(parents=True)
        os.environ["ASTRBOT_ROOT"] = directory
        sys.path.insert(0, directory)
        asyncio.run(run(Path(directory), Path(sys.argv[1]).resolve()))
    print(
        "AstrBot 4.30.4 ZIP installation, reload, OneBot admin diagnostics, per-group limits and provider routing passed."
    )
