"""管理员核对 Jira 确认未创建后，恢复指定会话；默认只查看记录。"""

import argparse
import hashlib
import json
import logging
import re

from src.agent.session import CreateFlowManager
from src.config import BotConfig


def review_token(record: dict) -> str:
    return hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def recover(manager, open_id: str, chat_id: str, expected_token: str, reason: str) -> None:
    record = manager.get_submission(open_id, chat_id)
    if not record or review_token(record) != expected_token:
        raise ValueError("提交记录已变化或不存在，请重新查看并核对")
    if not reason.strip() or len(reason) > 500 or any(ord(char) < 32 for char in reason):
        raise ValueError("请填写 1～500 字的 Jira 核对依据，不要包含换行")
    manager.release_reviewed_submission(open_id, chat_id, record)
    logging.getLogger(__name__).warning(
        "Creation submission reviewed as not created: open_id=%s chat_id=%s token=%s reason=%s",
        open_id, chat_id, expected_token, reason,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--open-id", required=True)
    parser.add_argument("--chat-id", required=True)
    parser.add_argument("--confirmed-not-created", action="store_true", help="管理员已核对 Jira，确认未创建")
    parser.add_argument("--expected-token", default="")
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    if not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,64}", args.open_id) or not re.fullmatch(r"(?:oc|ou)_[A-Za-z0-9_-]{1,64}", args.chat_id):
        parser.error("用户或会话标识无效")
    manager = CreateFlowManager(BotConfig.from_env().redis_url)
    if args.confirmed_not_created:
        recover(manager, args.open_id, args.chat_id, args.expected_token, args.reason)
        print("已解除该次提交保护，草稿保留；用户确认修改后的预览后可继续创建。")
        return
    record = manager.get_submission(args.open_id, args.chat_id)
    print(json.dumps({"submission": record, "review_token": review_token(record) if record else None}, ensure_ascii=False))


if __name__ == "__main__":
    main()
