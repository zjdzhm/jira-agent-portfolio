"""
配置管理模块
从环境变量读取所有配置，两个服务共用同一配置基类。
"""

import os
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class AgentConfig:
    """LLM Agent 配置（OpenAI-compatible API）"""

    llm_api_url: str = ""           # /v1/chat/completions 端点
    llm_api_key: str = ""           # API key
    llm_model: str = "gpt-4o"       # 模型名
    llm_timeout: int = 60           # 请求超时（秒）
    llm_max_tokens: int = 2048      # 单次响应最大 token
    agent_enabled: bool = True      # 总开关
    agent_session_ttl: int = 604800  # 会话 TTL（秒，默认 7 天）
    agent_max_iterations: int = 8   # LLM↔工具 最大循环轮次

    # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED CONFIG ===
    # URL 与密钥同时配置时，才启用只读历史 Jira 检索路由。
    historical_search_url: str = ""
    historical_search_api_key: str = ""
    historical_search_csv_threshold: int = 20
    # === HISTORICAL_SEARCH_INTEGRATION: END ADDED CONFIG ===

    # 「未完成创建」每晚提醒
    create_reminder_enabled: bool = True   # 总开关
    create_reminder_time: str = "20:00"    # 提醒时间（HH:MM，Asia/Shanghai）

    @classmethod
    def from_env(cls) -> "AgentConfig":
        return cls(
            llm_api_url=os.environ.get("LLM_API_URL", ""),
            llm_api_key=os.environ.get("LLM_API_KEY", ""),
            llm_model=os.environ.get("LLM_MODEL", "gpt-4o"),
            llm_timeout=int(os.environ.get("LLM_TIMEOUT", "60")),
            llm_max_tokens=int(os.environ.get("LLM_MAX_TOKENS", "2048")),
            agent_enabled=os.environ.get(
                "AGENT_ENABLED", "true"
            ).lower() in ("true", "1", "yes"),
            agent_session_ttl=int(os.environ.get("AGENT_SESSION_TTL", "604800")),
            agent_max_iterations=int(
                os.environ.get("AGENT_MAX_ITERATIONS", "8")
            ),
            # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED ENV ===
            historical_search_url=os.environ.get("HISTORICAL_SEARCH_URL", ""),
            historical_search_api_key=os.environ.get("HISTORICAL_SEARCH_API_KEY", ""),
            historical_search_csv_threshold=max(
                1, int(os.environ.get("HISTORICAL_SEARCH_CSV_THRESHOLD", "20"))
            ),
            # === HISTORICAL_SEARCH_INTEGRATION: END ADDED ENV ===
            create_reminder_enabled=os.environ.get(
                "CREATE_REMINDER_ENABLED", "true"
            ).lower() in ("true", "1", "yes"),
            create_reminder_time=os.environ.get(
                "CREATE_REMINDER_TIME", "20:00"
            ),
        )


