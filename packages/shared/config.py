"""Runtime configuration.

Convention (Section 13): config over code. Model choices, provider bindings and
thresholds live here and are environment-overridable, never hardcoded at a call
site.
"""

from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Hosts that serve paid, hosted LLM APIs. Section 07 states the hard rule: all
# inference runs through self-hosted Ollama and application code must never call
# a paid AI API. Enforced at config load so a misconfigured deployment fails
# fast rather than silently billing an external vendor.
PAID_AI_HOSTS = (
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "api.cohere.ai",
    "api.mistral.ai",
    "api.together.xyz",
    "api.groq.com",
    "openai.azure.com",
    "bedrock-runtime",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KALO_", env_file=".env", extra="ignore"
    )

    environment: str = "dev"

    # --- data -------------------------------------------------------------
    database_url: str = "sqlite+pysqlite:///./kalo.db"

    # NFR-6: India-resident by default, region configurable.
    data_region: str = "ap-south-1"

    # --- AI (Section 07) --------------------------------------------------
    ollama_base_url: str = "http://localhost:11434"
    ollama_timeout_seconds: float = 120.0

    # Task -> model registry. Swapping a model is a config change (Section 07).
    ollama_model_reasoning: str = "qwen2.5:14b"
    ollama_model_routing: str = "qwen2.5:3b"
    ollama_model_content: str = "llama3.1:8b"
    ollama_model_embedding: str = "nomic-embed-text"

    # Langfuse is optional in dev; when unset, tracing degrades to structured logs.
    langfuse_host: str | None = None

    # --- channels (Module D) ---------------------------------------------
    # Provider bindings per channel. "console" is the dev adapter that records a
    # send without touching a network. FR-D6 allows swapping these without
    # rebuilding journeys.
    email_provider: str = "console"
    sms_provider: str = "console"
    whatsapp_provider: str = "console"

    smtp_host: str = "localhost"
    smtp_port: int = 25
    email_from: str = "no-reply@example.invalid"

    whatsapp_api_base: str = "https://graph.facebook.com/v21.0"
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""

    sms_gateway_url: str = "http://localhost:1401/send"
    sms_sender_id: str = "KALO"

    # --- guardrails and limits -------------------------------------------
    # FR-C6 / NFR-12: defaults are conservative; an org may tighten them.
    default_frequency_cap_per_day: int = 5
    default_agent_credit_limit: int = 10_000

    @field_validator("ollama_base_url")
    @classmethod
    def _must_not_be_paid_api(cls, value: str) -> str:
        lowered = value.lower()
        for host in PAID_AI_HOSTS:
            if host in lowered:
                raise ValueError(
                    f"ollama_base_url points at a paid AI API ({host}). "
                    "Section 07: all inference must run through self-hosted Ollama."
                )
        return value.rstrip("/")

    @property
    def model_registry(self) -> dict[str, str]:
        return {
            "reasoning": self.ollama_model_reasoning,
            "routing": self.ollama_model_routing,
            "content": self.ollama_model_content,
            "embedding": self.ollama_model_embedding,
        }


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def override_settings(**kwargs: object) -> Settings:
    """Replace the process-wide settings. Used by tests and by the CLI."""
    global _settings
    _settings = Settings(**kwargs)  # type: ignore[arg-type]
    return _settings


def reset_settings() -> None:
    global _settings
    _settings = None
