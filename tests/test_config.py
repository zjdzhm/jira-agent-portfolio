"""测试配置模块"""

import os
from src.config import AgentConfig, BotConfig


class TestBotConfig:
    """测试 BotConfig"""

    def test_default_values(self):
        config = BotConfig()
        assert config.feishu_app_id == ""
        assert config.jira_url == ""
        assert config.redis_url == "redis://localhost:6379/0"
        assert config.log_level == "INFO"
        assert config.jira_attachment_max_mb == 10
        assert config.jira_attachment_timeout == 300
        assert config.nextcloud_verify_ssl is True

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
        monkeypatch.setenv("FEISHU_APP_SECRET", "secret")
        monkeypatch.setenv("JIRA_URL", "https://jira.test.com")
        monkeypatch.setenv("JIRA_TOKEN", "token123")
        monkeypatch.setenv("REDIS_URL", "redis://test:6379/0")
        monkeypatch.setenv("JIRA_PLUGIN_API_KEY", "test-key")
        monkeypatch.setenv("JIRA_ATTACHMENT_MAX_MB", "10")
        monkeypatch.setenv("JIRA_ATTACHMENT_TIMEOUT", "600")
        monkeypatch.setenv("NEXTCLOUD_URL", "https://nextcloud.test.com")
        monkeypatch.setenv("NEXTCLOUD_USERNAME", "jira-agent")
        monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "app-pass")

        config = BotConfig.from_env()
        assert config.feishu_app_id == "cli_test"
        assert config.feishu_app_secret == "secret"
        assert config.jira_url == "https://jira.test.com"
        assert config.jira_token == "token123"
        assert config.redis_url == "redis://test:6379/0"
        assert config.jira_plugin_api_key == "test-key"
        assert config.jira_attachment_max_mb == 10
        assert config.jira_attachment_timeout == 600
        assert config.nextcloud_url == "https://nextcloud.test.com"
        assert config.nextcloud_username == "jira-agent"
        assert config.nextcloud_app_password == "app-pass"

    def test_validate_pass_with_token(self):
        config = BotConfig(
            jira_url="https://jira.test.com",
            jira_token="token123",
            jira_plugin_api_key="test-key",
        )
        errors = config.validate()
        assert errors == []

    def test_validate_pass_with_username_password(self):
        config = BotConfig(
            jira_url="https://jira.test.com",
            jira_username="user",
            jira_password="pass",
            jira_plugin_api_key="test-key",
        )
        errors = config.validate()
        assert errors == []

    def test_validate_fail_missing_jira_auth(self):
        config = BotConfig(
            jira_url="https://jira.test.com",
        )
        errors = config.validate()
        assert any("JIRA_TOKEN" in e for e in errors)

    def test_validate_fail_missing_plugin_key(self):
        config = BotConfig(
            jira_url="https://jira.test.com",
            jira_token="token123",
        )
        errors = config.validate()
        assert any("JIRA_PLUGIN_API_KEY" in e for e in errors)

    def test_validate_pass_no_jira_url(self):
        """JIRA_URL 为空时不需要校验认证信息"""
        config = BotConfig()
        errors = config.validate()
        assert errors == []

    def test_validate_pass_no_auth_no_plugin_key(self):
        """有 JIRA_URL 但无认证凭据时，不要求插件 key（webhook 场景）"""
        config = BotConfig(
            jira_url="https://jira.test.com",
        )
        errors = config.validate()
        assert "JIRA_PLUGIN_API_KEY" not in errors
        assert any("JIRA_TOKEN" in e for e in errors)

    def test_jira_verify_ssl_default_true(self, monkeypatch):
        monkeypatch.delenv("JIRA_VERIFY_SSL", raising=False)
        monkeypatch.setenv("JIRA_PLUGIN_API_KEY", "test-key")
        config = BotConfig.from_env()
        assert config.jira_verify_ssl is True

    def test_jira_verify_ssl_false(self, monkeypatch):
        monkeypatch.setenv("JIRA_VERIFY_SSL", "false")
        monkeypatch.setenv("JIRA_PLUGIN_API_KEY", "test-key")
        config = BotConfig.from_env()
        assert config.jira_verify_ssl is False

    def test_webhook_port_default(self):
        config = BotConfig()
        assert config.webhook_port == 8080

    def test_health_port_default(self):
        config = BotConfig()
        assert config.health_port == 8080

    def test_redis_dedup_ttl(self, monkeypatch):
        monkeypatch.setenv("REDIS_DEDUP_TTL", "7200")
        monkeypatch.setenv("JIRA_PLUGIN_API_KEY", "test-key")
        config = BotConfig.from_env()
        assert config.redis_dedup_ttl == 7200


class TestAgentConfig:
    """测试 AgentConfig"""

    def test_default_values(self):
        config = AgentConfig()
        assert config.llm_api_url == ""
        assert config.llm_model == "gpt-4o"
        assert config.llm_timeout == 60
        assert config.agent_enabled is True
        assert config.agent_session_ttl == 604800  # 默认 7 天
        assert config.agent_max_iterations == 8

    def test_iteration_default_from_env(self, monkeypatch):
        monkeypatch.delenv("AGENT_MAX_ITERATIONS", raising=False)
        assert AgentConfig.from_env().agent_max_iterations == 8

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("LLM_API_URL", "https://llm.test.com/v1")
        monkeypatch.setenv("LLM_API_KEY", "k123")
        monkeypatch.setenv("LLM_MODEL", "deepseek-v3")
        monkeypatch.setenv("LLM_TIMEOUT", "90")
        monkeypatch.setenv("LLM_MAX_TOKENS", "4096")
        monkeypatch.setenv("AGENT_ENABLED", "false")
        monkeypatch.setenv("AGENT_SESSION_TTL", "3600")
        monkeypatch.setenv("AGENT_MAX_ITERATIONS", "6")

        config = AgentConfig.from_env()
        assert config.llm_api_url == "https://llm.test.com/v1"
        assert config.llm_api_key == "k123"
        assert config.llm_model == "deepseek-v3"
        assert config.llm_timeout == 90
        assert config.llm_max_tokens == 4096
        assert config.agent_enabled is False
        assert config.agent_session_ttl == 3600
        assert config.agent_max_iterations == 6

    def test_agent_enabled_true_variants(self, monkeypatch):
        for v in ("true", "1", "yes", "TRUE"):
            monkeypatch.setenv("AGENT_ENABLED", v)
            assert AgentConfig.from_env().agent_enabled is True

    def test_bot_config_embeds_agent_config(self, monkeypatch):
        monkeypatch.setenv("LLM_API_URL", "https://llm.test.com/v1")
        config = BotConfig.from_env()
        assert config.agent_config.llm_api_url == "https://llm.test.com/v1"
        assert config.agent_config.agent_enabled is True
