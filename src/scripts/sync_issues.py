"""
Jira 问题批量同步脚本
按项目或 JQL 拉取问题列表并缓存到 Redis。

用法:
  # 同步 SMTAOITS 项目所有问题
  python sync_issues.py --project SMTAOITS

  # 同步指定 JQL
  python sync_issues.py --jql "project = SMTAOITS AND status = 开放"

  # 限制数量
  python sync_issues.py --project SMTAOITS --limit 100
"""

import argparse
import json
import logging
import sys

import redis as redis_lib

from src.config import BotConfig
from src.jira_client import JiraClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sync_issues")

REDIS_KEY_PREFIX = "jira:issue:"


def sync_issues(jql: str, limit: int = 1000, batch_size: int = 100):
    """按 JQL 查询并缓存问题到 Redis"""
    config = BotConfig.from_env()
    jira = JiraClient(config)
    redis_client = redis_lib.from_url(config.redis_url)
    total_synced = 0

    logger.info("JQL: %s", jql)
    logger.info("Limit: %d, Batch size: %d", limit, batch_size)

    # 先获取总数
    first = jira.jql(jql, fields="summary", limit=1)
    total = first.get("total", 0)
    logger.info("Total issues: %d\n", total)

    start = 0
    while start < min(total, limit):
        result = jira.jql(
            jql,
            fields="summary,status,assignee,priority,created,updated,description",
            limit=batch_size,
            start=start,
        )
        issues = result.get("issues", [])
        if not issues:
            break

        for issue in issues:
            key = issue.get("key", "")
            fields = issue.get("fields", {})
            data = {
                "key": key,
                "summary": fields.get("summary", ""),
                "status": fields.get("status", {}).get("name", ""),
                "status_category": fields.get("status", {}).get(
                    "statusCategory", {}
                ).get("name", ""),
                "priority": fields.get("priority", {}).get("name", ""),
                "assignee": fields.get("assignee", {}).get(
                    "displayName", ""
                ) if fields.get("assignee") else "",
                "reporter": fields.get("reporter", {}).get(
                    "displayName", ""
                ) if fields.get("reporter") else "",
                "created": fields.get("created", ""),
                "updated": fields.get("updated", ""),
                "description": fields.get("description", ""),
            }

            rkey = f"{REDIS_KEY_PREFIX}{key}"
            redis_client.set(rkey, json.dumps(data, ensure_ascii=False))
            total_synced += 1

        logger.info(
            "  Synced %d-%d / %d",
            start + 1, start + len(issues), min(total, limit),
        )
        start += batch_size

    # 保存项目的问题列表索引
    logger.info("\nSync complete! Total issues cached: %d", total_synced)
    return total_synced


def main():
    parser = argparse.ArgumentParser(description="同步 Jira 问题到 Redis 缓存")
    parser.add_argument("--project", help="项目 Key，如 SMTAOITS")
    parser.add_argument("--jql", help="自定义 JQL 查询")
    parser.add_argument("--limit", type=int, default=1000, help="最大同步数量")
    args = parser.parse_args()

    if args.jql:
        jql = args.jql
    elif args.project:
        jql = f"project = {args.project} ORDER BY updated DESC"
    else:
        logger.fatal("请指定 --project 或 --jql")
        sys.exit(1)

    sync_issues(jql, limit=args.limit)


if __name__ == "__main__":
    main()
