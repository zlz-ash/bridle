"""Agent provider abstraction and fail-closed provider factory."""
from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from bridle.agent.runtime.schemas import AgentContext, AgentProposalSchema

if TYPE_CHECKING:
    from bridle.agent.tools.registry import AgentToolRegistry

logger = logging.getLogger("bridle")


class AgentProvider(Protocol):
    """Protocol that all agent providers must satisfy."""

    name: str

    async def generate(self, context: AgentContext) -> AgentProposalSchema:
        ...

    async def optimize_memory(self, summary: str, evicted: list[dict[str, Any]]) -> str:
        ...


class AgentProviderBuilder(Protocol):
    """Application-owned provider construction boundary."""

    def create(
        self,
        context: AgentContext | None = None,
        *,
        budget_override: dict[str, float] | None = None,
        tool_registry: AgentToolRegistry | None = None,
    ) -> AgentProvider:
        ...

    def create_memory_optimizer(
        self,
    ) -> Callable[[str, list[dict[str, Any]]], Awaitable[str]]:
        ...


class ProviderConfigurationError(RuntimeError):
    """Typed, value-redacted provider configuration failure."""

    code = "provider_configuration_invalid"

    def __init__(self, invalid_fields: list[str] | tuple[str, ...]) -> None:
        self.invalid_fields = tuple(dict.fromkeys(invalid_fields))
        fields = ", ".join(self.invalid_fields)
        super().__init__(f"Invalid agent provider configuration fields: {fields}")


class BoundAgentProviderFactory:
    """Build providers from one validated, application-owned config snapshot."""

    def __init__(self, config: dict[str, Any], http_client: Any) -> None:
        self._config = dict(config)
        self._http_client = http_client

    @property
    def http_client(self) -> Any:
        """Return the application-owned client borrowed by every provider."""
        return self._http_client

    def create(
        self,
        context: AgentContext | None = None,
        *,
        budget_override: dict[str, float] | None = None,
        tool_registry: AgentToolRegistry | None = None,
    ) -> AgentProvider:
        return AgentProviderFactory._create_from_config(
            self._config,
            http_client=self._http_client,
            context=context,
            require_context=True,
            budget_override=budget_override,
            tool_registry=tool_registry,
            operation="proposal",
        )

    def create_memory_optimizer(
        self,
    ) -> Callable[[str, list[dict[str, Any]]], Awaitable[str]]:
        provider = AgentProviderFactory._create_from_config(
            self._config,
            http_client=self._http_client,
            context=None,
            require_context=False,
            budget_override=None,
            tool_registry=None,
            operation="memory_optimizer",
        )
        return provider.optimize_memory


