"""材料语义工具调用和真实回执；模型选择用模拟响应，后台校验走实际函数。"""

import copy
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import WatchError

from src.agent.tools import jira_tools
from src.material_transfer import MaterialTransferQueue
from tests.agent.test_agent import make_agent, tool_call_message


@pytest.fixture
def material_agent(monkeypatch):
    agent, llm, feishu, session = make_agent()
    target = {"folder_path": "华北地区/现场jira问题上传数据文件/北京识渊/jira-75",
              "customer_path": "华北地区/现场jira问题上传数据文件/北京识渊", "material_url": ""}
    source = {"filename": "insp_rgb.jpg", "message_id": "private_message", "file_key": "private_key"}
    preview = {"issue_key": "SMTAOITS-75", "preview_id": "a" * 32, "minutes": 10, "summary": "材料",
               "shown": True, "submitted": False, "target": target, "targets": [target],
               "expected_links": [], "sources": [source], "candidates": {"batch:1": source},
               "selected_refs": ["batch:1"], "open_id": "ou_1", "chat_id": "oc_1", "user_name": "wukangle"}
    queue = MagicMock()
    queue.get_preview.side_effect = lambda user, chat: preview if (user, chat) == ("ou_1", "oc_1") else {}
    queue.get_state.return_value = {}
    queue.confirm_preview.return_value = preview["preview_id"]
    queue.save_preview.return_value = "b" * 32
    agent._material_transfer_queue = queue
    agent._registry.register("prepare_issue_material_append", "材料操作")(jira_tools.prepare_issue_material_append)
    monkeypatch.setattr(jira_tools, "read_material_issue", MagicMock(return_value={}))
    monkeypatch.setattr(jira_tools, "_append_material_targets", MagicMock(return_value=([], [target])))
    return agent, llm, feishu, session, queue, preview


def material_call(preview, action, **changes):
    return tool_call_message("prepare_issue_material_append", {
        "issue_key": preview["issue_key"], "preview_id": preview["preview_id"], "action": action, **changes,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["确认材料上传", "就把这些传过去", "可以，按刚才那份清单办", "确认上传材料"])
async def test_confirmation_reaches_existing_queue_without_fixed_phrases(material_agent, words):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.return_value = material_call(preview, "confirm")
    await agent.run(words, "ou_1", "oc_1")
    queue.confirm_preview.assert_called_once_with("ou_1", "oc_1", preview["preview_id"])
    queue.clear_preview.assert_not_called()
    queue.mark_preview_shown.assert_not_called()
    llm.chat.assert_awaited_once()
    messages = llm.chat.call_args.args[0]
    assert [item["content"] for item in messages if item["role"] == "user"][-1] == words
    assert "private_message" not in json.dumps(messages) and "private_key" not in json.dumps(messages)
    assert preview["preview_id"] in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_fake_success_retries_model_then_submits_real_task(material_agent):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.side_effect = [{"content": "已提交转存任务。"}, material_call(preview, "confirm")]
    await agent.run("确认材料上传", "ou_1", "oc_1")
    assert llm.chat.await_count == 2
    assert llm.chat.call_args.kwargs["tool_choice"] == "required"
    assert not {"create_issue", "add_comment", "transition_issue"} & {
        item["function"]["name"] for item in llm.chat.call_args.kwargs["tools"]
    }
    queue.confirm_preview.assert_called_once()
    assert preview["preview_id"] in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_repeated_fake_success_never_becomes_receipt_or_history(material_agent):
    agent, llm, feishu, session, queue, _ = material_agent
    fake = "两个附件已提交后台任务。"
    llm.chat.return_value = {"content": fake}
    await agent.run("就传这些", "ou_1", "oc_1")
    assert llm.chat.await_count == 2
    queue.confirm_preview.assert_not_called()
    assert "未提交新的转存任务" in feishu.send_text.call_args.args[1]
    assert fake not in session._redis.setex.call_args.args[2]


@pytest.mark.asyncio
async def test_retry_cannot_invent_other_write_operations(material_agent):
    agent, llm, feishu, _, queue, _ = material_agent
    llm.chat.side_effect = [{"content": "已提交材料。"}, tool_call_message("create_issue", {})]
    agent._registry.execute = AsyncMock()
    await agent.run("确认材料上传", "ou_1", "oc_1")
    agent._registry.execute.assert_not_awaited()
    queue.confirm_preview.assert_not_called()
    assert "未提交新的转存任务" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"preview_id": "old"}, {"issue_key": "SMTAOITS-76"}, {"minutes": 3}])
