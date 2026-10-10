"""
飞书用户全量同步脚本
递归遍历企业通讯录的所有部门和子部门，拉取全部用户信息写入 Redis。

用法:
  # 手动同步
  python sync_users.py

  # 或通过管理后台 (用户映射 → 全量同步)
"""

import logging
import sys

import redis as redis_lib
import httpx

from src.config import BotConfig

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sync_users")


def _get_token(config: BotConfig) -> str:
    """获取飞书 tenant_access_token"""
    resp = httpx.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={
            "app_id": config.feishu_app_id,
            "app_secret": config.feishu_app_secret,
        },
        timeout=30,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Failed to get token: {data}")
    return data["tenant_access_token"]


def _list_departments(
    token: str, parent_id: str = "0", depth: int = 0
) -> list[dict]:
    """递归列出所有部门"""
    departments = []
    page_token = None
    indent = "  " * depth

    while True:
        params = {
            "page_size": 50,
            "department_id_type": "department_id",
        }
        if page_token:
            params["page_token"] = page_token

        r = httpx.get(
            f"https://open.feishu.cn/open-apis/contact/v3/departments/{parent_id}/children",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        data = r.json()
        if data.get("code") != 0:
            logger.warning(
                "%sFailed to list departments under %s: %s",
                indent, parent_id, data.get("msg"),
            )
            break

        items = data.get("data", {}).get("items", [])
        for dept in items:
            dept_id = dept.get("department_id", "")
            open_dept_id = dept.get("open_department_id", "")
            dept_info = {
                "id": dept_id,
                "open_id": open_dept_id,
                "name": dept.get("name"),
            }
            departments.append(dept_info)
            logger.info(
                "%s📁 %s (ID=%s)", indent, dept.get("name"), dept_id,
            )

            # 递归查子部门（用 open_department_id）
            children = _list_departments(
                token, dept_id, depth + 1
            )
            departments.extend(children)

        if not data.get("data", {}).get("has_more"):
            break
        page_token = data.get("data", {}).get("page_token")

    return departments


def _list_users_in_department(
    token: str, department_id: str
) -> list[dict]:
    """列出指定部门下的所有用户"""
    users = []
    page_token = None

    while True:
        params = {
            "page_size": 50,
            "user_id_type": "open_id",
            "department_id": department_id,
        }
        if page_token:
            params["page_token"] = page_token

        r = httpx.get(
            "https://open.feishu.cn/open-apis/contact/v3/users",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        data = r.json()
        if data.get("code") != 0:
            logger.warning(
                "  Failed to list users in dept %s: %s",
                department_id, data.get("msg"),
            )
            break

        items = data.get("data", {}).get("items", [])
        for u in items:
            users.append({
                "open_id": u.get("open_id", ""),
                "name": u.get("name", ""),
                "email": u.get("email", "") or u.get("enterprise_email", ""),
                "enterprise_email": u.get("enterprise_email", "") or "",
                "user_id": u.get("user_id", ""),
                "employee_no": str(u.get("employee_no", "")),
            })

        if not data.get("data", {}).get("has_more"):
            break
        page_token = data.get("data", {}).get("page_token")

    return users


def _save_user(redis_client, user: dict):
    """保存用户映射到 Redis"""
    key = f"user:{user['open_id']}"
    mapping = {
        "open_id": user["open_id"],
        "name": user["name"],
        "email": user.get("email", "") or "",
        "enterprise_email": user.get("enterprise_email", "") or "",
        "user_id": user["user_id"],
        "employee_no": user.get("employee_no", "") or "",
    }
    redis_client.hset(key, mapping=mapping)

    # 如果有邮箱，同时用邮箱做 key
    if user.get("email"):
        redis_client.hset(f"user:{user['email']}", mapping=mapping)


def sync_all_users():
    """全量同步飞书用户到 Redis（递归遍历部门）"""
    config = BotConfig.from_env()
    required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
    missing = [r for r in required if not getattr(config, r.lower(), "")]
    if missing:
        logger.fatal("Missing required config: %s", ", ".join(missing))
        sys.exit(1)

    redis_client = redis_lib.from_url(config.redis_url)
    logger.info("Starting full user sync from Feishu...")

    # 1. 获取 token
    token = _get_token(config)

    # 2. 递归列出所有部门
    logger.info("\n=== 部门列表 ===")
    departments = _list_departments(token)
    logger.info("Total departments: %d\n", len(departments))

    # 3. 遍历每个部门拉取用户
    seen = set()  # 按 open_id 去重
    total = 0

    # 根部门用 "0"，子部门用 open_department_id
    dept_entries = [{"id": "0", "open_id": "0", "name": "根部门"}] + departments

    for dept in dept_entries:
        dept_id = dept.get("open_id") or dept.get("id", "0")
        dept_name = dept.get("name", "未知部门")

        users = _list_users_in_department(token, dept_id)
        new_users = 0
        for u in users:
            if u["open_id"] not in seen:
                seen.add(u["open_id"])
                _save_user(redis_client, u)
                new_users += 1
                total += 1

        if users:
            logger.info(
                "📋 %s: %d 人（新增 %d）",
                dept_name, len(users), new_users,
            )
            for u in users:
                logger.info(
                    "   👤 %s (%s%s)",
                    u["name"],
                    u["email"] or "无邮箱",
                    f" 工号:{u['employee_no']}" if u["employee_no"] else "",
                )

    logger.info("\n✅ Sync complete! Total users synced: %d", total)
    return total


if __name__ == "__main__":
    sync_all_users()
