"""
同步 Jira "城市-客户" 组合值到 Redis
从 Jira 字段配置 (createmeta) 中直接获取 customfield_10703 （测试现场）的所有选项值，
无需扫描大量 Issue。

用法:
  python sync_sites.py --project SMTAOITS
"""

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
logger = logging.getLogger("sync_sites")

REDIS_SITE_CANDIDATE_PREFIX = "site_candidate:"


def sync_sites(project: str = "SMTAOITS"):
    """从 Jira 字段 getCreateMeta 获取城市-客户选项"""
    config = BotConfig.from_env()
    jira = JiraClient(config)
    redis_client = redis_lib.from_url(config.redis_url)

    logger.info("Fetching field options for project %s ...", project)

    # 获取字段选项（取第一个 issue type 的字段配置即可）
    types = jira.client.issue_createmeta_issuetypes(project=project)
    first_type_id = types.get("values", [{}])[0].get("id")
    if not first_type_id:
        logger.error("No issue types found for project %s", project)
        return 0

    fields = jira.client.issue_createmeta_fieldtypes(
        project=project, issue_type_id=first_type_id,
    )
    cf = None
    for item in fields.get("values", []):
        if item.get("fieldId") == "customfield_10703":
            cf = item
            break

    if not cf:
        logger.error("customfield_10703 not found in project %s", project)
        return 0

    allowed_values = cf.get("allowedValues", [])
    logger.info("Found %d parent options", len(allowed_values))

    sites_found: dict[str, dict] = {}

    for parent in allowed_values:
        address = parent.get("value", "")
        children = parent.get("children") or parent.get("child") or []
        if not children:
            # 没有子选项，直接把父级作为一条记录
            full_name = address
            if full_name:
                sites_found[full_name] = {
                    "address": address,
                    "factory": "",
                    "full_name": full_name,
                }
        else:
            for child in children:
                factory = child.get("value", "")
                full_name = f"{address} - {factory}" if address and factory else (address or factory)
                if full_name:
                    sites_found[full_name] = {
                        "address": address,
                        "factory": factory,
                        "full_name": full_name,
                    }

    logger.info("Total site combinations: %d", len(sites_found))

    # 写入 Redis
    for full_name, site in sites_found.items():
        rkey = f"{REDIS_SITE_CANDIDATE_PREFIX}{full_name}"
        redis_client.hset(rkey, mapping={
            "address": site["address"],
            "factory": site["factory"],
            "full_name": site["full_name"],
        })

    # 保存索引
    redis_client.set(
        "site_candidates:index",
        json.dumps(list(sites_found.keys()), ensure_ascii=False),
    )

    logger.info("✅ Sync complete! %d sites cached.", len(sites_found))
    return len(sites_found)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="同步 Jira 城市-客户组合到 Redis")
    parser.add_argument("--project", default="SMTAOITS", help="项目 Key")
    args = parser.parse_args()
    sync_sites(project=args.project)


if __name__ == "__main__":
    main()
