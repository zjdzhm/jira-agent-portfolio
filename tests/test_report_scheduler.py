from types import SimpleNamespace
from datetime import date
from unittest.mock import MagicMock

import pytest

from src.services.feishu_bot_main import ReportScheduler as LegacyReportScheduler
from src.services.feishu_worker import ReportScheduler as WorkerReportScheduler
from src.agent.session import CreateFlowManager
from tests.agent.test_create_flow import FakeRedis


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheduler_class",
    [WorkerReportScheduler, LegacyReportScheduler],
)
async def test_scheduler_starts_with_async_bound_reminder_job(scheduler_class):
    config = SimpleNamespace(
        redis_url="redis://localhost:6379/15",
        report_timezone="Asia/Shanghai",
        scheduler_sync_interval=3600,
        agent_config=SimpleNamespace(
            create_reminder_enabled=True,
            create_reminder_time="20:00",
        ),
    )
    report_config = MagicMock()
    report_config.list_enabled_reports.return_value = []
    scheduler = scheduler_class(
        config,
        MagicMock(),
        report_config,
        MagicMock(),
        create_flow_manager=MagicMock(),
        feishu_client=MagicMock(),
    )

    await scheduler.start()
    try:
        assert scheduler._scheduler.running is True
        assert scheduler._scheduler.get_job("create_reminder_scan") is not None
    finally:
        await scheduler.stop()


def reminder_scheduler(scheduler_class):
    scheduler = object.__new__(scheduler_class)
    scheduler._config = SimpleNamespace(agent_config=SimpleNamespace(create_reminder_enabled=True))
    scheduler._create_flow = CreateFlowManager("redis://localhost:6379/15", redis_client=FakeRedis())
    scheduler._feishu = MagicMock()
    scheduler._create_flow.start("ou_1", "oc_original", "TEST")
    return scheduler


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler_class", [WorkerReportScheduler, LegacyReportScheduler])
async def test_cancel_during_send_cannot_restore_future_reminders(scheduler_class):
    scheduler = reminder_scheduler(scheduler_class)
    manager = scheduler._create_flow
    scheduler._feishu.send_text.side_effect = lambda *args, **kwargs: manager.clear("ou_1", "oc_original")

    await scheduler._scan_unfinished_creations()

    assert manager.get("ou_1", "oc_original") is None
    assert manager.list_pending() == []
    manager._redis.delete(f"create_flow:scan_lock:{date.today().isoformat()}")
    await scheduler._scan_unfinished_creations()
    scheduler._feishu.send_text.assert_called_once()
    sent = scheduler._feishu.send_text.call_args
    assert sent.args[0] == "ou_1" and sent.kwargs == {"receive_id_type": "open_id"}
    assert "原对话发送 /新对话" in sent.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler_class", [WorkerReportScheduler, LegacyReportScheduler])
@pytest.mark.parametrize("operation", ["cancel", "complete"])
async def test_scan_rechecks_state_before_sending(scheduler_class, operation):
    scheduler = reminder_scheduler(scheduler_class)
    manager = scheduler._create_flow
    scanned = manager.list_pending()
    manager.list_pending = MagicMock(return_value=scanned)
    if operation == "cancel":
        manager.clear("ou_1", "oc_original")
    else:
        manager.complete("ou_1", "oc_original", "TEST-1")

    await scheduler._scan_unfinished_creations()

    scheduler._feishu.send_text.assert_not_called()