async def test_mismatched_or_changed_confirmation_preserves_preview(material_agent, changes):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.return_value = material_call(preview, "confirm", **changes)
    await agent.run("确认材料上传", "ou_1", "oc_1")
    queue.confirm_preview.assert_not_called()
    queue.clear_preview.assert_not_called()
    assert "预览" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,chat", [("ou_other", "oc_1"), ("ou_1", "oc_other")])
async def test_other_user_or_chat_cannot_confirm_preview(material_agent, sender, chat):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.return_value = material_call(preview, "confirm")
    await agent.run("上传刚才的材料", sender, chat)
    queue.confirm_preview.assert_not_called()
    assert "没有匹配" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", ["expired", "unshown", "no_target", "different_user"])
async def test_invalid_preview_cannot_submit(material_agent, ready):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.return_value = material_call(preview, "confirm")
    if ready == "expired":
        queue.get_preview.side_effect = lambda *args: {}
    elif ready == "unshown":
        preview["shown"] = False
    elif ready == "no_target":
        preview["target"] = None
    else:
        preview["user_name"] = "other"
    await agent.run("可以上传", "ou_1", "oc_1")
    queue.confirm_preview.assert_not_called()
    assert "预览" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False])
async def test_cancel_uses_tool_result_and_does_not_submit(material_agent, cancelled):
    agent, llm, feishu, _, queue, preview = material_agent
    queue.cancel_preview.return_value = cancelled
    llm.chat.return_value = material_call(preview, "cancel")
    await agent.run("先别传了，这份作废", "ou_1", "oc_1")
    queue.cancel_preview.assert_called_once_with("ou_1", "oc_1", preview["preview_id"])
    queue.confirm_preview.assert_not_called()
    assert ("已取消" if cancelled else "本次未取消") in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,label", [("queued", "排队中"), ("running", "处理中"),
                                        ("completed", "转存完成"), ("failed", "转存失败")])
async def test_status_reads_backend_without_resubmitting(material_agent, status, label):
    agent, llm, feishu, _, queue, preview = material_agent
    preview["submitted"] = True
    queue.get_state.return_value = {"status": status}
    llm.chat.return_value = material_call(preview, "status")
    await agent.run("那份文件现在到底传好了没？", "ou_1", "oc_1")
    assert label in feishu.send_text.call_args.args[1]
    queue.confirm_preview.assert_not_called()
    queue.clear_preview.assert_not_called()


@pytest.mark.asyncio
async def test_prepare_refreshes_preview_and_requires_another_turn(material_agent, monkeypatch):
    agent, llm, feishu, _, queue, preview = material_agent
    fresh = copy.deepcopy(preview)
    fresh["minutes"] = 20
    prepare = AsyncMock(return_value=fresh)
    monkeypatch.setattr(jira_tools, "_prepare_append_preview", prepare)
    message = material_call(preview, "prepare", minutes=20)
    llm.chat.return_value = message
    await agent.run("改为最近二十分钟的材料", "ou_1", "oc_1")
    queue.clear_preview.assert_called_once()
    queue.save_preview.assert_called_once()
    queue.mark_preview_shown.assert_called_once_with("ou_1", "oc_1", "b" * 32)
    queue.confirm_preview.assert_not_called()
    assert "最近20分钟" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("material_first", [False, True])