@dataclass
class BotConfig:
    """机器人全局配置"""

    # ── 飞书应用配置 ──
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_encrypt_key: str = ""
    feishu_verification_token: str = ""

    # ── Jira 配置 ──
    jira_url: str = ""
    jira_username: str = ""
    jira_password: str = ""
    jira_token: str = ""  # 优先于 username/password
    jira_verify_ssl: bool = True

    # Jira 自定义字段（用于读取"现场"信息）
    jira_site_field_name: str = "现场"          # 字段显示名（备选）
    jira_site_field_id: str = "customfield_10402"  # 字段 ID（优先使用）

    # 小于 10MB 直接进 Jira；达到 10MB 转入 Nextcloud 材料目录
    jira_attachment_max_mb: float = 10
    jira_attachment_timeout: int = 300

    # ── Nextcloud 大附件材料目录 ──
    nextcloud_url: str = ""
    nextcloud_username: str = ""
    nextcloud_app_password: str = ""
    nextcloud_verify_ssl: bool = True
    nextcloud_timeout: int = 30

    # ── Redis 配置 ──
    redis_url: str = "redis://localhost:6379/0"
    redis_dedup_ttl: int = 3600  # 去重缓存 TTL（秒）

    # ── 飞书默认通知配置 ──
    default_notify_chat_id: str = ""  # 兜底通知群（站点未匹配时使用）

    # ── 管理 API 鉴权 ──
    admin_api_key: str = ""

    # ── 服务配置 ──
    log_level: str = "INFO"
    health_port: int = 8080  # feishu-bot 健康检查端口
    webhook_port: int = 8080  # jira-webhook 监听端口

    # ── 报告调度配置 ──
    scheduler_sync_interval: int = 300
    report_timezone: str = "Asia/Shanghai"

    # ── OAuth 配置（用于用户授权导入群列表） ──
    oauth_redirect_uri: str = ""
    oauth_user_token: str = ""  # 用户授权后存储的 access_token

    # ── Jira Feishu Plugin 配置（必填，以用户权限操作 Jira） ──
    jira_plugin_api_key: str = ""       # X-Feishu-Bot-Key

    # ── 「信息待确认」自动拉群配置 ──
    confirm_group_enabled: bool = True              # 总开关
    confirm_group_keyword: str = "信息待确认"        # 评论触发词
    confirm_group_issuetype: str = "外部需求"        # 只处理该 Issue 类型
    confirm_group_business_field: str = "customfield_10704"      # 商务（user）
    confirm_group_ext_business_field: str = "customfield_10706" # 外部商务（邮箱前缀用户名）
    confirm_group_record_ttl: int = 31536000   # 同 Issue 去重记录 TTL（秒，默认 1 年）
    confirm_group_name_prefix: str = "【Jira需求待确认】"  # 群名前缀

    # ── LLM Agent 配置 ──
    agent_config: AgentConfig = field(default_factory=AgentConfig)

    @classmethod
    def from_env(cls) -> "BotConfig":
        """从环境变量加载配置"""
        return cls(
            feishu_app_id=os.environ.get("FEISHU_APP_ID", ""),
            feishu_app_secret=os.environ.get("FEISHU_APP_SECRET", ""),
            feishu_encrypt_key=os.environ.get("FEISHU_ENCRYPT_KEY", ""),
            feishu_verification_token=os.environ.get(
                "FEISHU_VERIFICATION_TOKEN", ""
            ),
            jira_url=os.environ.get("JIRA_URL", ""),
            jira_username=os.environ.get("JIRA_USERNAME", ""),
            jira_password=os.environ.get("JIRA_PASSWORD", ""),
            jira_token=os.environ.get("JIRA_TOKEN", ""),
            jira_verify_ssl=os.environ.get(
                "JIRA_VERIFY_SSL", "true"
            ).lower() in ("true", "1", "yes"),
            jira_site_field_name=os.environ.get(
                "JIRA_SITE_FIELD_NAME", "现场"
            ),
            jira_attachment_max_mb=float(
                os.environ.get("JIRA_ATTACHMENT_MAX_MB", "10")
            ),
            jira_attachment_timeout=int(
                os.environ.get("JIRA_ATTACHMENT_TIMEOUT", "300")
            ),
            nextcloud_url=os.environ.get("NEXTCLOUD_URL", ""),
            nextcloud_username=os.environ.get("NEXTCLOUD_USERNAME", ""),
            nextcloud_app_password=os.environ.get(
                "NEXTCLOUD_APP_PASSWORD", ""
            ),
            nextcloud_verify_ssl=os.environ.get(
                "NEXTCLOUD_VERIFY_SSL", "true"
            ).lower() in ("true", "1", "yes"),
            nextcloud_timeout=int(os.environ.get("NEXTCLOUD_TIMEOUT", "30")),
            redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            redis_dedup_ttl=int(os.environ.get("REDIS_DEDUP_TTL", "3600")),
            default_notify_chat_id=os.environ.get(
                "DEFAULT_NOTIFY_CHAT_ID", ""
            ),
            admin_api_key=os.environ.get("ADMIN_API_KEY", ""),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
            health_port=int(os.environ.get("HEALTH_PORT", "8080")),
            webhook_port=int(os.environ.get("WEBHOOK_PORT", "8080")),

            scheduler_sync_interval=int(
                os.environ.get("SCHEDULER_SYNC_INTERVAL", "300")
            ),
            report_timezone=os.environ.get("REPORT_TIMEZONE", "Asia/Shanghai"),
            oauth_redirect_uri=os.environ.get(
                "OAUTH_REDIRECT_URI", ""
            ),
            oauth_user_token=os.environ.get(
                "OAUTH_USER_TOKEN", ""
            ),
            jira_plugin_api_key=os.environ.get("JIRA_PLUGIN_API_KEY", ""),
            confirm_group_enabled=os.environ.get(
                "CONFIRM_GROUP_ENABLED", "true"
            ).lower() in ("true", "1", "yes"),
            confirm_group_keyword=os.environ.get(
                "CONFIRM_GROUP_KEYWORD", "信息待确认"
            ),
            confirm_group_issuetype=os.environ.get(
                "CONFIRM_GROUP_ISSUETYPE", "外部需求"
            ),
            confirm_group_business_field=os.environ.get(
                "CONFIRM_GROUP_BUSINESS_FIELD", "customfield_10704"
            ),
            confirm_group_ext_business_field=os.environ.get(
                "CONFIRM_GROUP_EXT_BUSINESS_FIELD", "customfield_10706"
            ),
            confirm_group_record_ttl=int(
                os.environ.get("CONFIRM_GROUP_RECORD_TTL", "31536000")
            ),
            confirm_group_name_prefix=os.environ.get(
                "CONFIRM_GROUP_NAME_PREFIX", "【Jira需求待确认】"
            ),
            agent_config=AgentConfig.from_env(),
        )

    def validate(self) -> list[str]:
        """验证必要配置是否完整，返回缺失项列表"""
        errors = []
        # Jira 配置：只有设置了 JIRA_URL 时才需要认证信息
        has_jira_auth = bool(self.jira_token or (self.jira_username and self.jira_password))
        if self.jira_url and not has_jira_auth:
            errors.append("JIRA_TOKEN 或 JIRA_USERNAME+JIRA_PASSWORD")
        # 插件 API Key：当 Jira 认证存在时必填
        if self.jira_url and has_jira_auth and not self.jira_plugin_api_key:
            errors.append("JIRA_PLUGIN_API_KEY")
        return errors