class AgentProviderFactory:
    """Create only explicitly configured, network-capable providers.

    Env vars:
    - BRIDLE_AGENT_PROVIDER: ``deepseek`` or ``openai_compatible``
    - BRIDLE_AGENT_MODEL: explicit model name
    - BRIDLE_AGENT_API_KEY: explicit API key
    - BRIDLE_AGENT_BASE_URL: explicit non-local HTTP(S) endpoint
    - BRIDLE_AGENT_TIMEOUT_SECONDS: timeout (default: 120)
    - BRIDLE_AGENT_PROXY: provider-specific proxy override
    - HTTPS_PROXY / HTTP_PROXY: standard proxy fallback
    - BRIDLE_DEEPSEEK_STRICT_TOOLS: must remain disabled
    - BRIDLE_DEEPSEEK_MAX_WALL_SECONDS: wall-clock budget per generate (default: 900)
    """

    DEFAULT_TIMEOUT = 120
    DEFAULT_MAX_WALL_SECONDS = 900.0
    SUPPORTED_PROVIDERS = frozenset({"deepseek", "openai_compatible"})
    DEEPSEEK_MODEL = "deepseek-v4-flash"
    DEEPSEEK_UNVERSIONED_ALIASES = frozenset({"chat", "reasoner"})

    @staticmethod
    def bind_environment(
        *,
        http_client_builder: Callable[[str | None], Any],
    ) -> BoundAgentProviderFactory:
        """Validate and freeze the current environment for one application."""
        provider_hint = os.getenv("BRIDLE_AGENT_PROVIDER", "").strip()
        readiness_config: dict[str, Any] = {
            "provider": provider_hint,
            "model": os.getenv("BRIDLE_AGENT_MODEL", "").strip(),
            "base_url": os.getenv("BRIDLE_AGENT_BASE_URL", "").strip(),
            "proxy_mode": AgentProviderFactory._proxy_configuration()[1],
        }
        started = False
        try:
            config = AgentProviderFactory.get_config()
            readiness_config = config
            AgentProviderFactory._log_configuration(
                "started",
                provider=config["provider"],
                operation="bind_environment",
                readiness_config=readiness_config,
            )
            started = True
            AgentProviderFactory._validate_config(
                config,
                context=None,
                require_context=False,
                tool_registry=None,
            )
        except ProviderConfigurationError as exc:
            if not started:
                AgentProviderFactory._log_configuration(
                    "started",
                    provider=provider_hint,
                    operation="bind_environment",
                    readiness_config=readiness_config,
                )
            AgentProviderFactory._log_configuration(
                "failed",
                provider=provider_hint,
                operation="bind_environment",
                error_code=exc.code,
                invalid_fields=exc.invalid_fields,
                readiness_config=readiness_config,
            )
            raise
        except Exception as exc:
            if not started:
                AgentProviderFactory._log_configuration(
                    "started",
                    provider=provider_hint,
                    operation="bind_environment",
                    readiness_config=readiness_config,
                )
            AgentProviderFactory._log_configuration(
                "failed",
                provider=provider_hint,
                operation="bind_environment",
                error_code=type(exc).__name__,
                readiness_config=readiness_config,
            )
            raise

        AgentProviderFactory._log_configuration(
            "completed",
            provider=config["provider"],
            operation="bind_environment",
            readiness_config=readiness_config,
        )
        return BoundAgentProviderFactory(
            config,
            http_client_builder(config["proxy"]),
        )

    @staticmethod
    def get_config() -> dict:
        """Read provider configuration from environment."""
        invalid_fields: list[str] = []
        proxy, proxy_mode = AgentProviderFactory._proxy_configuration()
        timeout = AgentProviderFactory._positive_number_from_env(
            "BRIDLE_AGENT_TIMEOUT_SECONDS",
            AgentProviderFactory.DEFAULT_TIMEOUT,
            int,
            "timeout_seconds",
            invalid_fields,
        )
        max_wall_seconds = AgentProviderFactory._positive_number_from_env(
            "BRIDLE_DEEPSEEK_MAX_WALL_SECONDS",
            AgentProviderFactory.DEFAULT_MAX_WALL_SECONDS,
            float,
            "deepseek_max_wall_seconds",
            invalid_fields,
        )
        if invalid_fields:
            raise ProviderConfigurationError(invalid_fields)
        return {
            "provider": os.getenv("BRIDLE_AGENT_PROVIDER", "").strip(),
            "model": os.getenv("BRIDLE_AGENT_MODEL", "").strip(),
            "api_key": os.getenv("BRIDLE_AGENT_API_KEY", "").strip(),
            "timeout_seconds": timeout,
            "proxy": proxy,
            "proxy_mode": proxy_mode,
            "deepseek_strict_tools": AgentProviderFactory._strict_tools_requested(),
            "deepseek_max_wall_seconds": max_wall_seconds,
            "base_url": os.getenv("BRIDLE_AGENT_BASE_URL", "").strip(),
        }

    @staticmethod
    def _create_from_config(
        config: dict[str, Any],
        *,
        http_client: Any,
        context: AgentContext | None,
        require_context: bool,
        budget_override: dict[str, float] | None,
        tool_registry: AgentToolRegistry | None,
        operation: str,
    ) -> AgentProvider:
        cfg = dict(config)
        provider_hint = str(cfg.get("provider", ""))
        AgentProviderFactory._log_configuration(
            "started",
            provider=provider_hint,
            operation=operation,
        )
        try:
            AgentProviderFactory._validate_config(
                cfg,
                context=context,
                require_context=require_context,
                tool_registry=tool_registry,
            )
            provider = AgentProviderFactory._assemble_provider(
                cfg,
                http_client=http_client,
                context=context,
                budget_override=budget_override,
                tool_registry=tool_registry,
            )
        except ProviderConfigurationError as exc:
            AgentProviderFactory._log_configuration(
                "failed",
                provider=provider_hint,
                operation=operation,
                error_code=exc.code,
                invalid_fields=exc.invalid_fields,
            )
            raise
        except Exception as exc:
            AgentProviderFactory._log_configuration(
                "failed",
                provider=provider_hint,
                operation=operation,
                error_code=type(exc).__name__,
            )
            raise

        AgentProviderFactory._log_configuration(
            "completed",
            provider=cfg["provider"],
            operation=operation,
        )
        return provider

    @staticmethod
    def _validate_config(
        cfg: dict[str, Any],
        *,
        context: AgentContext | None,
        require_context: bool,
        tool_registry: AgentToolRegistry | None,
    ) -> None:
        provider = cfg["provider"]
        if provider not in AgentProviderFactory.SUPPORTED_PROVIDERS:
            raise ProviderConfigurationError(["provider"])

        invalid_fields: list[str] = []
        if not cfg["api_key"]:
            invalid_fields.append("api_key")

        model = cfg["model"]
        if (
            provider == "deepseek" and model != AgentProviderFactory.DEEPSEEK_MODEL
        ) or (
            provider == "openai_compatible"
            and (
                not model
                or model.lower() == "unknown"
                or (
                    model.startswith("deepseek-")
                    and model.removeprefix("deepseek-")
                    in AgentProviderFactory.DEEPSEEK_UNVERSIONED_ALIASES
                )
            )
        ):
            invalid_fields.append("model")

        if not AgentProviderFactory._valid_remote_base_url(cfg["base_url"]):
            invalid_fields.append("base_url")
        if cfg["deepseek_strict_tools"]:
            invalid_fields.append("deepseek_strict_tools")
        if require_context:
            if context is None:
                invalid_fields.append("agent_context")
            elif tool_registry is None:
                invalid_fields.append("tool_registry")
        if invalid_fields:
            raise ProviderConfigurationError(invalid_fields)

    @staticmethod
    def _assemble_provider(
        cfg: dict[str, Any],
        *,
        http_client: Any,
        context: AgentContext | None,
        budget_override: dict[str, float] | None,
        tool_registry: AgentToolRegistry | None,
    ) -> AgentProvider:
        from bridle.agent.providers.deepseek_agent_provider import DeepSeekAgentProvider
        from bridle.agent.providers.openai_client import HttpOpenAICompatibleClient

        client = HttpOpenAICompatibleClient(
            api_key=cfg["api_key"],
            base_url=cfg["base_url"],
            http_client=http_client,
            provider=cfg["provider"],
        )
        sandbox = (
            context.tool_capabilities.get("sandbox", {})
            if context is not None and context.tool_capabilities
            else {}
        )
        override = budget_override or {}
        provider = DeepSeekAgentProvider(
            client=client,
            model=cfg["model"],
            max_wall_seconds=float(
                override.get(
                    "max_wall_seconds",
                    cfg["deepseek_max_wall_seconds"],
                )
            ),
            registry=tool_registry,
            strict_tools=cfg["deepseek_strict_tools"],
            timeout_seconds=float(cfg["timeout_seconds"]),
            run_id=str(sandbox.get("run_id")) if sandbox.get("run_id") is not None else None,
            node_id=str(sandbox.get("node_id")) if sandbox.get("node_id") is not None else None,
        )
        provider.name = cfg["provider"]
        return provider

    @staticmethod
    def _proxy_configuration() -> tuple[str | None, str]:
        explicit = os.getenv("BRIDLE_AGENT_PROXY", "").strip()
        if explicit:
            return explicit, "explicit"
        for variable in (
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
        ):
            value = os.getenv(variable, "").strip()
            if value:
                return value, "standard"
        return None, "none"

    @staticmethod
    def _strict_tools_requested() -> bool:
        raw = os.getenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "").strip().casefold()
        return raw not in {"", "0", "false", "no"}

    @staticmethod
    def _valid_remote_base_url(value: str) -> bool:
        if not value:
            return False
        try:
            parsed = urlsplit(value)
            hostname = parsed.hostname
        except ValueError:
            return False
        if parsed.scheme not in {"http", "https"} or not hostname:
            return False
        normalized_host = hostname.rstrip(".").casefold()
        if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
            return False
        try:
            return not ipaddress.ip_address(normalized_host).is_loopback
        except ValueError:
            return True

    @staticmethod
    def _positive_number_from_env(
        env_name: str,
        default: int | float,
        converter: type[int] | type[float],
        field_name: str,
        invalid_fields: list[str],
    ) -> int | float:
        raw = os.getenv(env_name)
        if raw is None:
            return default
        try:
            value = converter(raw)
        except (TypeError, ValueError):
            invalid_fields.append(field_name)
            return default
        if value <= 0:
            invalid_fields.append(field_name)
            return default
        return value

    @staticmethod
    def _log_configuration(
        status: str,
        *,
        provider: str,
        operation: str,
        error_code: str | None = None,
        invalid_fields: tuple[str, ...] = (),
        readiness_config: dict[str, Any] | None = None,
    ) -> None:
        action = f"agent_provider_configuration_{status}"
        safe_provider = (
            provider
            if provider in AgentProviderFactory.SUPPORTED_PROVIDERS
            else "missing_or_invalid"
        )
        detail: dict[str, Any] = {
            "operation": operation,
            "provider": safe_provider,
        }
        if readiness_config is not None:
            try:
                base_host = urlsplit(readiness_config["base_url"]).hostname
            except (TypeError, ValueError):
                base_host = None
            detail.update(
                {
                    "model": readiness_config["model"],
                    "base_host": base_host,
                    "proxy_mode": readiness_config["proxy_mode"],
                }
            )
        if error_code is not None:
            detail["error_code"] = error_code
        if invalid_fields:
            detail["invalid_fields"] = list(invalid_fields)
        log = logger.error if status == "failed" else logger.info
        log(
            action,
            extra={
                "action": action,
                "status": status,
                "detail": detail,
            },
        )