async def test_material_and_other_write_batch_executes_neither(material_agent, material_first):
    agent, llm, feishu, _, queue, preview = material_agent
    calls = [material_call(preview, "confirm")["tool_calls"][0],
             tool_call_message("add_comment", {"issue_key": "SMTAOITS-75", "comment": "test"})["tool_calls"][0]]
    llm.chat.return_value = {"tool_calls": calls if material_first else list(reversed(calls))}
    agent._registry.execute = AsyncMock()
    await agent.run("确认材料上传", "ou_1", "oc_1")
    agent._registry.execute.assert_not_awaited()
    queue.confirm_preview.assert_not_called()
    assert "未执行" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_multiple_material_actions_cannot_confirm_changed_preview(material_agent):
    agent, llm, feishu, _, queue, preview = material_agent
    message = material_call(preview, "prepare", minutes=20)
    message["tool_calls"] += material_call(preview, "confirm")["tool_calls"]
    llm.chat.return_value = message
    await agent.run("改为最近二十分钟后再上传", "ou_1", "oc_1")
    queue.clear_preview.assert_not_called()
    queue.confirm_preview.assert_not_called()
    assert "未执行" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_unrelated_issue_query_can_use_original_tools(material_agent):
    agent, llm, feishu, _, queue, _ = material_agent
    llm.chat.side_effect = [tool_call_message("get_issue", {"issue_key": "PROJ-1"}),
                           {"content": "PROJ-1 的标题是测试事项。"}]
    await agent.run("查一下 PROJ-1", "ou_1", "oc_1")
    assert "PROJ-1" in feishu.send_text.call_args.args[1]
    queue.confirm_preview.assert_not_called()


@pytest.mark.asyncio
async def test_material_storage_failure_does_not_block_other_issue_query(material_agent):
    agent, llm, feishu, _, queue, _ = material_agent
    queue.get_preview.side_effect = RuntimeError("Redis unavailable")
    llm.chat.side_effect = [tool_call_message("get_issue", {"issue_key": "PROJ-1"}),
                           {"content": "PROJ-1 的标题是测试事项。"}]
    await agent.run("查一下 PROJ-1", "ou_1", "oc_1")
    assert "PROJ-1" in feishu.send_text.call_args.args[1]
    queue.confirm_preview.assert_not_called()


@pytest.mark.asyncio
async def test_changed_directory_does_not_clear_replaced_preview(material_agent, monkeypatch):
    agent, llm, feishu, _, queue, preview = material_agent
    llm.chat.return_value = material_call(preview, "confirm")
    monkeypatch.setattr(jira_tools, "_append_material_targets", MagicMock(return_value=(["new"], [])))
    queue.cancel_preview.side_effect = ValueError("材料预览已变化，请重新查看后操作")
    await agent.run("上传这些材料", "ou_1", "oc_1")
    queue.cancel_preview.assert_called_once_with("ou_1", "oc_1", preview["preview_id"])
    queue.clear_preview.assert_not_called()
    queue.confirm_preview.assert_not_called()
    assert "预览已变化" in feishu.send_text.call_args.args[1]


def test_duplicate_confirmations_keep_one_queue_entry(material_agent):
    preview = material_agent[-1]
    redis = MagicMock()
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.get.side_effect = [json.dumps(preview), json.dumps({**preview, "submitted": True})]
    queue = MaterialTransferQueue(redis)
    assert queue.confirm_preview("ou_1", "oc_1", preview["preview_id"]) == preview["preview_id"]
    assert queue.confirm_preview("ou_1", "oc_1", preview["preview_id"]) == preview["preview_id"]
    pipe.lpush.assert_called_once()
    pipe.execute.assert_called_once()


@pytest.mark.parametrize("submitted", [False, True])
def test_cancel_never_deletes_submitted_task(material_agent, submitted):
    preview = {**material_agent[-1], "submitted": submitted}
    redis = MagicMock()
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = json.dumps(preview)
    assert MaterialTransferQueue(redis).cancel_preview("ou_1", "oc_1", preview["preview_id"]) is not submitted
    assert pipe.delete.call_count == int(not submitted)
    assert pipe.execute.call_count == int(not submitted)


def test_cancel_race_does_not_report_success(material_agent):
    preview = material_agent[-1]
    redis = MagicMock()
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = json.dumps(preview)
    pipe.execute.side_effect = WatchError("preview changed")
    with pytest.raises(WatchError):
        MaterialTransferQueue(redis).cancel_preview("ou_1", "oc_1", preview["preview_id"])
