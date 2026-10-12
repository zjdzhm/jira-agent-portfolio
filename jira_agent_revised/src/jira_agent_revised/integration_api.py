"""Private HTTP API for the verified historical Jira search workflow.

Run as a separate process from either Web UI. No Jira writes are exposed here.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import secrets
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import AliasChoices, BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .knowledge_retention import KnowledgeRetention


logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reset_timezone(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == 'Asia/Shanghai':
            # Slim images may not include the operating system tzdata package.
            return timezone(timedelta(hours=8), name='Asia/Shanghai')
        raise ValueError(f'Unknown knowledge reset timezone: {name}') from None


def _next_weekly_reset(now: datetime, *, weekday: int, hour: int,
                       minute: int, reset_timezone) -> datetime:
    local_now = now.astimezone(reset_timezone)
    candidate = datetime.combine(
        local_now.date(), datetime_time(hour=hour, minute=minute),
        tzinfo=reset_timezone,
    ) + timedelta(days=(weekday - local_now.weekday()) % 7)
    if candidate <= local_now:
        candidate += timedelta(days=7)
    return candidate.astimezone(timezone.utc)


class QueryJobRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=120, pattern=r'^[A-Za-z0-9._:-]+$')
    query: str = Field(min_length=1, max_length=4000)
    source_search_id: str | None = Field(default=None, max_length=80)


class IntegrationApiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8',
                                      extra='ignore')
    jira_revised_api_key: str = Field(
        default='',
        validation_alias=AliasChoices(
            'JIRA_REVISED_API_KEY',
            'HISTORICAL_SEARCH_API_KEY',
        ),
    )
    jira_revised_runtime_dir: Path = Path('./runtime')
    jira_revised_knowledge_reset_enabled: bool = True
    jira_revised_knowledge_reset_weekday: int = Field(default=6, ge=0, le=6)
    jira_revised_knowledge_reset_hour: int = Field(default=3, ge=0, le=23)
    jira_revised_knowledge_reset_minute: int = Field(default=0, ge=0, le=59)
    jira_revised_knowledge_reset_timezone: str = 'Asia/Shanghai'
    jira_revised_knowledge_reset_retry_seconds: int = Field(default=600, ge=60)
    jira_revised_knowledge_reset_grace_seconds: int = Field(default=3600, ge=0)


class IntegrationJobs:
    """One local durable queue and one Agent worker, avoiding concurrent SQLite use."""

    def __init__(
        self,
        db_path: Path,
        runner: Any | None = None,
        *,
        knowledge_reset_enabled: bool = True,
        knowledge_reset_weekday: int = 6,
        knowledge_reset_hour: int = 3,
        knowledge_reset_minute: int = 0,
        knowledge_reset_timezone: str = 'Asia/Shanghai',
        knowledge_reset_retry_seconds: int = 600,
        knowledge_reset_grace_seconds: int = 3600,
    ) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jira-verified')
        self.memory_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jira-memory')
        self.runner = runner
        self.retention = KnowledgeRetention(db_path.parent / 'knowledge')
        self.knowledge_reset_enabled = knowledge_reset_enabled
        self.knowledge_reset_weekday = knowledge_reset_weekday
        self.knowledge_reset_hour = knowledge_reset_hour
        self.knowledge_reset_minute = knowledge_reset_minute
        self.knowledge_reset_timezone = _reset_timezone(knowledge_reset_timezone)
        self.knowledge_reset_retry_seconds = knowledge_reset_retry_seconds
        self.knowledge_reset_grace_seconds = knowledge_reset_grace_seconds
        self.memory_threads: dict[str, str] = {}
        self.maintenance_stop = threading.Event()
        self.maintenance_thread: threading.Thread | None = None
        with self.lock:
            self.connection.execute(
                '''CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    source_search_id TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    result_json TEXT,
                    error_code TEXT
                )'''
            )
            # A process restart must be visible as failure, never an endless wait.
            self.connection.execute(
                "UPDATE jobs SET status='failed', error_code='service_restarted', "
                "updated_at=? WHERE status IN ('queued', 'running')",
                (_now(),),
            )
            self.connection.commit()

    def _runner(self) -> Any:
        if self.runner is None:
            from .agent import JiraAgentApp

            self.runner = JiraAgentApp()
        return self.runner

    def warmup(self) -> None:
        """Load the model and vector index before the API accepts work."""
        logger.info('Warming Jira revised service')
        runner = self._runner()
        runner_settings = getattr(runner, 'settings', None)
        if runner_settings and runner_settings.knowledge_dir.resolve() != self.retention.root:
            raise RuntimeError('RUNTIME_DIR and JIRA_REVISED_RUNTIME_DIR must match')
        source_count = getattr(getattr(runner, 'repository', None), 'source_count', None)
        logger.info(
            'Jira revised service warmup completed%s',
            f' for {source_count} issues' if source_count is not None else '',
        )

    def start_maintenance(self) -> None:
        if not self.knowledge_reset_enabled:
            logger.info('Weekly knowledge reset is disabled')
            return
        self.maintenance_thread = threading.Thread(
            target=self._maintenance_loop, name='jira-weekly-knowledge-reset', daemon=True,
        )
        self.maintenance_thread.start()

    def _maintenance_loop(self) -> None:
        next_reset = _next_weekly_reset(
            datetime.now(timezone.utc),
            weekday=self.knowledge_reset_weekday,
            hour=self.knowledge_reset_hour,
            minute=self.knowledge_reset_minute,
            reset_timezone=self.knowledge_reset_timezone,
        )
        while True:
            delay = max(0.0, (next_reset - datetime.now(timezone.utc)).total_seconds())
            logger.info('Next weekly knowledge reset is scheduled for %s', next_reset.isoformat())
            if self.maintenance_stop.wait(delay):
                return
            if self.clear_knowledge_if_idle() is None:
                next_reset = datetime.now(timezone.utc) + timedelta(
                    seconds=self.knowledge_reset_retry_seconds
                )
                continue
            next_reset = _next_weekly_reset(
                datetime.now(timezone.utc),
                weekday=self.knowledge_reset_weekday,
                hour=self.knowledge_reset_hour,
                minute=self.knowledge_reset_minute,
                reset_timezone=self.knowledge_reset_timezone,
            )

    def clear_knowledge_if_idle(self) -> int | None:
        """Clear all thread knowledge only when delivery and memory are idle."""
        try:
            with self.lock:
                active = self.connection.execute(
                    "SELECT 1 FROM jobs WHERE status IN ('queued', 'running') LIMIT 1"
                ).fetchone()
                cutoff = datetime.now(timezone.utc) - timedelta(
                    seconds=self.knowledge_reset_grace_seconds
                )
                recent = self.connection.execute(
                    "SELECT 1 FROM jobs WHERE status='completed' AND updated_at >= ? LIMIT 1",
                    (cutoff.isoformat(),),
                ).fetchone()
                if active or self.memory_threads or recent:
                    logger.info(
                        'Weekly knowledge reset postponed: active, memory, or recent delivery exists'
                    )
                    return None
                detached = self.retention.detach_all_threads()
            # The live path has already become an empty directory. Counting
            # and deleting the detached old tree must not hold the job lock.
            removed_files = (
                self.retention.detached_file_count(detached) if detached else 0
            )
            self.retention.cleanup_detached()
            logger.info('Weekly knowledge reset cleared %d files', removed_files)
            return removed_files
        except Exception:
            logger.exception('Weekly knowledge reset failed; existing knowledge is preserved')
            return None

    def create(self, body: QueryJobRequest) -> str:
        job_id = uuid4().hex
        now = _now()
        with self.lock:
            self.connection.execute(
                'INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (job_id, body.thread_id, body.query, body.source_search_id,
                 'queued', now, now, None, None),
            )
            self.connection.commit()
        self.executor.submit(self._process, job_id, body)
        return job_id

    def _set(self, job_id: str, status: str, *, result: dict | None = None,
             error_code: str | None = None) -> None:
        with self.lock:
            self.connection.execute(
                'UPDATE jobs SET status=?, updated_at=?, result_json=?, error_code=? '
                'WHERE job_id=?',
                (status, _now(), json.dumps(result, ensure_ascii=False) if result else None,
                 error_code, job_id),
            )
            self.connection.commit()

    def _process(self, job_id: str, body: QueryJobRequest) -> None:
        self._set(job_id, 'running')
        try:
            runner = self._runner()
            if body.source_search_id and runner.knowledge_store.load_search(
                body.thread_id, body.source_search_id
            ) is None:
                self._set(job_id, 'failed', error_code='source_search_expired')
                return
            answer, record = runner.run_verified_query(
                body.query,
                thread_id=body.thread_id,
                source_search_id=body.source_search_id,
            )
            with self.lock:
                self.memory_threads[job_id] = body.thread_id
            self._set(
                job_id,
                'completed',
                result={
                    'answer': answer,
                    'search_id': record.search_id,
                    'source_search_id': record.source_search_id,
                    'statistics': record.stats.model_dump(mode='json'),
                },
            )
            # The answer and CSV become available immediately. Long-term memory
            # is deliberately post-processing and must never delay delivery.
            try:
                future = self.memory_executor.submit(
                    self._persist_memory,
                    job_id,
                    runner,
                    record,
                    answer,
                )
                future.add_done_callback(lambda _future: self._finish_memory(job_id))
            except Exception:
                # Scheduling memory is also best-effort after delivery is ready.
                logger.exception('Verified Jira job %s memory scheduling failed', job_id)
                self._finish_memory(job_id)
        except Exception as exc:
            # Do not expose model credentials, request headers, or raw tracebacks.
            logger.exception('Verified Jira job %s failed', job_id)
            self._set(job_id, 'failed', error_code=type(exc).__name__)
            self._finish_memory(job_id)

    def _finish_memory(self, job_id: str) -> None:
        with self.lock:
            self.memory_threads.pop(job_id, None)

    @staticmethod
    def _persist_memory(job_id: str, runner: Any, record: Any, answer: str) -> None:
        persist = getattr(runner, 'persist_verified_memory', None)
        if not callable(persist):
            logger.warning('Verified Jira job %s runner has no memory persistence hook', job_id)
            return
        try:
            path = persist(record=record, final_answer=answer)
            logger.info('Verified Jira job %s memory persisted at %s', job_id, path)
        except Exception:
            # Search delivery has already completed; memory failure is isolated.
            logger.exception('Verified Jira job %s memory persistence failed', job_id)

    def get(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.connection.execute(
                'SELECT * FROM jobs WHERE job_id=?', (job_id,)
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        result = json.loads(row['result_json']) if row['result_json'] else None
        return {
            'job_id': row['job_id'],
            'thread_id': row['thread_id'],
            'status': row['status'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'result': result,
            'error_code': row['error_code'],
        }

    def _load_record(self, job_id: str) -> Any:
        with self.lock:
            job = self.get(job_id)
            if job['status'] != 'completed':
                raise ValueError('job_not_completed')
            record = self._runner().knowledge_store.load_search(
                job['thread_id'], job['result']['search_id']
            )
        if record is None:
            raise KeyError('search_not_found')
        return record

    def rows(self, job_id: str, *, reviewed: bool = False) -> list[dict[str, Any]]:
        record = self._load_record(job_id)
        runner = self._runner()
        refs = (
            record.reviewed_candidates or record.candidates
            if reviewed else record.candidates
        )
        rows = []
        for ref in refs:
            issue = runner.repository.issue_for_key(ref.issue_key)
            basic = issue.get('basicDetails') if isinstance(issue.get('basicDetails'), dict) else {}
            personnel = issue.get('personnel') if isinstance(issue.get('personnel'), dict) else {}
            tracking = issue.get('timeTracking') if isinstance(issue.get('timeTracking'), dict) else {}
            rows.append(
                {
                    # Business values come from the original Jira snapshot. The
                    # SearchRecord contributes only the Judge reason requested
                    # for export; rank/label/score/evidence remain internal.
                    'issue_key': issue.get('issueKey') or ref.issue_key,
                    'summary': basic.get('summary'),
                    'issue_type': basic.get('issueType'),
                    'status': basic.get('status'),
                    'priority': basic.get('priority'),
                    'resolution': basic.get('resolution'),
                    'products': basic.get('products'),
                    'labels': basic.get('labels'),
                    'fix_versions': basic.get('fixVersions'),
                    'test_site': basic.get('testSite'),
                    'device_model': basic.get('deviceModel'),
                    'assignee': personnel.get('assignee'),
                    'reporter': personnel.get('reporter'),
                    'creator': personnel.get('creator'),
                    'created': tracking.get('created'),
                    'updated': tracking.get('updated'),
                    'last_viewed': tracking.get('lastViewed'),
                    'description': issue.get('description'),
                    'comments': issue.get('comments'),
                    'reason': ref.strict_reason,
                }
            )
        return rows

    def close(self) -> None:
        self.maintenance_stop.set()
        if self.maintenance_thread is not None:
            self.maintenance_thread.join()
        self.executor.shutdown(wait=True)
        self.memory_executor.shutdown(wait=True)
        with self.lock:
            if self.runner is not None:
                close = getattr(self.runner, 'close', None)
                if callable(close):
                    close()
            self.connection.close()


def _csv_cell(value: Any) -> str:
    if value is None:
        text = ''
    elif isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    # Protect users opening the export in Excel or a similar spreadsheet app.
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def create_app(*, api_key: str | None = None,
               jobs: IntegrationJobs | None = None) -> FastAPI:
    settings = IntegrationApiSettings()
    key = api_key if api_key is not None else settings.jira_revised_api_key
    if len(key) < 16:
        raise RuntimeError('JIRA_REVISED_API_KEY must contain at least 16 characters')
    owned_jobs = jobs is None
    if jobs is None:
        jobs = IntegrationJobs(
            settings.jira_revised_runtime_dir / 'integration_jobs.sqlite3',
            knowledge_reset_enabled=settings.jira_revised_knowledge_reset_enabled,
            knowledge_reset_weekday=settings.jira_revised_knowledge_reset_weekday,
            knowledge_reset_hour=settings.jira_revised_knowledge_reset_hour,
            knowledge_reset_minute=settings.jira_revised_knowledge_reset_minute,
            knowledge_reset_timezone=settings.jira_revised_knowledge_reset_timezone,
            knowledge_reset_retry_seconds=(
                settings.jira_revised_knowledge_reset_retry_seconds
            ),
            knowledge_reset_grace_seconds=(
                settings.jira_revised_knowledge_reset_grace_seconds
            ),
        )

    app = FastAPI(title='Jira Revised Private Integration API', docs_url=None,
                  redoc_url=None, openapi_url=None)
    warmup_future: Future | None = None

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if not x_api_key or not secrets.compare_digest(x_api_key, key):
            raise HTTPException(status_code=401, detail='unauthorized')

    @app.get('/health')
    def health() -> dict[str, str]:
        if warmup_future is not None and warmup_future.done() and warmup_future.exception():
            raise HTTPException(status_code=503, detail='initialization_failed')
        return {'status': 'ok'}

    @app.get('/ready')
    def ready() -> dict[str, str]:
        health()
        if owned_jobs and (warmup_future is None or not warmup_future.done()):
            raise HTTPException(status_code=503, detail='warming_up')
        return {'status': 'ready'}

    @app.post('/api/v1/query-jobs', status_code=202,
              dependencies=[Depends(require_key), Depends(ready)])
    def create_query_job(body: QueryJobRequest) -> dict[str, str]:
        job_id = jobs.create(body)
        return {'job_id': job_id, 'status': 'queued'}

    @app.get('/api/v1/query-jobs/{job_id}', dependencies=[Depends(require_key)])
    def get_query_job(job_id: str) -> dict[str, Any]:
        try:
            return jobs.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail='job_not_found') from None

    def completed_rows(job_id: str, reviewed: bool = False) -> list[dict[str, Any]]:
        try:
            return jobs.rows(job_id, reviewed=reviewed)
        except ValueError:
            raise HTTPException(status_code=409, detail='job_not_completed') from None
        except KeyError:
            raise HTTPException(status_code=404, detail='job_or_search_not_found') from None

    @app.get('/api/v1/query-jobs/{job_id}/issues', dependencies=[Depends(require_key), Depends(ready)])
    def get_issues(job_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(status_code=422, detail='invalid_pagination')
        rows = completed_rows(job_id)
        return {'total': len(rows), 'offset': offset, 'limit': limit,
                'items': rows[offset:offset + limit]}

    @app.get('/api/v1/query-jobs/{job_id}/reviewed', dependencies=[Depends(require_key), Depends(ready)])
    def get_reviewed(job_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(status_code=422, detail='invalid_pagination')
        rows = completed_rows(job_id, reviewed=True)
        return {'total': len(rows), 'offset': offset, 'limit': limit,
                'items': rows[offset:offset + limit]}

    @app.get('/api/v1/query-jobs/{job_id}/export.csv',
             dependencies=[Depends(require_key), Depends(ready)])
    def export_csv(job_id: str) -> Response:
        rows = completed_rows(job_id)
        columns = (
            'issue_key', 'summary', 'issue_type', 'status', 'priority',
            'resolution', 'products', 'labels', 'fix_versions', 'test_site',
            'device_model', 'assignee', 'reporter', 'creator', 'created',
            'updated', 'last_viewed', 'description', 'comments', 'reason',
        )
        output = io.StringIO(newline='')
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows({key: _csv_cell(row.get(key)) for key in columns}
                         for row in rows)
        return Response(content='\ufeff' + output.getvalue(), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition':
                                 f'attachment; filename="jira-{job_id}.csv"'})

    if owned_jobs:
        def initialize() -> None:
            try:
                jobs.warmup()
            except Exception:
                logger.exception('Historical search initialization failed')
                raise

        @app.on_event('startup')
        def startup() -> None:
            nonlocal warmup_future
            warmup_future = jobs.executor.submit(initialize)
            jobs.start_maintenance()

        @app.on_event('shutdown')
        def shutdown() -> None:
            jobs.close()

    return app
