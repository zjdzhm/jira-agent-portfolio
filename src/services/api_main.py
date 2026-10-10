"""
jira-api 服务入口
Flask 应用，提供：
1. 站点和报告管理 API（/admin/*）
2. Web 管理界面（/admin/ui/*）
3. 健康检查（/health）

不包含 Jira Webhook 接收逻辑，升级时可独立于 jira-webhook 部署。
"""

import datetime
import json
import logging
import sys
from functools import wraps
from typing import Any

import redis as redis_lib
from flask import Flask, Blueprint, request, jsonify, abort

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient, JiraClientError
from src.site_config import SiteConfig
from src.user_mapper import UserMapper
from src.report_config import ReportConfig, ReportConfigError
from src.admin_ui import admin_ui_bp

# ── 日志配置 ──
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ── 全局状态 ──
config: BotConfig = None  # type: ignore
redis_client: redis_lib.Redis = None  # type: ignore
feishu_client: FeishuClient = None  # type: ignore
jira_client: JiraClient = None  # type: ignore
site_config: SiteConfig = None  # type: ignore
user_mapper: UserMapper = None  # type: ignore
report_config: ReportConfig = None  # type: ignore


def create_app() -> Flask:
    """创建 Flask 应用"""
    global config, redis_client, feishu_client, jira_client
    global site_config, user_mapper, report_config

    config = BotConfig.from_env()
    errors = config.validate()
    if errors:
        logger.fatal(
            "Missing required configuration: %s", ", ".join(errors)
        )
        sys.exit(1)

    # 初始化 Redis
    redis_client = redis_lib.from_url(config.redis_url, decode_responses=False)
    redis_client.ping()
    logger.info("Redis connected")

    # 初始化共享服务
    feishu_client = FeishuClient(config)
    try:
        jira_client = JiraClient(config)
    except JiraClientError as e:
        logger.fatal("Jira connection failed: %s", e)
        sys.exit(1)

    # 初始化通知事件配置默认值（与 jira-worker 保持一致）
    if not redis_client.exists("config:notification_events"):
        redis_client.hset("config:notification_events", mapping={
            "jira:issue_created": "true",
            "jira:issue_updated_status": "true",
            "jira:issue_updated_comment": "true",
            "jira:comment_created": "true",
        })
        logger.info("Initialized default notification event config")

    site_config = SiteConfig(config, redis_client)
    user_mapper = UserMapper(config, feishu_client, jira_client, redis_client)
    report_config = ReportConfig(config, redis_client)

    # 创建 Flask app
    app = Flask(__name__)
    app.secret_key = config.admin_api_key or "dev-secret-key"

    # 注册蓝图
    app.register_blueprint(admin_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(admin_ui_bp)

    logger.info("jira-api initialized")
    return app


# ════════════════════════════════════════════
# 鉴权装饰器
# ════════════════════════════════════════════

def require_admin_api_key(f):
    """管理 API 鉴权"""
    @wraps(f)
    def decorated(*args, **kwargs):
        api_key = request.headers.get("X-API-Key", "")
        if not api_key or api_key != config.admin_api_key:
            abort(401, "Invalid or missing API Key")
        return f(*args, **kwargs)
    return decorated


# ════════════════════════════════════════════
# 管理 API 蓝图
# ════════════════════════════════════════════

admin_bp = Blueprint("admin", __name__, url_prefix="/admin/api")


def _get_json_body() -> dict:
    """获取请求 JSON 体"""
    data = request.get_json(silent=True)
    if data is None:
        abort(400, "Invalid JSON body")
    return data


# ── 站点管理 ──


@admin_bp.route("/sites", methods=["GET"])
@require_admin_api_key
def list_sites():
    """列出所有站点"""
    sites = site_config.list_sites()
    return jsonify({"sites": sites, "total": len(sites)})


@admin_bp.route("/sites", methods=["POST"])
@require_admin_api_key
def create_site():
    """创建站点"""
    data = _get_json_body()
    site_id = data.pop("id", None) or data.get("name", "").lower().replace(" ", "_")

    try:
        result = site_config.set_site(site_id, data)
        return jsonify({"status": "created", "site": result}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/sites/<site_id>", methods=["PUT"])
@require_admin_api_key
def update_site(site_id: str):
    """更新站点"""
    data = _get_json_body()
    try:
        result = site_config.set_site(site_id, data)
        return jsonify({"status": "updated", "site": result})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/sites/<site_id>", methods=["DELETE"])
@require_admin_api_key
def delete_site(site_id: str):
    """删除站点"""
    success = site_config.delete_site(site_id)
    if success:
        return jsonify({"status": "deleted"})
    return jsonify({"error": "Site not found"}), 404


@admin_bp.route("/sites/<site_id>/test", methods=["GET"])
@require_admin_api_key
def test_site_notification(site_id: str):
    """测试站点通知"""
    site = site_config.get_site(site_id)
    if not site:
        return jsonify({"error": "Site not found"}), 404

    sent_count = 0
    for chat_id in site.get("feishu_chat_ids", []):
        try:
            feishu_client.send_text(
                chat_id,
                f"🔔 **测试通知**\n站点：{site.get('name')}\n"
                f"这是一条来自 Jira Agent 的测试消息。",
            )
            sent_count += 1
        except Exception as e:
            logger.error("Test notification failed for %s: %s", chat_id, e)

    return jsonify({
        "status": "ok",
        "site": site.get("name"),
        "notifications_sent": sent_count,
    })


# ── 报告管理 ──


@admin_bp.route("/reports", methods=["GET"])
@require_admin_api_key
def list_reports():
    """列出报告配置"""
    site_id = request.args.get("site_id")
    reports = report_config.list_reports(site_id=site_id)
    return jsonify({"reports": reports, "total": len(reports)})


@admin_bp.route("/reports", methods=["POST"])
@require_admin_api_key
def create_report():
    """创建报告配置"""
    data = _get_json_body()
    report_id = data.pop("id", None) or data.get("name", "").lower().replace(" ", "_")

    try:
        result = report_config.set_report(report_id, data)
        return jsonify({"status": "created", "report": result}), 201
    except (ReportConfigError, Exception) as e:
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/reports/<report_id>", methods=["PUT"])
@require_admin_api_key
def update_report(report_id: str):
    """更新报告配置"""
    data = _get_json_body()
    try:
        result = report_config.set_report(report_id, data)
        return jsonify({"status": "updated", "report": result})
    except (ReportConfigError, Exception) as e:
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/reports/<report_id>", methods=["DELETE"])
@require_admin_api_key
def delete_report(report_id: str):
    """删除报告配置"""
    success = report_config.delete_report(report_id)
    if success:
        return jsonify({"status": "deleted"})
    return jsonify({"error": "Report not found"}), 404


@admin_bp.route("/reports/<report_id>/test", methods=["POST"])
@require_admin_api_key
def test_report(report_id: str):
    """立即执行一次报告（测试用）"""
    report = report_config.get_report(report_id)
    if not report:
        return jsonify({"error": "Report not found"}), 404

    try:
        from src.report_generator import ReportGenerator
        generator = ReportGenerator(
            config, jira_client, feishu_client, report_config,
        )
        import asyncio
        success = asyncio.run(generator.generate_and_send(report_id))
        return jsonify({
            "status": "ok" if success else "failed",
            "report_id": report_id,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/reports/<report_id>/history", methods=["GET"])
@require_admin_api_key
def report_history(report_id: str):
    """查看报告发送历史（最近7天）"""
    today = datetime.date.today()
    history = []
    for i in range(7):
        date_str = (today - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
        sent = report_config.was_sent(report_id, date_str)
        history.append({"date": date_str, "sent": sent})
    return jsonify({"report_id": report_id, "history": history})


# ════════════════════════════════════════════
# 健康检查蓝图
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

    jira_ok = False
    try:
        jira_client.client.myself()
        jira_ok = True
    except Exception:
        pass

    status_code = 200 if (redis_ok and jira_ok) else 503
    return jsonify({
        "status": "ok" if status_code == 200 else "degraded",
        "redis": redis_ok,
        "jira": jira_ok,
    }), status_code


# ════════════════════════════════════════════
# 入口
# ════════════════════════════════════════════

# ── Lazy App Factory ──
_application = None

def get_app():
    """获取 Flask app 实例（懒加载，gunicorn 通过此函数获取应用）"""
    global _application
    if _application is None:
        _application = create_app()
    return _application

# 模块导入时尝试初始化，失败时仅记录警告（环境变量未就绪场景）
try:
    application = get_app()
except (Exception, SystemExit) as e:
    application = None
    logger.warning("Application not initialized at import time: %s", e)

if __name__ == "__main__":
    app = get_app()
    port = int(getattr(config, 'webhook_port', 8080))
    logger.info("Starting jira-api on port %d", port)
    app.run(host="0.0.0.0", port=port, debug=(config.log_level == "DEBUG"))
