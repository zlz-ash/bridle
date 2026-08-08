"""Tests for AgentProviderFactory -provider selection and config."""

from __future__ import annotations

import pytest


def _http_client_builder(_proxy: str | None) -> object:
    return object()


class TestAgentProviderFactory:
    """Unit tests for provider factory."""

    def _clean_env(self, monkeypatch):
        for var in (
            "BRIDLE_AGENT_PROVIDER",
            "BRIDLE_AGENT_MODEL",
            "BRIDLE_AGENT_API_KEY",
            "BRIDLE_AGENT_TIMEOUT_SECONDS",
            "BRIDLE_AGENT_BASE_URL",
            "BRIDLE_AGENT_BETA_BASE_URL",
            "BRIDLE_AGENT_PROXY",
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "BRIDLE_DEEPSEEK_STRICT_TOOLS",
            "BRIDLE_DEEPSEEK_MAX_TOOL_ROUNDS",
            "BRIDLE_DEEPSEEK_MAX_TOOL_CALLS",
            "BRIDLE_DEEPSEEK_MAX_WALL_SECONDS",
        ):
            monkeypatch.delenv(var, raising=False)

    @staticmethod
    def _configure_valid_provider(
        monkeypatch,
        *,
        provider: str = "deepseek",
        model: str = "deepseek-v4-flash",
    ) -> None:
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", provider)
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "sk-test-key")
        monkeypatch.setenv("BRIDLE_AGENT_MODEL", model)
        monkeypatch.setenv(
            "BRIDLE_AGENT_BASE_URL",
            "https://models.example.test/v1",
        )

    @staticmethod
    def _context(test_workspace):
        from bridle.agent.runtime.schemas import AgentContext

        return AgentContext(
            role="executing",
            instruction="x",
            node={"id": "n1"},
            allowed_files=[],
            tests=[],
            metrics={},
            constraints={},
            review_checks=[],
            expected_outputs={},
            accessible_context={},
            tool_capabilities={
                "sandbox": {
                    "run_id": "r",
                    "node_id": "n",
                    "workspace_root": str(test_workspace),
                    "allowed_files": [],
                    "allowed_test_commands": [],
                },
            },
        )

    def test_missing_provider_configuration_fails_closed(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        with pytest.raises(Exception) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert type(error.value).__name__ == "ProviderConfigurationError"
        assert error.value.code == "provider_configuration_invalid"
        assert list(error.value.invalid_fields) == ["provider"]

    @pytest.mark.parametrize(
        ("provider", "model", "expected_fields"),
        [
            ("fake", "deepseek-v4-flash", ["provider"]),
            ("configured_stub", "deepseek-v4-flash", ["provider"]),
            ("unsupported-provider", "deepseek-v4-flash", ["provider"]),
            ("deepseek", "deepseek-chat", ["model"]),
            ("deepseek", "deepseek-reasoner", ["model"]),
            ("openai_compatible", "deepseek-reasoner", ["model"]),
            ("openai_compatible", "", ["model"]),
            ("openai_compatible", "unknown", ["model"]),
        ],
    )
    def test_provider_configuration_matrix_is_explicit_and_fail_closed(
        self,
        monkeypatch,
        test_workspace,
        provider,
        model,
        expected_fields,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid_provider(
            monkeypatch,
            provider=provider,
            model=model,
        )

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert error.value.code == "provider_configuration_invalid"
        assert list(error.value.invalid_fields) == expected_fields

    def test_missing_fields_are_reported_in_contract_order(
        self,
        monkeypatch,
        test_workspace,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert list(error.value.invalid_fields) == [
            "api_key",
            "model",
            "base_url",
        ]

    def test_missing_context_is_a_typed_configuration_error(
        self,
        monkeypatch,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid_provider(monkeypatch)

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=_http_client_builder,
        )
        with pytest.raises(ProviderConfigurationError) as error:
            bound.create()

        assert error.value.code == "provider_configuration_invalid"
        assert list(error.value.invalid_fields) == ["agent_context"]

    @pytest.mark.parametrize(
        "base_url",
        [
            "",
            "http://localhost:11434/v1",
            "http://service.localhost/v1",
            "http://127.0.0.1:11434/v1",
            "http://[::1]:11434/v1",
            "not-a-url",
        ],
    )
    def test_missing_or_local_base_url_fails_closed(
        self,
        monkeypatch,
        test_workspace,
        base_url,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid_provider(monkeypatch)
        monkeypatch.setenv("BRIDLE_AGENT_BASE_URL", base_url)

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert list(error.value.invalid_fields) == ["base_url"]

    def test_proxy_has_no_implicit_default(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)

        assert AgentProviderFactory.get_config()["proxy"] is None

    def test_explicit_proxy_precedes_standard_proxy(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        monkeypatch.setenv("HTTPS_PROXY", "http://standard.example.test:3128")
        monkeypatch.setenv(
            "BRIDLE_AGENT_PROXY",
            "http://provider.example.test:8080",
        )

        assert AgentProviderFactory.get_config()["proxy"] == "http://provider.example.test:8080"

    def test_standard_proxy_is_used_when_explicit_proxy_is_absent(
        self,
        monkeypatch,
    ) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        monkeypatch.setenv("HTTP_PROXY", "http://standard.example.test:3128")

        assert AgentProviderFactory.get_config()["proxy"] == "http://standard.example.test:3128"

    def test_default_timeout(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        cfg = AgentProviderFactory.get_config()
        assert cfg["timeout_seconds"] == 120

    def test_custom_timeout(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        monkeypatch.setenv("BRIDLE_AGENT_TIMEOUT_SECONDS", "30")
        cfg = AgentProviderFactory.get_config()
        assert cfg["timeout_seconds"] == 30

    def test_respects_model_env(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        monkeypatch.setenv("BRIDLE_AGENT_MODEL", "gpt-5-mini")
        cfg = AgentProviderFactory.get_config()
        assert cfg["model"] == "gpt-5-mini"

    @pytest.mark.parametrize(
        ("provider_name", "model"),
        [
            ("deepseek", "deepseek-v4-flash"),
            ("openai_compatible", "gpt-5-mini"),
            ("openai_compatible", "deepseek-v4-pro"),
        ],
    )
    def test_real_providers_are_assembled_without_issuing_a_request(
        self,
        monkeypatch,
        test_workspace,
        provider_name,
        model,
    ) -> None:
        from bridle.agent.providers import (
            deepseek_agent_provider as provider_module,
        )
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        self._configure_valid_provider(
            monkeypatch,
            provider=provider_name,
            model=model,
        )
        captured = {}
        registry = object()
        shared_http_client = object()
        builder_proxies: list[str | None] = []

        def build_http_client(proxy: str | None) -> object:
            builder_proxies.append(proxy)
            return shared_http_client

        class DummyClient:
            def __init__(self, **kwargs) -> None:
                captured["client"] = kwargs

        class DummyProvider:
            name = "unconfigured"

            def __init__(self, **kwargs) -> None:
                captured["provider"] = kwargs

            async def optimize_memory(self, summary, evicted):
                raise AssertionError("optimizer must not run during assembly")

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
        bound = AgentProviderFactory.bind_environment(
            http_client_builder=build_http_client,
        )
        provider = bound.create(
            context=self._context(test_workspace),
            tool_registry=registry,
        )

        assert isinstance(provider, DummyProvider)
        assert provider.name == provider_name
        assert builder_proxies == [None]
        assert captured["client"] == {
            "api_key": "sk-test-key",
            "base_url": "https://models.example.test/v1",
            "http_client": shared_http_client,
            "provider": provider_name,
        }
        assert captured["provider"]["model"] == model
        assert captured["provider"]["registry"] is registry

    def test_proposal_factory_signature_exposes_registry_not_raw_handlers(self) -> None:
        import inspect

        from bridle.agent.providers.agent_provider import BoundAgentProviderFactory

        parameters = inspect.signature(BoundAgentProviderFactory.create).parameters

        assert "tool_registry" in parameters
        assert "runtime_tool_handlers" not in parameters
        assert "test_backend" not in parameters

    def test_deepseek_config_defaults(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        cfg = AgentProviderFactory.get_config()
        assert cfg["deepseek_strict_tools"] is False
        assert cfg["deepseek_max_wall_seconds"] == 900.0

    def test_strict_tools_cannot_be_enabled(self, monkeypatch) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid_provider(monkeypatch)
        monkeypatch.setenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "true")

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert list(error.value.invalid_fields) == ["deepseek_strict_tools"]

    def test_memory_optimizer_uses_same_typed_configuration_error(
        self,
        monkeypatch,
    ) -> None:
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")

        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )

        assert error.value.code == "provider_configuration_invalid"
        assert list(error.value.invalid_fields) == [
            "api_key",
            "model",
            "base_url",
        ]

    def test_memory_optimizer_assembles_real_provider_without_context(
        self,
        monkeypatch,
    ) -> None:
        from bridle.agent.providers import (
            deepseek_agent_provider as provider_module,
        )
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        self._configure_valid_provider(monkeypatch)
        captured = {}
        shared_http_client = object()

        class DummyClient:
            def __init__(self, **kwargs) -> None:
                captured["client"] = kwargs

        class DummyProvider:
            name = "deepseek"

            def __init__(self, **kwargs) -> None:
                captured["provider"] = kwargs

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

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=lambda _proxy: shared_http_client,
        )
        optimizer = bound.create_memory_optimizer()

        assert callable(optimizer)
        assert captured["client"]["http_client"] is shared_http_client
        assert captured["provider"]["registry"] is None

    def test_bound_factory_freezes_environment_for_proposal_and_optimizer(
        self,
        monkeypatch,
        test_workspace,
    ) -> None:
        from bridle.agent.providers import (
            deepseek_agent_provider as provider_module,
        )
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import AgentProviderFactory

        self._clean_env(monkeypatch)
        self._configure_valid_provider(
            monkeypatch,
            provider="openai_compatible",
            model="deepseek-v4-flash",
        )
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "key-first")
        monkeypatch.setenv(
            "BRIDLE_AGENT_BASE_URL",
            "https://first.example.test/v1",
        )
        monkeypatch.setenv(
            "BRIDLE_AGENT_PROXY",
            "http://first-proxy.example.test:8080",
        )
        clients: list[dict] = []
        providers: list[dict] = []
        shared_http_client = object()
        builder_proxies: list[str | None] = []

        def build_http_client(proxy: str | None) -> object:
            builder_proxies.append(proxy)
            return shared_http_client

        class DummyClient:
            def __init__(self, **kwargs) -> None:
                clients.append(kwargs)

        class DummyProvider:
            name = "unconfigured"

            def __init__(self, **kwargs) -> None:
                providers.append(kwargs)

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

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=build_http_client,
        )
        monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
        monkeypatch.setenv("BRIDLE_AGENT_MODEL", "gpt-5-mini")
        monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "key-second")
        monkeypatch.setenv(
            "BRIDLE_AGENT_BASE_URL",
            "https://second.example.test/v1",
        )
        monkeypatch.setenv(
            "BRIDLE_AGENT_PROXY",
            "http://second-proxy.example.test:8080",
        )

        optimizer = bound.create_memory_optimizer()
        registry = object()
        provider = bound.create(
            self._context(test_workspace),
            tool_registry=registry,
        )

        assert callable(optimizer)
        assert provider.name == "openai_compatible"
        assert bound.http_client is shared_http_client
        assert builder_proxies == ["http://first-proxy.example.test:8080"]
        assert clients == [
            {
                "api_key": "key-first",
                "base_url": "https://first.example.test/v1",
                "http_client": shared_http_client,
                "provider": "openai_compatible",
            },
            {
                "api_key": "key-first",
                "base_url": "https://first.example.test/v1",
                "http_client": shared_http_client,
                "provider": "openai_compatible",
            },
        ]
        assert [item["model"] for item in providers] == [
            "deepseek-v4-flash",
            "deepseek-v4-flash",
        ]
        assert providers[0]["registry"] is None
        assert providers[1]["registry"] is registry

    def test_bound_factory_does_not_re_read_strict_tools_environment(
        self,
        monkeypatch,
    ) -> None:
        from bridle.agent.providers import (
            deepseek_agent_provider as provider_module,
        )
        from bridle.agent.providers import openai_client as client_module
        from bridle.agent.providers.agent_provider import (
            AgentProviderFactory,
            ProviderConfigurationError,
        )

        self._clean_env(monkeypatch)
        self._configure_valid_provider(monkeypatch)
        strict_tools_values: list[bool] = []

        class DummyClient:
            def __init__(self, **kwargs) -> None:
                self.configuration = kwargs

        class DummyProvider:
            name = "deepseek"

            def __init__(self, **kwargs) -> None:
                strict_tools_values.append(kwargs["strict_tools"])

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

        bound = AgentProviderFactory.bind_environment(
            http_client_builder=_http_client_builder,
        )
        monkeypatch.setenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "true")

        optimizer = bound.create_memory_optimizer()

        assert callable(optimizer)
        assert strict_tools_values == [False]
        with pytest.raises(ProviderConfigurationError) as error:
            AgentProviderFactory.bind_environment(
                http_client_builder=_http_client_builder,
            )
        assert error.value.invalid_fields == ("deepseek_strict_tools",)


def test_factory_and_node_budget_ignore_legacy_round_call_limits(
    monkeypatch,
    test_workspace,
) -> None:
    from bridle.agent.providers import deepseek_agent_provider as deepseek_module
    from bridle.agent.providers import openai_client as openai_client_module
    from bridle.agent.providers.agent_provider import AgentProviderFactory
    from bridle.agent.runtime.authorization import BudgetGrant
    from bridle.agent.runtime.schemas import AgentContext
    from bridle.agent.tools.budget import budget_for_node_minutes

    monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
    monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "test-key")
    monkeypatch.setenv("BRIDLE_AGENT_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("BRIDLE_AGENT_BASE_URL", "https://models.example.test/v1")
    monkeypatch.setenv("BRIDLE_DEEPSEEK_MAX_TOOL_ROUNDS", "1")
    monkeypatch.setenv("BRIDLE_DEEPSEEK_MAX_TOOL_CALLS", "1")
    captured: dict = {}

    class DummyClient:
        def __init__(self, **kwargs) -> None:
            captured["client"] = kwargs

    class DummyProvider:
        name = "deepseek"

        def __init__(self, **kwargs) -> None:
            captured["provider"] = kwargs

    monkeypatch.setattr(openai_client_module, "HttpOpenAICompatibleClient", DummyClient)
    monkeypatch.setattr(deepseek_module, "DeepSeekAgentProvider", DummyProvider)
    context = AgentContext(
        role="executing",
        instruction="x",
        node={"id": "n1"},
        tool_capabilities={
            "sandbox": {
                "run_id": "r1",
                "node_id": "n1",
                "workspace_root": str(test_workspace),
                "allowed_files": [],
                "node_tests": [],
            }
        },
    )

    bound = AgentProviderFactory.bind_environment(
        http_client_builder=_http_client_builder,
    )
    bound.create(
        context,
        tool_registry=object(),
        budget_override={
            "max_rounds": 1,
            "max_tool_calls": 1,
            "max_wall_seconds": 42,
        },
    )

    assert set(budget_for_node_minutes(30)) == {"max_wall_seconds"}
    assert "deepseek_max_tool_rounds" not in AgentProviderFactory.get_config()
    assert "deepseek_max_tool_calls" not in AgentProviderFactory.get_config()
    assert "max_tool_rounds" not in captured["provider"]
    assert "max_tool_calls" not in captured["provider"]
    assert captured["provider"]["max_wall_seconds"] == 42
    assert BudgetGrant(max_tool_calls=3).max_tool_calls == 3
