"""
飞书群同步脚本
列出机器人加入的所有群聊，将 chat_id 和名称缓存到 Redis。
供城市-客户绑定时选择群聊。

用法:
  python sync_groups.py
"""

import json
import logging
import sys

import httpx

from src.config import BotConfig

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sync_groups")


def _get_token(config: BotConfig) -> str:
    resp = httpx.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": config.feishu_app_id, "app_secret": config.feishu_app_secret},
        timeout=30,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Failed to get token: {data}")
    return data["tenant_access_token"]


def sync_groups():
    """列出机器人加入的所有群聊并缓存到 Redis"""
    import redis as redis_lib

    config = BotConfig.from_env()
    redis_client = redis_lib.from_url(config.redis_url)
    token = _get_token(config)
    headers = {"Authorization": f"Bearer {token}"}

    logger.info("Fetching groups that bot belongs to...")

    groups = []
    page_token = None

    while True:
        params = {"page_size": 50}
        if page_token:
            params["page_token"] = page_token

        r = httpx.get(
            "https://open.feishu.cn/open-apis/im/v1/chats",
            params=params,
            headers=headers,
            timeout=30,
        )
        data = r.json()
        if data.get("code") != 0:
            logger.error("API error: %s", data.get("msg"))
            break

        items = data.get("data", {}).get("items", [])
        for chat in items:
            chat_id = chat.get("chat_id", "")
            name = chat.get("name", "") or chat.get("chat_id", "")
            groups.append({"chat_id": chat_id, "name": name})
            logger.info("  💬 %s (%s)", name, chat_id)

        if not data.get("data", {}).get("has_more"):
            break
        page_token = data.get("data", {}).get("page_token")

    # 合并已有的群列表（保留 OAuth 导入的记录）
    existing = []
    try:
        raw = redis_client.get("groups:index")
        if raw:
            existing = json.loads(raw)
    except Exception:
        pass

    for g in groups:
        g["source"] = "bot"
    existing_by_id = {g["chat_id"]: g for g in existing}
    for g in groups:
        existing_by_id[g["chat_id"]] = g  # 新数据覆盖旧数据

    merged = list(existing_by_id.values())
    merged.sort(key=lambda x: (x.get("name") or "").lower())

    # 写入 Redis
    for g in merged:
        rkey = f"group:{g['chat_id']}"
        redis_client.hset(rkey, mapping={
            "chat_id": g["chat_id"],
            "name": g["name"],
        })

    # 保存合并后的群列表索引
    redis_client.set("groups:index", json.dumps(merged, ensure_ascii=False))

    logger.info("\n✅ Sync complete! Bot groups: %d, total after merge: %d", len(groups), len(merged))
    return len(merged)


if __name__ == "__main__":
    sync_groups()
