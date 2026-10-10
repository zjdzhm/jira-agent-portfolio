"""
会话管理模块
将多轮对话历史存储在 Redis，key 为 agent:session:{open_id}:{chat_id}。
TTL 自动过期；历史最多保留 MAX_MESSAGES 条。

同时管理「未完成创建」状态：用户在 Agent 对话中发起创建 Jira 事项
但中途离开未完成时，记录 create_flow 状态，供每晚定时扫描提醒。
"""

import json
import logging
import time
from typing import Optional
from uuid import uuid4

import redis as redis_lib

logger = logging.getLogger(__name__)

# 每个会话最多保留的消息条数（含 assistant/tool 消息）
MAX_MESSAGES = 20

# 「未完成创建」状态常量
CREATE_FLOW_STATUS_IN_PROGRESS = "in_progress"
CREATE_FLOW_STATUS_CREATED = "created"

# 多个 worker 实例并发扫描时的互斥锁 TTL（秒）
_CREATE_FLOW_LOCK_TTL = 300


def _valid_tool_call(call: dict) -> bool:
    if not isinstance(call, dict) or call.get("type") != "function":
        return False
    function = call.get("function")
    return (
        isinstance(call.get("id"), str) and bool(call["id"])
        and isinstance(function, dict)
        and isinstance(function.get("name"), str) and bool(function["name"])
        and isinstance(function.get("arguments"), str)
    )


def _tool_exchange(history: list[dict], index: int) -> list[dict]:
    """只有所有调用都具备对应结果，才能作为一组交给模型。"""
    message = history[index]
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls or not all(map(_valid_tool_call, calls)):
        return []
    identifiers = {call["id"] for call in calls}
    replies = history[index + 1:index + 1 + len(calls)]
    if len(identifiers) != len(calls) or len(replies) != len(calls):
        return []
    if any(not isinstance(reply, dict) or reply.get("role") != "tool"
           or not isinstance(reply.get("content"), str) or not reply["content"].strip()
           or not isinstance(reply.get("tool_call_id"), str)
           or reply.get("tool_call_id") not in identifiers for reply in replies):
        return []
    if {reply["tool_call_id"] for reply in replies} != identifiers:
        return []
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        return []
    return [{"role": "assistant", "content": content, "tool_calls": calls}, *[
        {"role": "tool", "tool_call_id": reply["tool_call_id"], "content": reply["content"]}
        for reply in replies
    ]]


def prepare_history(history: list[dict], limit: int = MAX_MESSAGES) -> list[dict]:
    """按完整工具组裁剪历史，保留真实元数据、执行结果和错误。"""
    groups = []
    if not isinstance(history, list):
        return []
    for index, message in enumerate(history):
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if role == "assistant" and message.get("tool_calls"):
            group = _tool_exchange(history, index)
        elif role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            group = [{"role": role, "content": content}]
        else:
            continue
        if group:
            groups.append(group)
    kept, count = [], 0
    for group in reversed(groups):
        if count + len(group) > limit:
            break
        kept.append(group)
        count += len(group)
    return [message for group in reversed(kept) for message in group]


