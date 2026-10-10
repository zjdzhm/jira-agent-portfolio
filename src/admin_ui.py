"""
管理后台 Web UI
提供可视化管理页面，直接引用 webhook_main 中的全局对象。
"""

import json
import logging
import os
from functools import wraps

from datetime import datetime, timezone, timedelta

from flask import Blueprint, render_template, request, session, redirect, url_for, jsonify

logger = logging.getLogger(__name__)

# ── 懒加载 webhook_main 中的全局对象，避免循环导入 ──
def _get_webhook_globals():
    from src.services import api_main as wh
    return wh.config, wh.site_config, wh.report_config, wh.redis_client, wh.feishu_client

admin_ui_bp = Blueprint(
    "admin_ui", __name__,
    template_folder=os.path.join(os.path.dirname(__file__), "..", "templates"),
    url_prefix="/admin",
)


def _scan_keys(redis_client, pattern: str) -> list[str]:
    """非阻塞扫描 Redis key（替代 KEYS）"""
    keys = []
    cursor = 0
    while True:
        cursor, batch = redis_client.scan(cursor=cursor, match=pattern, count=200)
        keys.extend(k.decode() for k in batch)
        if cursor == 0:
            break
    return keys


def _login_required(f):
    """Web UI 登录鉴权（基于 session）"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("admin_ui.login"))
        return f(*args, **kwargs)
    return decorated


@admin_ui_bp.route("/login", methods=["GET", "POST"])
def login():
    """登录页面"""
    config, _, _, _, _ = _get_webhook_globals()
    error = None
    if request.method == "POST":
        key = request.form.get("api_key", "")
        if key == config.admin_api_key:
            session["authenticated"] = True
            return redirect(url_for("admin_ui.index"))
        else:
            error = "API Key 错误"
    return render_template("admin/login.html", error=error)


@admin_ui_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin_ui.login"))


@admin_ui_bp.route("/")
@_login_required
def index():
    """仪表盘"""
    _, site_config, report_config, redis_client, _ = _get_webhook_globals()
    stats = _gather_stats(site_config, report_config, redis_client)
    return render_template("admin/index.html", **stats)


@admin_ui_bp.route("/sites")
@_login_required
def sites():
    """站点管理"""
    _, site_config, _, _, _ = _get_webhook_globals()
    site_list = site_config.list_sites()
    return render_template("admin/sites.html", sites=site_list)


@admin_ui_bp.route("/reports")
@_login_required
def reports():
    """报告管理"""
    _, _, report_config, _, _ = _get_webhook_globals()
    report_list = report_config.list_reports()
    return render_template("admin/reports.html", reports=report_list)


@admin_ui_bp.route("/users")
@_login_required
def users():
    """用户映射查看"""
    _, _, _, redis_client, _ = _get_webhook_globals()
    user_keys = []
    try:
        user_keys = _scan_keys(redis_client, "user:*")
    except Exception as e:
        logger.debug("Failed to scan user keys: %s", e)

    user_list = []
    seen_open_ids = set()
    for key in sorted(user_keys):
        try:
            data = redis_client.hgetall(key)
            if data:
                decoded = {k.decode(): v.decode() for k, v in data.items()}
                open_id = decoded.get("open_id", "")
                if open_id in seen_open_ids:
                    continue  # 已通过其他 key（如 email）出现过
                seen_open_ids.add(open_id)
                # email 为空时回退到 enterprise_email
                if not decoded.get("email"):
                    decoded["email"] = decoded.get("enterprise_email", "")
                decoded["key"] = decoded.get("user_id", "") or decoded.get("employee_no", "") or key.replace("user:", "")
                user_list.append(decoded)
        except Exception as e:
            logger.debug("Failed to get user data for %s: %s", key, e)

    return render_template("admin/users.html", users=user_list)


@admin_ui_bp.route("/groups")
@_login_required
def groups():
    """飞书群列表查看"""
    import json as json_lib
    _, site_config, _, redis_client, _ = _get_webhook_globals()
    group_list = []
    try:
        raw = redis_client.get("groups:index")
        if raw:
            group_list = json_lib.loads(raw)
    except Exception as e:
        logger.error("Failed to load groups: %s", e)

    # 标记已绑定的群 + 来源补全 + bot 是否在群中
    sites = site_config.list_sites()
    bound_chat_ids = set()
    for s in sites:
        for chat in s.get("feishu_chat_ids", []):
            bound_chat_ids.add(chat)

    for g in group_list:
        g["bound"] = g.get("chat_id", "") in bound_chat_ids
        g.setdefault("source", "同步")  # 兼容旧数据

    group_list.sort(key=lambda g: (g.get("name") or "").lower())

    return render_template("admin/groups.html", groups=group_list)


@admin_ui_bp.route("/groups/<chat_id>/add-bot", methods=["POST"])
@_login_required
def add_bot_to_group(chat_id):
    """将机器人添加到飞书群（需用户 OAuth token，需群成员操作）"""
    import json as json_lib
    import httpx
    _, _, _, redis_client, _ = _get_webhook_globals()
    from src.config import BotConfig
    cfg = BotConfig.from_env()

    try:
        # 始终用 bot token 获取 bot 信息
        r1 = httpx.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": cfg.feishu_app_id, "app_secret": cfg.feishu_app_secret},
            timeout=30,
        )
        bot_token = r1.json()["tenant_access_token"]
        r_info = httpx.get(
            "https://open.feishu.cn/open-apis/bot/v3/info",
            headers={"Authorization": f"Bearer {bot_token}"},
            timeout=10,
        )
        bot_data = r_info.json()
        if bot_data.get("code") != 0:
            return json_lib.dumps({"ok": False, "error": "获取 bot 信息失败"}), 500
        bot_open_id = bot_data["bot"]["open_id"]

        # 添加 bot 到群：优先用用户 token，其次用 bot token
        user_token_raw = redis_client.get("oauth:current_user_token")
        api_token = user_token_raw.decode() if user_token_raw else bot_token

        r2 = httpx.post(
            f"https://open.feishu.cn/open-apis/im/v1/chats/{chat_id}/members",
            params={"member_id_type": "open_id"},
            json={"id": bot_open_id},
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=30,
        )
        data = r2.json()
        if data.get("code") != 0:
            err_msg = data.get("msg", "未知错误")
            if data.get("code") == 232011:
                err_msg = "需要群成员才能添加 bot，请先通过 OAuth 导入授权（群成员操作）后再试"
            return json_lib.dumps({"ok": False, "error": err_msg}), 400
        return json_lib.dumps({"ok": True}), 200, {"Content-Type": "application/json"}
    except Exception as e:
        logger.error("Failed to add bot to group %s: %s", chat_id, e)
        return json_lib.dumps({"ok": False, "error": str(e)}), 500


@admin_ui_bp.route("/groups/<chat_id>/delete", methods=["POST"])
@_login_required
def delete_group(chat_id):
    """删除飞书群"""
    import json as json_lib
    _, _, _, redis_client, _ = _get_webhook_globals()
    # 从索引中移除
    try:
        raw = redis_client.get("groups:index")
        if raw:
            groups = json_lib.loads(raw)
            groups = [g for g in groups if g.get("chat_id") != chat_id]
            redis_client.set("groups:index", json_lib.dumps(groups, ensure_ascii=False))
        # 删除群 hash
        redis_client.delete(f"group:{chat_id}")
    except Exception as e:
        logger.error("Failed to delete group %s: %s", chat_id, e)
        return json_lib.dumps({"ok": False, "error": str(e)}), 500
    return redirect(url_for("admin_ui.groups"))


@admin_ui_bp.route("/sites/create", methods=["POST"])
@_login_required
def create_site():
    """创建站点（表单提交）"""
    _, site_config, _, _, _ = _get_webhook_globals()
    try:
        data = {
            "name": request.form.get("name", ""),
            "jira_field_value": request.form.get("jira_field_value", ""),
            "feishu_chat_ids": [request.form.get("feishu_chat_id", "")],
            "jira_project_keys": request.form.get("jira_project_keys", ""),
        }
        site_id = request.form.get("id", "") or data["name"]
        site_config.set_site(site_id, data)
        return redirect(url_for("admin_ui.site_bindings"))
    except Exception as e:
        return render_template("admin/error.html", error=str(e)), 400


@admin_ui_bp.route("/sites/<site_id>/delete", methods=["POST"])
@_login_required
def delete_site(site_id):
    _, site_config, _, _, _ = _get_webhook_globals()
    site_config.delete_site(site_id)
    return redirect(url_for("admin_ui.site_bindings"))


@admin_ui_bp.route("/reports/create", methods=["POST"])
@_login_required
def create_report():
    """创建报告（表单提交）"""
    _, _, report_config, _, _ = _get_webhook_globals()
    try:
        recipients_raw = request.form.get("recipients", "")
        chat_ids = [c.strip() for c in recipients_raw.split(",") if c.strip()]

        data = {
            "name": request.form.get("name", ""),
            "jql": request.form.get("jql", ""),
            "schedule": request.form.get("schedule", ""),
            "site_id": request.form.get("site_id", ""),
            "recipients": {"chats": chat_ids, "users": []},
            "enabled": request.form.get("enabled", "1") == "1",
        }
        report_id = request.form.get("id", "") or data["name"]
        report_config.set_report(report_id, data)
        return redirect(url_for("admin_ui.reports"))
    except Exception as e:
        return render_template("admin/error.html", error=str(e)), 400


@admin_ui_bp.route("/reports/<report_id>/delete", methods=["POST"])
@_login_required
def delete_report(report_id):
    _, _, report_config, _, _ = _get_webhook_globals()
    report_config.delete_report(report_id)
    return redirect(url_for("admin_ui.reports"))


@admin_ui_bp.route("/issues")
@_login_required
def issues():
    """问题列表：从 Redis 缓存或 Jira API 查询"""
    from src.services.api_main import jira_client

    project = request.args.get("project", "")
    jql = request.args.get("jql", "")
    limit = int(request.args.get("limit", 50))

    issues_data = []
    error = None
    jira_username = "wukangle"

    # 需要展示的字段：包含自定义字段"现场"和"测试现场"
    issue_fields = "summary,status,assignee,priority,updated,customfield_10402,customfield_10703,issuetype"

    try:
        if jql:
            result = jira_client.jql(jql, fields=issue_fields, limit=limit,
                                     user_name=jira_username)
        elif project:
            result = jira_client.jql(
                f"project = {project} ORDER BY updated DESC",
                fields=issue_fields,
                limit=limit,
                user_name=jira_username,
            )
        else:
            result = {"issues": [], "total": 0}

        issues_data = result.get("issues", [])
        total = result.get("total", len(issues_data))

        # 将 updated 时间戳/字符串 转换为可读的北京时间
        tz_cn = timezone(timedelta(hours=8))
        for issue in issues_data:
            raw_updated = issue.get("fields", {}).get("updated")
            if raw_updated is not None:
                try:
                    if isinstance(raw_updated, (int, float)):
                        # Unix 时间戳（可能是毫秒）
                        ts = raw_updated / 1000 if raw_updated > 1e12 else raw_updated
                        dt = datetime.fromtimestamp(ts, tz=tz_cn)
                    elif isinstance(raw_updated, str):
                        # ISO 格式字符串: "2026-07-16T19:43:32.000+0800"
                        raw_updated = raw_updated.replace("+0000", "+00:00").replace("+0800", "+08:00")
                        dt = datetime.fromisoformat(raw_updated).astimezone(tz_cn)
                    else:
                        dt = None
                    if dt:
                        issue["fields"]["_updated_display"] = dt.strftime("%Y-%m-%d %H:%M")
                except (ValueError, OSError):
                    issue["fields"]["_updated_display"] = str(raw_updated)

    except Exception as e:
        error = str(e)
        total = 0

    return render_template(
        "admin/issues.html",
        issues=issues_data,
        total=total,
        project=project,
        jql=jql,
        limit=limit,
        error=error,
    )


@admin_ui_bp.route("/api/notification-toggle", methods=["POST"])
@_login_required
def notification_toggle():
    """AJAX 保存单个通知开关（立即生效）"""
    _, _, _, redis_client, _ = _get_webhook_globals()
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "invalid request"}), 400
    key = data.get("key", "")
    event = data.get("event", "")
    enabled = data.get("enabled", False)
    if not key or not event:
        return jsonify({"error": "missing key or event"}), 400
    redis_client.hset(key, event, "true" if enabled else "false")
    return jsonify({"status": "ok"})


@admin_ui_bp.route("/api/notification-override", methods=["POST"])
@_login_required
def notification_override():
    """AJAX 开启/关闭站点覆盖"""
    _, _, _, redis_client, _ = _get_webhook_globals()
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "invalid request"}), 400
    site_id = data.get("site_id", "")
    enable = data.get("enable", False)
    if not site_id:
        return jsonify({"error": "missing site_id"}), 400
    site_key = f"site:{site_id}:notification_events"
    redis_client.hset(site_key, "_override", "true" if enable else "false")
    if enable:
        # 仅在站点尚无事件配置时复制全局配置（避免覆盖已有自定义配置）
        existing = redis_client.hgetall(site_key)
        has_events = any(k.decode() != "_override" for k in existing)
        if not has_events:
            global_config = redis_client.hgetall("config:notification_events")
            mapping = {}
            for k, v in global_config.items():
                mapping[k.decode()] = v.decode()
            if mapping:
                redis_client.hset(site_key, mapping=mapping)
    return jsonify({"status": "ok"})


@admin_ui_bp.route("/notifications", methods=["GET"])
@_login_required
def notifications():
    """通知事件配置页面（全局 + 按站点，开关即改即生效）"""
    _, site_config_obj, _, redis_client, _ = _get_webhook_globals()
    all_events = [
        ("jira:issue_created", "事项创建"),
        ("jira:issue_updated_status", "事项状态变更"),
        ("jira:issue_updated_comment", "事项评论编辑"),
        ("jira:comment_created", "评论新增"),
    ]
    global_key = "config:notification_events"
    sites = site_config_obj.list_sites()

    # 获取当前配置
    raw = redis_client.hgetall(global_key)
    global_current = {k.decode(): v.decode() for k, v in raw.items()}

    site_configs = {}
    for site in sites:
        sid = site["id"]
        raw = redis_client.hgetall(f"site:{sid}:notification_events")
        site_configs[sid] = {k.decode(): v.decode() for k, v in raw.items()}

    return render_template(
        "admin/notifications.html",
        all_events=all_events,
        global_current=global_current,
        sites=sites,
        site_configs=site_configs,
    )


@admin_ui_bp.route("/site-bindings")
@_login_required
def site_bindings():
    """城市-客户绑定管理：从 Redis 加载缓存候选，绑定到飞书群"""
    import json as json_lib
    _, site_config, _, redis_client, _ = _get_webhook_globals()
    existing_sites = site_config.list_sites()
    existing_values = {s.get("jira_field_value", "") for s in existing_sites}

    # 从 Redis 读取缓存的城市-客户候选
    all_candidates = []
    try:
        raw = redis_client.get("site_candidates:index")
        if raw:
            names = json.loads(raw)
            for name in names:
                rkey = f"site_candidate:{name}"
                data = redis_client.hgetall(rkey)
                if data:
                    decoded = {k.decode(): v.decode() for k, v in data.items()}
                    all_candidates.append(decoded)
    except Exception as e:
        logger.error("Failed to load site candidates: %s", e)

    # 从 Redis 读取缓存的群聊列表
    groups = []
    try:
        raw = redis_client.get("groups:index")
        if raw:
            groups = json.loads(raw)
    except Exception as e:
        logger.error("Failed to load groups: %s", e)

    group_names = {g["chat_id"]: g["name"] for g in groups}

    # 标记已绑定 + 自动匹配群聊 + 附带已绑定群信息
    def has_prefix_letter(s):
        """检查首字符是否为 ASCII 字母"""
        return bool(s) and ('A' <= s[0] <= 'Z' or 'a' <= s[0] <= 'z')

    def extract_loc_keywords(address_part):
        """从地址部分提取城市关键词：省/自治区 + 市/区，返回列表"""
        city_raw = address_part[1:] if has_prefix_letter(address_part) else address_part
        keywords = []
        for sep in ["自治区", "省"]:
            if sep in city_raw:
                before, after = city_raw.split(sep, 1)
                if before.strip():
                    keywords.append(before.strip())
                city_raw = after
                break
        if city_raw:
            for p in city_raw.split("市"):
                if p.strip():
                    keywords.append(p.strip())
        return keywords

    def extract_cust_keyword(customer_part):
        """从客户部分提取客户关键词（去前缀字母）"""
        return customer_part[1:] if has_prefix_letter(customer_part) else customer_part

    for c in all_candidates:
        c["bound"] = c.get("full_name", "") in existing_values
        c["suggested_chat_id"] = ""
        raw = c.get("full_name", "")
        parts = raw.split(" - ", 1)
        address_part = parts[0] if len(parts) > 1 else ""
        customer_part = parts[-1] if len(parts) > 1 else raw

        # 匹配逻辑：(省/市 OR 城/区) AND 客户名
        loc_keywords = extract_loc_keywords(address_part)
        cust = extract_cust_keyword(customer_part)

        if loc_keywords and cust:
            matched = [
                g for g in groups
                if any(k in g.get("name", "") for k in loc_keywords)
                and cust in g.get("name", "")
            ]
            if len(matched) == 1:
                c["suggested_chat_id"] = matched[0]["chat_id"]
        # 已绑定的群信息
        if c["bound"]:
            site = next((s for s in existing_sites if s.get("jira_field_value", "") == c["full_name"]), None)
            if site:
                c["bound_chats"] = [
                    {"id": chat, "name": group_names.get(chat, chat)}
                    for chat in site.get("feishu_chat_ids", [])
                ]
            else:
                c["bound_chats"] = []
        else:
            c["bound_chats"] = []

    total = len(all_candidates)
    bound_count = sum(1 for c in all_candidates if c.get("bound"))

    return render_template(
        "admin/site_bindings.html",
        all_candidates_json=json_lib.dumps(all_candidates, ensure_ascii=False),
        groups=groups,
        group_names=group_names,
        total=total,
        bound_count=bound_count,
    )


@admin_ui_bp.route("/site-bindings/bind", methods=["POST"])
@_login_required
def bind_site():
    """绑定城市-客户到飞书群"""
    _, site_config, _, _, _ = _get_webhook_globals()
    full_name = request.form.get("full_name", "")
    chat_id = request.form.get("chat_id", "")
    if not full_name or not chat_id:
        return render_template("admin/error.html", error="缺少必要参数"), 400

    site_id = full_name.replace(" ", "_").replace("-", "_").replace("/", "_")
    try:
        site_config.set_site(site_id, {
            "name": full_name,
            "jira_field_value": full_name,
            "feishu_chat_ids": [chat_id],
            "jira_project_keys": "SMTAOITS",
        })
        return redirect(url_for("admin_ui.site_bindings"))
    except Exception as e:
        return render_template("admin/error.html", error=str(e)), 400


@admin_ui_bp.route("/site-bindings/auto-bind", methods=["POST"])
@_login_required
def auto_bind():
    """自动绑定所有能唯一匹配到飞书群的城市-客户"""
    import json as json_lib
    _, site_config, _, redis_client, _ = _get_webhook_globals()
    existing_sites = site_config.list_sites()
    existing_values = {s.get("jira_field_value", "") for s in existing_sites}

    # 加载候选
    all_candidates = []
    try:
        raw = redis_client.get("site_candidates:index")
        if raw:
            names = json.loads(raw)
            for name in names:
                rkey = f"site_candidate:{name}"
                data = redis_client.hgetall(rkey)
                if data:
                    decoded = {k.decode(): v.decode() for k, v in data.items()}
                    all_candidates.append(decoded)
    except Exception as e:
        logger.error("Failed to load site candidates: %s", e)
        return json_lib.dumps({"ok": False, "error": str(e)}), 500

    # 加载群
    groups = []
    try:
        raw = redis_client.get("groups:index")
        if raw:
            groups = json.loads(raw)
    except Exception as e:
        logger.error("Failed to load groups: %s", e)

    group_names = {g["chat_id"]: g["name"] for g in groups}

    def has_prefix_letter(s):
        return bool(s) and ('A' <= s[0] <= 'Z' or 'a' <= s[0] <= 'z')

    def extract_loc_keywords(address_part):
        city_raw = address_part[1:] if has_prefix_letter(address_part) else address_part
        kws = []
        for sep in ["自治区", "省"]:
            if sep in city_raw:
                before, after = city_raw.split(sep, 1)
                if before.strip():
                    kws.append(before.strip())
                city_raw = after
                break
        if city_raw:
            for p in city_raw.split("市"):
                if p.strip():
                    kws.append(p.strip())
        return kws

    def extract_cust_keyword(customer_part):
        return customer_part[1:] if has_prefix_letter(customer_part) else customer_part

    bound_count = 0
    errors = []

    for c in all_candidates:
        full_name = c.get("full_name", "")
        if full_name in existing_values:
            continue  # 已绑定跳过

        parts = full_name.split(" - ", 1)
        address_part = parts[0] if len(parts) > 1 else ""
        customer_part = parts[-1] if len(parts) > 1 else full_name

        loc_keywords = extract_loc_keywords(address_part)
        cust = extract_cust_keyword(customer_part)

        if not loc_keywords or not cust:
            continue

        matched = [
            g for g in groups
            if any(k in g.get("name", "") for k in loc_keywords)
            and cust in g.get("name", "")
        ]
        if len(matched) != 1:
            continue  # 不唯一则跳过

        chat_id = matched[0]["chat_id"]
        site_id = full_name.replace(" ", "_").replace("-", "_").replace("/", "_")
        try:
            site_config.set_site(site_id, {
                "name": full_name,
                "jira_field_value": full_name,
                "feishu_chat_ids": [chat_id],
                "jira_project_keys": "SMTAOITS",
            })
            existing_values.add(full_name)
            bound_count += 1
        except Exception as e:
            errors.append(f"{full_name}: {e}")

    result = {"ok": True, "bound": bound_count, "errors": errors}
    return json_lib.dumps(result, ensure_ascii=False), 200, {"Content-Type": "application/json"}


@admin_ui_bp.route("/oauth/authorize")
@_login_required
def oauth_authorize():
    """跳转到飞书 OAuth 授权页"""
    cfg = _get_config()
    redirect_uri = cfg.oauth_redirect_uri or (
        request.host_url.rstrip("/") + url_for("admin_ui.oauth_callback")
    )
    # 先存 redirect_uri 到 session，回调时用它获取完整域名
    session["oauth_redirect_uri"] = redirect_uri
    authorize_url = (
        "https://open.feishu.cn/open-apis/authen/v1/index"
        f"?redirect_uri={redirect_uri}"
        f"&app_id={cfg.feishu_app_id}"
        "&scope=im:chat:readonly,im:chat.members:write_only"
    )
    return redirect(authorize_url)


@admin_ui_bp.route("/oauth/callback")
def oauth_callback():
    """飞书 OAuth 回调：接收授权码 -> 换 user_access_token -> 拉群列表"""
    code = request.args.get("code", "")
    if not code:
        return render_template("admin/error.html", error="缺少授权码"), 400

    import httpx
    _, _, _, redis_client, _ = _get_webhook_globals()
    cfg = _get_config()

    # 1. 先用 app_id + app_secret 获取 app_access_token
    resp = httpx.post(
        "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal",
        json={"app_id": cfg.feishu_app_id, "app_secret": cfg.feishu_app_secret},
        timeout=30,
    )
    data = resp.json()
    if data.get("code") != 0:
        logger.error("app_access_token error: %s", data)
        return render_template("admin/error.html",
                               error=f"获取 app_access_token 失败: {data.get('msg')}"), 500
    app_token = data["app_access_token"]

    # 2. 用 app_access_token + code 换取 user_access_token
    redirect_uri = session.get("oauth_redirect_uri", cfg.oauth_redirect_uri)
    resp2 = httpx.post(
        "https://open.feishu.cn/open-apis/authen/v1/access_token",
        json={
            "grant_type": "authorization_code",
            "code": code,
            "app_access_token": app_token,
        },
        headers={"Content-Type": "application/json; charset=utf-8"},
        timeout=30,
    )
    token_data = resp2.json()

    if token_data.get("code") != 0:
        logger.error("user_access_token error: %s", token_data)
        return render_template("admin/error.html",
                               error=f"获取用户 token 失败: {token_data}"), 500

    token_data_body = token_data.get("data", {})
    user_token = token_data_body.get("access_token", "")
    if not user_token:
        logger.error("No access_token in response data: %s", token_data)
        return render_template("admin/error.html",
                               error=f"响应中缺少 access_token: {token_data}"), 500

    logger.info("OAuth success for user: %s", token_data_body.get("name", ""))

    # 3. 用 user_access_token 拉取用户可见的群列表
    groups = []
    page_token = None
    has_permission_error = False
    while True:
        params = {"page_size": 50}
        if page_token:
            params["page_token"] = page_token
        r = httpx.get(
            "https://open.feishu.cn/open-apis/im/v1/chats",
            params=params,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30,
        )
        data = r.json()
        if data.get("code") != 0:
            if data.get("code") == 99991672:
                has_permission_error = True
                logger.error("List chats permission denied: %s", data)
            else:
                logger.error("List chats error: %s", data)
            break
        for chat in data.get("data", {}).get("items", []):
            cid = chat.get("chat_id", "")
            name = chat.get("name", "") or cid
            groups.append({"chat_id": cid, "name": name})
        if not data.get("data", {}).get("has_more"):
            break
        page_token = data.get("data", {}).get("page_token")

    # 4. 处理权限错误
    if has_permission_error:
        error_msg = (
            "飞书应用缺少必要的用户权限。<br><br>"
            "请管理员按以下步骤操作：<br>"
            "1. 打开 <a href='https://open.feishu.cn/app' target='_blank'>飞书开发者后台</a><br>"
            "2. 进入本应用的「权限管理」<br>"
            "3. 添加权限：<br>"
            "   • <code>im:chat:readonly</code>（获取群列表）<br>"
            "   • <code>im:chat.members:write_only</code>（添加群成员）<br>"
            "4. 创建新版本 → 提交审核 → 审批 → 发布<br>"
            "5. 发布后再次点击「OAuth 导入」"
        )
        return render_template("admin/error.html", error=error_msg), 403

    # 5. 把群列表暂存到 Redis（session 放不下 500+ 个群），跳转到选择页面
    import secrets
    token = secrets.token_hex(16)
    redis_client.setex(f"oauth_groups:{token}", 600, json.dumps(groups, ensure_ascii=False))
    if user_token:
        redis_client.setex(f"oauth_token:{token}", 600, user_token)
        # 同时保存到固定 key（供群列表打开链接使用），TTL 2 小时
        redis_client.setex("oauth:current_user_token", 7200, user_token)

    logger.info("OAuth fetched %d groups, redirecting to selection page", len(groups))
    return redirect(url_for("admin_ui.oauth_select_groups", token=token))


def _get_config():
    """获取配置（避免循环导入时全局变量未初始化）"""
    from src.config import BotConfig
    return BotConfig.from_env()


@admin_ui_bp.route("/oauth/select-groups", methods=["GET", "POST"])
@_login_required
def oauth_select_groups():
    """展示 OAuth 获取到的群列表，让用户选择导入哪些"""
    import json
    _, _, _, redis_client, _ = _get_webhook_globals()
    token = request.args.get("token", "") or request.form.get("token", "")

    # 从 Redis 读取群列表
    groups_raw = redis_client.get(f"oauth_groups:{token}") if token else None
    if not groups_raw:
        return render_template("admin/error.html",
                               error="未找到群列表，请重新 OAuth 授权（token 已过期或无效）"), 400

    groups = json.loads(groups_raw)

    if request.method == "POST":
        # 用户提交选择，与已有群列表合并
        selected = request.form.getlist("selected_groups")

        # 读取已有索引
        existing = []
        try:
            raw = redis_client.get("groups:index")
            if raw:
                existing = json.loads(raw)
        except Exception:
            pass

        existing_by_id = {g["chat_id"]: g for g in existing}
        for g in groups:
            if g["chat_id"] in selected:
                g["source"] = "oauth"
                existing_by_id[g["chat_id"]] = g  # 新数据覆盖

        merged = list(existing_by_id.values())
        merged.sort(key=lambda x: (x.get("name") or "").lower())

        for g in merged:
            redis_client.hset(f"group:{g['chat_id']}", mapping=g)

        redis_client.set("groups:index", json.dumps(merged, ensure_ascii=False))
        # 清理临时数据
        redis_client.delete(f"oauth_groups:{token}")
        redis_client.delete(f"oauth_token:{token}")
        logger.info("OAuth import complete: %d groups selected, total: %d", len(selected), len(merged))
        return redirect(url_for("admin_ui.groups"))

    # GET: 展示选择页面（按群名称排序）
    groups.sort(key=lambda g: (g.get("name") or "").lower())
    return render_template("admin/oauth_select.html", groups=groups, token=token)


@admin_ui_bp.route("/groups/add", methods=["POST"])
@_login_required
def add_group():
    """手动添加群聊：输入 chat_id，自动获取群信息"""
    import json as json_lib
    import httpx
    from src.config import BotConfig

    chat_id = request.form.get("chat_id", "").strip()
    if not chat_id:
        return json_lib.dumps({"ok": False, "error": "请输入 Chat ID"}), 400

    _, _, _, redis_client, _ = _get_webhook_globals()
    cfg = BotConfig.from_env()

    try:
        r1 = httpx.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": cfg.feishu_app_id, "app_secret": cfg.feishu_app_secret},
            timeout=30,
        )
        token = r1.json()["tenant_access_token"]

        r2 = httpx.get(
            f"https://open.feishu.cn/open-apis/im/v1/chats/{chat_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        data = r2.json()
        if data.get("code") != 0:
            return json_lib.dumps({"ok": False, "error": f"获取群信息失败: {data.get('msg', '未知错误')}"}), 400

        name = data.get("data", {}).get("name", "") or chat_id

        # 合并到已有索引
        existing = []
        try:
            raw = redis_client.get("groups:index")
            if raw:
                existing = json_lib.loads(raw)
        except Exception:
            pass

        existing_by_id = {g["chat_id"]: g for g in existing}
        new_group = {"chat_id": chat_id, "name": name, "source": "手动"}
        existing_by_id[chat_id] = new_group

        merged = list(existing_by_id.values())
        merged.sort(key=lambda x: (x.get("name") or "").lower())

        for g in merged:
            redis_client.hset(f"group:{g['chat_id']}", mapping=g)
        redis_client.set("groups:index", json_lib.dumps(merged, ensure_ascii=False))

        logger.info("Manual add group: %s (%s)", name, chat_id)
        return json_lib.dumps({"ok": True, "name": name}), 200, {"Content-Type": "application/json"}
    except Exception as e:
        logger.error("Failed to add group %s: %s", chat_id, e)
        return json_lib.dumps({"ok": False, "error": str(e)}), 500


@admin_ui_bp.route("/sync-groups-cache", methods=["POST"])
@_login_required
def sync_groups_cache():
    """触发飞书群列表刷新"""
    next_url = request.form.get("next") or request.referrer or url_for("admin_ui.site_bindings")
    try:
        import subprocess, sys
        result = subprocess.run(
            [sys.executable, "-m", "src.scripts.sync_groups"],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            logger.error("Sync groups error: %s", result.stderr)
            return render_template("admin/error.html", error=result.stderr), 500
        return redirect(next_url)
    except subprocess.TimeoutExpired:
        return render_template("admin/error.html", error="同步超时"), 504
    except Exception as e:
        return render_template("admin/error.html", error=str(e)), 500


@admin_ui_bp.route("/sync-site-cache", methods=["POST"])
@_login_required
def sync_site_cache():
    """触发城市-客户缓存刷新"""
    try:
        import subprocess, sys
        result = subprocess.run(
            [sys.executable, "-m", "src.scripts.sync_sites"],
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode != 0:
            logger.error("Sync sites error: %s", result.stderr)
            return render_template("admin/error.html", error=result.stderr), 500
        return redirect(url_for("admin_ui.site_bindings"))
    except subprocess.TimeoutExpired:
        return render_template("admin/error.html", error="同步超时"), 504
    except Exception as e:
        return render_template("admin/error.html", error=str(e)), 500


@admin_ui_bp.route("/sync-users", methods=["POST"])
@_login_required
def sync_users():
    """触发全量用户同步"""
    try:
        import subprocess, sys, os
        result = subprocess.run(
            [sys.executable, "-m", "src.scripts.sync_users"],
            capture_output=True, text=True, timeout=300,
        )
        logger.info("Sync stdout: %s", result.stdout)
        if result.returncode != 0:
            logger.error("Sync stderr: %s", result.stderr)
            return render_template(
                "admin/error.html",
                error=f"同步失败: {result.stderr or '未知错误'}",
            )
        return redirect(url_for("admin_ui.users"))
    except subprocess.TimeoutExpired:
        return render_template("admin/error.html", error="同步超时"), 504
    except Exception as e:
        logger.error("Sync users error: %s", e)
        return render_template("admin/error.html", error=f"同步异常: {e}"), 500


@admin_ui_bp.route("/test-create-chat", methods=["GET", "POST"])
@_login_required
def test_create_chat():
    """测试创建/解散飞书群"""
    import json as json_lib
    _, _, _, _, feishu_client = _get_webhook_globals()

    result = None
    error = None

    if request.method == "POST":
        action = request.form.get("action", "")

        if action == "create":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            user_ids_raw = request.form.get("user_ids", "").strip()
            owner_id = request.form.get("owner_id", "").strip() or None

            if not name:
                error = "群名称不能为空"
            elif not user_ids_raw:
                error = "用户 ID 不能为空"
            else:
                user_ids = [u.strip() for u in user_ids_raw.replace("\n", ",").split(",") if u.strip()]
                try:
                    chat_id = feishu_client.create_chat(
                        name=name,
                        description=description,
                        user_ids=user_ids,
                        owner_id=owner_id,
                    )
                    result = f"群创建成功！chat_id: {chat_id}"
                except Exception as e:
                    error = f"创建失败: {e}"

        elif action == "delete":
            chat_id = request.form.get("chat_id", "").strip()
            if not chat_id:
                error = "群 ID 不能为空"
            else:
                try:
                    feishu_client.delete_chat(chat_id)
                    result = f"群 {chat_id} 已解散"
                except Exception as e:
                    error = f"解散失败: {e}"

        elif action == "add_members":
            chat_id = request.form.get("chat_id", "").strip()
            user_ids_raw = request.form.get("user_ids", "").strip()
            if not chat_id:
                error = "群 ID 不能为空"
            elif not user_ids_raw:
                error = "用户 ID 不能为空"
            else:
                user_ids = [u.strip() for u in user_ids_raw.replace("\n", ",").split(",") if u.strip()]
                try:
                    failed = feishu_client.add_chat_members(chat_id, user_ids)
                    if failed:
                        result = (
                            f"已向群 {chat_id} 添加 {len(user_ids) - len(failed)} 人，"
                            f"失败 {len(failed)} 人: {', '.join(failed)}"
                        )
                    else:
                        result = f"已向群 {chat_id} 添加 {len(user_ids)} 人"
                except Exception as e:
                    error = f"添加成员失败: {e}"

        elif action == "remove_members":
            chat_id = request.form.get("chat_id", "").strip()
            user_ids_raw = request.form.get("user_ids", "").strip()
            if not chat_id:
                error = "群 ID 不能为空"
            elif not user_ids_raw:
                error = "用户 ID 不能为空"
            else:
                user_ids = [u.strip() for u in user_ids_raw.replace("\n", ",").split(",") if u.strip()]
                try:
                    failed = feishu_client.remove_chat_members(chat_id, user_ids)
                    if failed:
                        result = (
                            f"已从群 {chat_id} 移除 {len(user_ids) - len(failed)} 人，"
                            f"失败 {len(failed)} 人: {', '.join(failed)}"
                        )
                    else:
                        result = f"已从群 {chat_id} 移除 {len(user_ids)} 人"
                except Exception as e:
                    error = f"移除成员失败: {e}"

    return render_template(
        "admin/test_create_chat.html",
        result=result,
        error=error,
        last_chat_id=request.form.get("chat_id", "").strip() if request.method == "POST" else "",
    )


def _gather_stats(site_config, report_config, redis_client) -> dict:
    """收集仪表盘统计数据"""
    stats = {
        "site_count": 0,
        "report_count": 0,
        "user_count": 0,
        "redis_ok": False,
    }

    try:
        redis_client.ping()
        stats["redis_ok"] = True
    except Exception:
        pass

    try:
        stats["site_count"] = len(site_config.list_sites())
    except Exception:
        pass

    try:
        stats["report_count"] = len(report_config.list_reports())
    except Exception:
        pass

    try:
        user_keys = _scan_keys(redis_client, "user:*")
        seen = set()
        for k in user_keys:
            data = redis_client.hgetall(k)
            if data:
                decoded = {k.decode(): v.decode() for k, v in data.items()}
                oid = decoded.get("open_id", "")
                if oid:
                    seen.add(oid)
        stats["user_count"] = len(seen)
    except Exception:
        pass

    return stats
