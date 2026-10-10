"""
jira-webhook 服务入口
只做一件事：接收 Jira Webhook POST 请求，推入 Redis 队列。
不含管理 API、管理 UI、Jira/Feishu 客户端等业务逻辑。
升级时可独立于 jira-api / jira-worker 部署。
"""

import json
import logging
import sys

import redis as redis_lib
from flask import Flask, Blueprint, request, jsonify

from src.config import BotConfig
from src.message_queue import push_jira_event

# ── 日志配置 ──
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ── 全局状态 ──
config: BotConfig = None  # type: ignore
redis_client: redis_lib.Redis = None  # type: ignore


def create_app() -> Flask:
    """创建 Flask 应用"""
    global config, redis_client

    config = BotConfig.from_env()
    errors = config.validate()
    if errors:
        logger.fatal(
            "Missing required configuration: %s", ", ".join(errors)
        )
        sys.exit(1)

    # 初始化 Redis（仅用于 Webhook 投递到队列）
    redis_client = redis_lib.from_url(config.redis_url, decode_responses=False)
    redis_client.ping()
    logger.info("Redis connected")

    # 创建 Flask app
    app = Flask(__name__)

    # 注册蓝图
    app.register_blueprint(webhook_bp)
    app.register_blueprint(health_bp)

    logger.info("jira-webhook initialized (webhook-only mode)")
    return app


# ════════════════════════════════════════════
# Webhook 蓝图
# ════════════════════════════════════════════

webhook_bp = Blueprint("webhook", __name__)


@webhook_bp.route("/webhook/jira", methods=["POST"])
def jira_webhook():
    """接收 Jira Webhook 事件 → 推入 Redis 队列供 jira-worker 消费"""
    data = request.get_json(silent=True)
    if not data:
        logger.warning("Invalid webhook payload: body=%s", request.get_data(as_text=True)[:500])
        return jsonify({"error": "Invalid payload"}), 400

    event = data.get("webhookEvent", "")
    issue = data.get("issue", {})
    issue_key = issue.get("key", "")

    logger.info(
        "Jira webhook received: event=%s issue=%s",
        event, issue_key,
    )

    try:
        ok = push_jira_event(redis_client, event, data)
        if not ok:
            logger.error("Failed to push event to queue: %s/%s", event, issue_key)
            return jsonify({"status": "error", "message": "queue push failed"}), 200
        logger.info("Event queued: %s %s", event, issue_key)
    except Exception as e:
        logger.error("Error queuing webhook event: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 200

    return jsonify({"status": "ok"}), 200


# ════════════════════════════════════════════
# 简单健康检查蓝图（仅检查 Redis）
# ════════════════════════════════════════════

health_bp = Blueprint("health", __name__)


@health_bp.route("/health", methods=["GET"])
def health():
    """健康检查"""
    redis_ok = False
    try:
        redis_client.ping()
        redis_ok = True
    except Exception:
        pass

    status_code = 200 if redis_ok else 503
    return jsonify({
        "status": "ok" if redis_ok else "degraded",
        "redis": redis_ok,
    }), status_code


# ════════════════════════════════════════════
# 入口
# ════════════════════════════════════════════

_application = None

def get_app():
    """获取 Flask app 实例（懒加载，gunicorn 通过此函数获取应用）"""
    global _application
    if _application is None:
        _application = create_app()
    return _application

try:
    application = get_app()
except (Exception, SystemExit) as e:
    application = None
    logger.warning("Application not initialized at import time: %s", e)

if __name__ == "__main__":
    app = get_app()
    port = getattr(config, 'webhook_port', 8080)
    logger.info("Starting jira-webhook on port %d", port)
    app.run(host="0.0.0.0", port=port, debug=(config.log_level == "DEBUG"))
