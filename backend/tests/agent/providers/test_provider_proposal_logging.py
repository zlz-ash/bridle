"""Provider factory logging boundaries: lifecycle events without secrets."""

from __future__ import annotations

import json
import logging

import pytest


def _http_client_builder(_proxy: str | None) -> object:
    return object()


class TestProposalProviderLogging:
    """Provider assembly emits a complete, redacted lifecycle."""

    _ENVIRONMENT_VARIABLES = (
        "BRIDLE_AGENT_PROVIDER",
        "BRIDLE_AGENT_MODEL",
        "BRIDLE_AGENT_API_KEY",
        "BRIDLE_AGENT_BASE_URL",
        "BRIDLE_AGENT_PROXY",
        "BRIDLE_AGENT_TIMEOUT_SECONDS",
        "BRIDLE_DEEPSEEK_STRICT_TOOLS",
        "BRIDLE_DEEPSEEK_MAX_WALL_SECONDS",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
    )

    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for variable in self._ENVIRONMENT_VARIABLES:
            monkeypatch.delenv(variable, raising=False)

    def _configure_valid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
        monkeypatch.setenv("BRIDLE_AGENT_MODEL", "deepseek-v4-flash")
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "sk-test-key")
        monkeypatch.setenv(
            "BRIDLE_AGENT_BASE_URL",
            "https://models.example.test/v1",
        )

    @staticmethod
    def _context():
        from bridle.agent.runtime.schemas import AgentContext

        return AgentContext(
            role="executing",
            instruction="assemble only",
            node={"id": "n1"},
        )

    @staticmethod
    def _configuration_records(caplog: pytest.LogCaptureFixture):
        return [
            record
            for record in caplog.records
            if str(getattr(record, "action", "")).startswith("agent_provider_configuration_")
        ]

    @staticmethod
    def _assert_readiness_summary(
        detail: dict[str, object],
        *,
        expected_proxy_mode: str,
    ) -> None:
        required_fields = {
            "provider",
            "model",
            "base_host",
            "proxy_mode",
        }
        missing_fields = sorted(required_fields.difference(detail))
        assert not missing_fields, f"readiness summary missing fields: {', '.join(missing_fields)}"
        assert detail["provider"] == "deepseek"
        assert detail["model"] == "deepseek-v4-flash"
        assert detail["base_host"] == "models.example.test"
        assert detail["proxy_mode"] == expected_proxy_mode

    def test_success_logs_started_then_completed(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bridle.agent.providers import (
            deepseek_agent_provider as provider_module,
        )
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        self._configure_valid(monkeypatch)

        class DummyClient:
            def __init__(self, **kwargs) -> None:
                self.configuration = kwargs

        class DummyProvider:
            name = "deepseek"

            def __init__(self, **kwargs) -> None:
                self.configuration = kwargs

            async def optimize_memory(self, summary, evicted):
                return summary

        monkeypatch.setattr(
            client_module,
            "HttpOpenAICompatibleClient",
            DummyClient,
        )
        monkeypatch.setattr(
            provider_module,
            "DeepSeekAgentProvider",
            DummyProvider,
        )
        caplog.set_level(logging.INFO, logger="bridle")

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=_http_client_builder,
        )
        caplog.clear()
        bound.create(self._context(), tool_registry=object())

        records = self._configuration_records(caplog)
        assert [record.status for record in records] == [
            "started",
            "completed",
        ]
        assert [record.action for record in records] == [
            "agent_provider_configuration_started",
            "agent_provider_configuration_completed",
        ]
        for record in records:
            assert record.detail["operation"] == "proposal"
            assert record.detail["provider"] == "deepseek"

    @pytest.mark.parametrize(
        ("proxy_variable", "expected_proxy_mode"),
        [
            (None, "none"),
            ("HTTPS_PROXY", "standard"),
            ("BRIDLE_AGENT_PROXY", "explicit"),
        ],
    )
    def test_bound_readiness_logs_safe_configuration_summary(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        proxy_variable: str | None,
        expected_proxy_mode: str,
    ) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        api_key = "sk-readiness-secret-do-not-log"
        base_url = "https://models.example.test/v1"
        proxy_url = "http://proxy.example.test:8080"
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
        monkeypatch.setenv("BRIDLE_AGENT_MODEL", "deepseek-v4-flash")
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", api_key)
        monkeypatch.setenv("BRIDLE_AGENT_BASE_URL", base_url)
        if proxy_variable is not None:
            monkeypatch.setenv(proxy_variable, proxy_url)
        caplog.set_level(logging.INFO, logger="bridle")

        AgentProviderFactory.bind_environment(
            http_client_builder=_http_client_builder,
        )

        records = self._configuration_records(caplog)
        assert [record.status for record in records] == ["started", "completed"]
        for record in records:
            assert record.detail["operation"] == "bind_environment"
            self._assert_readiness_summary(
                record.detail,
                expected_proxy_mode=expected_proxy_mode,
            )
        logged = json.dumps(
            [record.detail for record in records],
            ensure_ascii=False,
            sort_keys=True,
        )
        for secret in (api_key, base_url, proxy_url):
            assert secret not in logged

    def test_bound_readiness_failure_logs_same_safe_configuration_summary(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid(monkeypatch)
        api_key = "sk-failed-readiness-secret-do-not-log"
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", api_key)
        monkeypatch.setenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "true")
        caplog.set_level(logging.INFO, logger="bridle")

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert error.value.invalid_fields == ("deepseek_strict_tools",)
        records = self._configuration_records(caplog)
        assert [record.status for record in records] == ["started", "failed"]
        for record in records:
            assert record.detail["operation"] == "bind_environment"
            self._assert_readiness_summary(
                record.detail,
                expected_proxy_mode="none",
            )
        logged = json.dumps(
            [record.detail for record in records],
            ensure_ascii=False,
            sort_keys=True,
        )
        assert api_key not in logged

    def test_readiness_summary_contract_rejects_one_missing_field(self) -> None:
        minimally_incomplete = {
            "provider": "deepseek",
            "model": "deepseek-v4-flash",
            "base_host": "models.example.test",
        }

        with pytest.raises(AssertionError, match="proxy_mode"):
            self._assert_readiness_summary(
                minimally_incomplete,
                expected_proxy_mode="none",
            )

    def test_invalid_configuration_logs_failed_without_secrets(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        secrets = (
            "sk-super-secret-key-do-not-log-999",
            "url-secret-do-not-log",
            "proxy-secret-do-not-log",
        )
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "bogus_xyz_provider")
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", secrets[0])
        monkeypatch.setenv(
            "BRIDLE_AGENT_BASE_URL",
            f"https://user:{secrets[1]}@models.example.test/v1",
        )
        monkeypatch.setenv(
            "BRIDLE_AGENT_PROXY",
            f"http://user:{secrets[2]}@proxy.example.test:8080",
        )
        caplog.set_level(logging.INFO, logger="bridle")

        with pytest.raises(ProviderConfigurationError):
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        records = self._configuration_records(caplog)
        assert [record.status for record in records] == ["started", "failed"]
        failed = records[-1]
        assert failed.action == "agent_provider_configuration_failed"
        assert failed.detail["operation"] == "bind_environment"
        assert failed.detail["provider"] == "missing_or_invalid"
        assert failed.detail["error_code"] == "provider_configuration_invalid"
        assert failed.detail["invalid_fields"] == ["provider"]
        logged = caplog.text + repr([record.detail for record in records])
        assert all(secret not in logged for secret in secrets)

    def test_assembly_failure_logs_failed_without_exception_text(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        self._configure_valid(monkeypatch)
        exception_secret = "exception-secret-do-not-log"

        def fail_client(**kwargs):
            raise RuntimeError(exception_secret)

        monkeypatch.setattr(
            client_module,
            "HttpOpenAICompatibleClient",
            fail_client,
        )
        caplog.set_level(logging.INFO, logger="bridle")

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=_http_client_builder,
        )
        caplog.clear()
        with pytest.raises(RuntimeError, match=exception_secret):
            bound.create(self._context(), tool_registry=object())

        records = self._configuration_records(caplog)
        assert [record.status for record in records] == ["started", "failed"]
        assert records[-1].detail["operation"] == "proposal"
        assert records[-1].detail["provider"] == "deepseek"
        assert records[-1].detail["error_code"] == "RuntimeError"
        logged = caplog.text + repr([record.detail for record in records])
        assert exception_secret not in logged
