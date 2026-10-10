import hashlib
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from jira_agent_revised.integration_api import IntegrationJobs, _next_weekly_reset
from jira_agent_revised.knowledge_retention import KnowledgeRetention


def _search(root, search_id='search-one', *, thread='chat-one'):
    directory = root / 'threads' / thread / 'queries' / 'topic' / search_id
    directory.mkdir(parents=True)
    for name in ('search.json', 'memory.json'):
        (directory / name).write_text('{"saved": true}', encoding='utf-8')
    return directory


def _insert_job(jobs, *, job_id='job-one', status='completed', updated_at='2000'):
    jobs.connection.execute(
        'INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (job_id, 'chat-one', 'query', None, status, '2000', updated_at, '{}', None),
    )
    jobs.connection.commit()


def test_weekly_reset_clears_all_thread_knowledge_only(tmp_path):
    root = tmp_path / 'knowledge'
    _search(root, 'one')
    _search(root, 'two', thread='chat-two')
    untouched = [
        tmp_path / 'embedding_cache' / 'entry',
        tmp_path / 'vector_index' / 'index.json',
        tmp_path / 'agent_checkpoints.sqlite',
    ]
    for path in untouched:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'keep' * 100)
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in untouched}

    assert KnowledgeRetention(root).clear_all_threads() == 4

    assert (root / 'threads').is_dir()
    assert not any((root / 'threads').iterdir())
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in untouched} == before


def test_empty_reset_creates_threads_directory(tmp_path):
    root = tmp_path / 'knowledge'
    assert KnowledgeRetention(root).clear_all_threads() == 0
    assert (root / 'threads').is_dir()


def test_symlink_directory_is_not_traversed(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    protected_file = outside / 'important.json'
    protected_file.write_text('must remain', encoding='utf-8')
    root = tmp_path / 'knowledge'
    root.mkdir()
    try:
        (root / 'threads').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Creating symlinks requires Windows developer mode or privileges')

    with pytest.raises(ValueError):
        KnowledgeRetention(root).clear_all_threads()
    assert protected_file.read_text(encoding='utf-8') == 'must remain'


def test_cleanup_preserves_sqlite_jobs_and_database_bytes(tmp_path):
    search = _search(tmp_path / 'knowledge')
    jobs = IntegrationJobs(tmp_path / 'jobs.sqlite3', runner=object())
    try:
        _insert_job(jobs)
        before = (tmp_path / 'jobs.sqlite3').read_bytes()

        assert jobs.clear_knowledge_if_idle() == 2

        assert not search.exists()
        assert jobs.get('job-one')['status'] == 'completed'
        assert (tmp_path / 'jobs.sqlite3').read_bytes() == before
    finally:
        jobs.close()


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_active_jobs_postpone_weekly_reset(tmp_path, status):
    search = _search(tmp_path / 'knowledge')
    jobs = IntegrationJobs(tmp_path / 'jobs.sqlite3', runner=object())
    try:
        _insert_job(jobs, status=status)
        assert jobs.clear_knowledge_if_idle() is None
        assert search.exists()
    finally:
        jobs.close()


def test_recent_completed_job_is_protected_for_delivery_grace(tmp_path):
    search = _search(tmp_path / 'knowledge')
    jobs = IntegrationJobs(tmp_path / 'jobs.sqlite3', runner=object())
    try:
        _insert_job(jobs, updated_at=datetime.now(timezone.utc).isoformat())
        assert jobs.clear_knowledge_if_idle() is None
        assert search.exists()
    finally:
        jobs.close()


def test_next_weekly_reset_uses_shanghai_wall_clock():
    shanghai = ZoneInfo('Asia/Shanghai')
    before = datetime(2026, 10, 10, 18, 0, tzinfo=timezone.utc)
    after = datetime(2026, 10, 10, 20, 0, tzinfo=timezone.utc)

    assert _next_weekly_reset(
        before, weekday=6, hour=3, minute=0, reset_timezone=shanghai
    ) == datetime(2026, 10, 10, 19, 0, tzinfo=timezone.utc)
    assert _next_weekly_reset(
        after, weekday=6, hour=3, minute=0, reset_timezone=shanghai
    ) == datetime(2026, 10, 17, 19, 0, tzinfo=timezone.utc)