class SessionManager:
    """Redis 会话管理器"""

    def __init__(
        self,
        redis_url: str,
        ttl: int = 604800,  # 默认 7 天
        redis_client: Optional[redis_lib.Redis] = None,
    ):
        self._redis_url = redis_url
        self._ttl = ttl
        self._redis = redis_client

    def _client(self) -> redis_lib.Redis:
        if self._redis is None:
            self._redis = redis_lib.from_url(self._redis_url)
        return self._redis

    def _key(self, open_id: str, chat_id: str) -> str:
        return f"agent:session:{open_id}:{chat_id}"

    def get_history(self, open_id: str, chat_id: str) -> list[dict]:
        """读取会话历史（消息 dict 列表），无会话时返回 []"""
        try:
            raw = self._client().get(self._key(open_id, chat_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning(
                "Redis get history failed (%s:%s): %s", open_id, chat_id, e,
            )
        return []

    def add_message(self, open_id: str, chat_id: str, message: dict):
        """追加一条消息并刷新 TTL，超长时裁剪最早消息"""
        history = self.get_history(open_id, chat_id)
        history.append(message)
        self.replace_history(open_id, chat_id, history)

    def replace_history(self, open_id: str, chat_id: str, messages: list[dict]):
        """整体替换会话历史并刷新 TTL"""
        try:
            self._client().setex(
                self._key(open_id, chat_id),
                self._ttl,
                json.dumps(prepare_history(messages), ensure_ascii=False),
            )
        except Exception as e:
            logger.warning(
                "Redis save history failed (%s:%s): %s", open_id, chat_id, e,
            )

    def clear_session(self, open_id: str, chat_id: str):
        """删除会话"""
        try:
            self._client().delete(self._key(open_id, chat_id))
        except Exception as e:
            logger.warning(
                "Redis clear session failed (%s:%s): %s", open_id, chat_id, e,
            )


class CreateFlowManager:
    """未完成创建状态管理器

    Redis key: create_flow:{open_id}:{chat_id}
    Value: JSON {
        "open_id": str,
        "chat_id": str,
        "project_key": str,     # 用户选择的项目（可空）
        "status": "in_progress" | "created",
        "started_at": int,      # 进入创建流程的时间戳（秒）
        "reminded_date": str,   # 最近一次提醒日期（YYYY-MM-DD，空表示未提醒过）
        "attachment_candidates": dict,  # 当前批次的附件引用到原始数据的映射
    }

    语义：
    - start()       进入创建流程（get_create_metadata 被调用）时标记，并清除旧提醒标记
    - complete()    创建成功时标记为 created
    - clear()       用户放弃 / 新对话时清除
    - list_pending() 扫描所有未完成的创建（status=in_progress）
    - mark_reminded() 记录已提醒日期（实现"同一天 / 已提醒过不重复骚扰"）
    """

    def __init__(
        self,
        redis_url: str,
        ttl: int = 604800,  # 与会话 TTL 一致，默认 7 天
        redis_client: Optional[redis_lib.Redis] = None,
    ):
        self._redis_url = redis_url
        self._ttl = ttl
        self._redis = redis_client

    def _client(self) -> redis_lib.Redis:
        if self._redis is None:
            self._redis = redis_lib.from_url(self._redis_url)
        return self._redis

    @staticmethod
    def _key(open_id: str, chat_id: str) -> str:
        return f"create_flow:{open_id}:{chat_id}"

    # ── 状态读写 ──

    def start(self, open_id: str, chat_id: str, project_key: str = ""):
        """标记该会话进入创建流程。

        重新进入（用户继续补充后再次发起创建）时清除提醒标记，
        使"只提醒一次，直到有新进展"的语义成立。
        """
        try:
            record = self._load(open_id, chat_id)
            record.update({
                "open_id": open_id,
                "chat_id": chat_id,
                "project_key": project_key or record.get("project_key", ""),
                "status": CREATE_FLOW_STATUS_IN_PROGRESS,
                "started_at": int(time.time()),
            })
            # 用户有新进展后，本次若重新进入创建流程，允许再次提醒
            record.pop("reminded_date", None)
            self._save(open_id, chat_id, record)
            logger.info(
                "CreateFlow start: %s in %s (project=%s)", open_id, chat_id, project_key,
            )
        except Exception as e:
            logger.warning("CreateFlow start failed (%s:%s): %s", open_id, chat_id, e)

    def complete(self, open_id: str, chat_id: str, issue_key: str = "") -> bool:
        """标记该会话对应的创建流程已完成。"""
        try:
            record = self._load(open_id, chat_id)
            record.pop("attachment_candidates", None)
            record.update({
                "open_id": open_id,
                "chat_id": chat_id,
                "status": CREATE_FLOW_STATUS_CREATED,
                "created_at": int(time.time()),
                "issue_key": issue_key,
            })
            self._save(open_id, chat_id, record)
            logger.info(
                "CreateFlow complete: %s in %s (issue=%s)", open_id, chat_id, issue_key,
            )
            return True
        except Exception as e:
            logger.warning("CreateFlow complete failed (%s:%s): %s", open_id, chat_id, e)
            return False

    def begin_submission(self, open_id: str, chat_id: str, project_key: str, summary: str) -> bool:
        """先持久化再提交；不确定的请求不能因换参数、清对话或重启而被重发。"""
        if not open_id or not chat_id:
            raise ValueError("缺少建单会话标识")
        record = {"project_key": project_key, "summary": summary[:500], "started_at": int(time.time()),
                  "submission_id": uuid4().hex}
        return bool(self._client().set(
            f"create_submission:{open_id}:{chat_id}", json.dumps(record, ensure_ascii=False), nx=True,
        ))

    def get_submission(self, open_id: str, chat_id: str) -> Optional[dict]:
        """提交记录独立于草稿；无结果的记录须核对 Jira 后处理，不自动过期。"""
        raw = self._client().get(f"create_submission:{open_id}:{chat_id}")
        return json.loads(raw) if raw else None

    def finish_submission(self, open_id: str, chat_id: str):
        """仅在确认成功或明确拒绝后释放当前会话的提交保护。"""
        self._client().delete(f"create_submission:{open_id}:{chat_id}")

    def release_reviewed_submission(self, open_id: str, chat_id: str, expected: dict):
        """仅供管理员核对后恢复；不能让旧核对结果解除新的提交保护。"""
        if not expected:
            raise ValueError("缺少待核对提交记录")
        key = f"create_submission:{open_id}:{chat_id}"
        with self._client().pipeline() as pipe:
            pipe.watch(key)
            raw = pipe.get(key)
            if not raw or json.loads(raw) != expected:
                raise ValueError("提交记录已变化，请重新核对")
            pipe.multi()
            pipe.delete(key)
            pipe.execute()

    def get(self, open_id: str, chat_id: str) -> Optional[dict]:
        """读取某会话的创建流程状态，无则返回 None"""
        try:
            return self._load(open_id, chat_id) or None
        except Exception as e:
            logger.warning(
                "CreateFlow get failed (%s:%s): %s", open_id, chat_id, e,
            )
        return None

    def _load(self, open_id: str, chat_id: str) -> dict:
        """严格读取状态，避免把存储故障误当作没有候选附件。"""
        raw = self._client().get(self._key(open_id, chat_id))
        return json.loads(raw) if raw else {}

    @staticmethod
    def _attachment_manifest(candidates: dict) -> list[dict]:
        """只向模型提供引用和展示名，原始文件标识留在服务端。"""
        return [{
            "ref": ref,
            "filename": str(attachment.get("filename") or (
                f"图片{index}" if attachment.get("type") == "image" else f"附件{index}"
            ))[:300],
        } for index, (ref, attachment) in enumerate(candidates.items(), 1)]

    def save_attachment_candidates(
        self, open_id: str, chat_id: str, attachments: list[dict],
    ) -> list[dict]:
        """替换本会话候选批次，不因单纯读取群消息启动建单提醒。"""
        if not open_id or not chat_id:
            raise ValueError("无法识别当前附件会话")
        record = self._load(open_id, chat_id)
        batch = uuid4().hex
        candidates = {
            f"{batch}:{index}": attachment
            for index, attachment in enumerate(attachments, 1)
        }
        record.update({
            "open_id": open_id, "chat_id": chat_id,
            "attachment_candidates": candidates,
        })
        self._save(open_id, chat_id, record)
        return self._attachment_manifest(candidates)

    def get_attachment_manifest(self, open_id: str, chat_id: str) -> list[dict]:
        """恢复跨轮预览所需的附件清单，不依赖模型对工具历史的记忆。"""
        candidates = self._load(open_id, chat_id).get("attachment_candidates", {})
        return self._attachment_manifest(candidates)

    def resolve_attachment_refs(
        self, open_id: str, chat_id: str, attachments: Optional[list],
    ) -> list[dict]:
        """按当前用户、会话和批次解析选择；失效引用不能静默变成无附件。"""
        if not open_id or not chat_id:
            raise ValueError("无法识别当前附件会话")
        candidates = self._load(open_id, chat_id).get("attachment_candidates", {})
        if attachments is None:
            if candidates:
                raise ValueError("请按已确认的附件清单传入 ref；用户明确不要附件时传 []")
            return []
        if not isinstance(attachments, list):
            raise ValueError("附件选择必须是 ref 列表")
        selected = {}
        for item in attachments:
            if not isinstance(item, dict) or set(item) != {"ref"}:
                raise ValueError("附件只能传入候选清单中的 ref，不能填写文件标识或文件名")
            ref = item["ref"]
            if not isinstance(ref, str) or len(ref) > 64 or ref not in candidates:
                raise ValueError("附件引用已失效或不属于当前会话，请重新读取群消息并预览确认")
            selected[ref] = candidates[ref]
        return list(selected.values())

    def clear(self, open_id: str, chat_id: str) -> bool:
        """清除创建流程状态（用户放弃 / 新对话）"""
        try:
            self._client().delete(self._key(open_id, chat_id))
            return True
        except Exception as e:
            logger.warning(
                "CreateFlow clear failed (%s:%s): %s", open_id, chat_id, e,
            )
            return False

    def _save(self, open_id: str, chat_id: str, record: dict):
        self._client().setex(
            self._key(open_id, chat_id),
            self._ttl,
            json.dumps(record, ensure_ascii=False),
        )

    # ── 扫描：给每晚定时任务用 ──

    def list_pending(self) -> list[dict]:
        """扫描所有仍是「创建中」的会话，返回 record 列表（含 open_id/chat_id）"""
        records = []
        try:
            client = self._client()
            for key in client.scan_iter(match="create_flow:*", count=500):
                try:
                    raw = client.get(key)
                    if not raw:
                        continue
                    rec = json.loads(raw)
                    if rec.get("status") == CREATE_FLOW_STATUS_IN_PROGRESS:
                        rec.setdefault("open_id", "")
                        rec.setdefault("chat_id", "")
                        records.append(rec)
                except Exception as e:
                    logger.debug("CreateFlow scan skip %s: %s", key, e)
        except Exception as e:
            logger.warning("CreateFlow list_pending failed: %s", e)
        return records

    def mark_reminded(self, record: dict, date_str: str) -> bool:
        """仅更新仍有效的创建记录，不恢复已取消草稿或延长其存活时间。"""
        try:
            open_id = record.get("open_id", "")
            chat_id = record.get("chat_id", "")
            if not open_id or not chat_id:
                return False
            key = self._key(open_id, chat_id)
            with self._client().pipeline() as pipe:
                pipe.watch(key)
                raw = pipe.get(key)
                current = json.loads(raw) if raw else {}
                if (current.get("status") != CREATE_FLOW_STATUS_IN_PROGRESS
                        or current.get("started_at") != record.get("started_at")):
                    return False
                current["reminded_date"] = date_str
                pipe.multi()
                pipe.set(key, json.dumps(current, ensure_ascii=False), xx=True, keepttl=True)
                return bool(pipe.execute()[0])
        except redis_lib.WatchError:
            return False
        except Exception as e:
            logger.warning("CreateFlow mark_reminded failed: %s", e)
            return False

    # ── 并发防护：多个 worker 避免重复提醒 ──

    def acquire_scan_lock(self, date_str: str) -> bool:
        """获取每日扫描互斥锁（SET NX + 短 TTL），避免多 worker 重复提醒。

        返回 True 表示本实例获得扫描权。
        """
        try:
            ok = self._client().set(
                f"create_flow:scan_lock:{date_str}", "1",
                nx=True, ex=_CREATE_FLOW_LOCK_TTL,
            )
            return bool(ok)
        except Exception as e:
            logger.warning("CreateFlow acquire_scan_lock failed: %s", e)
            # 异常时放行扫描，保证功能可用
            return True
