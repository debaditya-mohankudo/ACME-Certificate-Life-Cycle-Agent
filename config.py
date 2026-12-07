"""
Application configuration via Pydantic Settings.
All values can be overridden by environment variables or a .env file.
"""
from __future__ import annotations

import os
import warnings
from typing import List, Literal, Optional

from pydantic import field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from logger import logger

# CA providers that issue certificates no browser trusts. Startup warns whenever
# one is selected, so a test CA can never be mistaken for a production one — the
# same reason ACME_INSECURE warns. A private/enterprise CA reached through
# CA_PROVIDER='custom' is deliberately absent: it may well be the real one.
_TEST_CA_PROVIDERS: frozenset[str] = frozenset({"letsencrypt_staging"})


class _CommaFallbackMixin:
    """Return the raw string when JSON parsing fails.

    pydantic-settings ≥2.7 calls json.loads() on complex-typed fields
    (e.g. List[str]) before field_validators run.  A plain comma-separated
    value like ``api.example.com,shop.example.com`` is not valid JSON and
    raises SettingsError before the parse_domains validator can handle it.
    This mixin catches that ValueError and returns the raw string so the
    field_validator receives it and can split on commas as intended.
    """

    def prepare_field_value(self, field_name, field, value, value_is_complex):  # type: ignore[override]
        try:
            return super().prepare_field_value(field_name, field, value, value_is_complex)  # type: ignore[misc]
        except ValueError:
            return value


class _CSVEnvSource(_CommaFallbackMixin, EnvSettingsSource):
    pass


class _CSVDotEnvSource(_CommaFallbackMixin, DotEnvSettingsSource):
    pass


class Settings(BaseSettings):
    """Agent configuration: public-CA certificate issuance via ACME."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Storage ────────────────────────────────────────────────────────────
    CERT_STORE_PATH: str = "./certs"
    ACCOUNT_KEY_PATH: str = "./account.key"
    REVOCATION_MANIFEST_PATH: str = "./revocations"
    KEY_TYPE: Literal["rsa", "ecc"] = "rsa"
    DOMAIN_KEY_SIZE: int = 2048
    ECC_CURVE: Literal["secp256r1", "secp384r1", "secp521r1"] = "secp256r1"

    # ── LLM (renewal planner only — error_handler/reporter remain deterministic) ──
    LLM_DISABLED: bool = True   # Default: deterministic planner; set False to enable LLM
    # claude_cli shells to `claude -p --safe-mode --tools none` (reuses the caller's
    # existing Claude Code login) — no API key or `uv sync --extra llm-*` needed,
    # which is why it's the default once LLM_DISABLED=False.
    LLM_PROVIDER: Literal["anthropic", "openai", "ollama", "claude_cli"] = "claude_cli"
    ANTHROPIC_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    LLM_MODEL_PLANNER: str = "haiku"

    # ── Scheduling ─────────────────────────────────────────────────────────
    SCHEDULE_TIME: str = "06:00"

    # ── Retry / resilience ─────────────────────────────────────────────────
    MAX_RETRIES: int = 3

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            _CSVEnvSource(settings_cls),
            _CSVDotEnvSource(settings_cls),
            file_secret_settings,
        )

    @field_validator("KEY_TYPE", mode="before")
    @classmethod
    def validate_key_type(cls, v: str) -> str:
        """Normalize and validate supported certificate key types."""
        normalized = v.strip().lower()
        allowed = {"rsa", "ecc"}
        if normalized not in allowed:
            raise ValueError(f"KEY_TYPE must be one of {allowed}")
        return normalized

    @field_validator("LLM_DISABLED", mode="before")
    @classmethod
    def validate_llm_disabled(cls, v: object) -> bool:
        """Validate LLM_DISABLED is a boolean flag.

        Accepts truthy/falsy values and converts to bool: bool passthrough,
        common string forms (true/false/1/0/yes/no), and int-like values.
        """
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            lowered = v.strip().lower()
            if lowered in {"true", "1", "yes", "on"}:
                return True
            elif lowered in {"false", "0", "no", "off"}:
                return False
            else:
                raise ValueError(
                    f"LLM_DISABLED must be a boolean (true/false), got: {v!r}"
                )
        try:
            return bool(v)
        except Exception:
            raise ValueError(
                f"LLM_DISABLED must be a boolean, got: {type(v).__name__}"
            )

    @model_validator(mode="after")
    def validate_llm_available(self) -> "Settings":
        """If LLM is enabled, verify langchain packages are installed."""
        if not self.LLM_DISABLED:
            try:
                import langchain.chat_models  # noqa: F401
            except ImportError:
                raise ValueError(
                    "LLM_DISABLED=false but langchain is not installed. "
                    "Run: uv sync --extra llm-anthropic  (or llm-openai / llm-ollama)\n"
                    "Or set LLM_DISABLED=true in .env to run without LLM."
                )
        return self

    @model_validator(mode="after")
    def validate_key_type_settings(self) -> "Settings":
        """Validate key-type dependent settings for RSA and ECC."""
        if self.KEY_TYPE == "rsa" and self.DOMAIN_KEY_SIZE < 2048:
            raise ValueError("DOMAIN_KEY_SIZE must be >= 2048 when KEY_TYPE='rsa'")
        if self.KEY_TYPE == "ecc" and not self.ECC_CURVE:
            raise ValueError("ECC_CURVE must be set when KEY_TYPE='ecc'")
        return self

    # ── CA Provider ─────────────────────────────────────────────────────────
    # Default: letsencrypt_staging — the only preset that needs no EAB credentials
    # and no account setup, so a config that sets nothing but MANAGED_DOMAINS still
    # runs end to end. It is a *test* CA: the certificates it issues are not
    # browser-trusted, which log_resolved_settings warns about on every startup so
    # the default can never be mistaken for a production choice. Matches
    # .env.example, so the file users are told to copy agrees with the code.
    CA_PROVIDER: Literal[
        "digicert", "letsencrypt", "letsencrypt_staging", "zerossl", "sectigo", "custom"
    ] = "letsencrypt_staging"

    # ── ACME credentials (EAB — required for DigiCert, ZeroSSL, and Sectigo) ──────
    ACME_EAB_KEY_ID: str = ""
    ACME_EAB_HMAC_KEY: str = ""
    # Only consulted when CA_PROVIDER="custom"
    ACME_DIRECTORY_URL: str = ""

    # Operator-supplied finalize params (--optional-keys key:value ...),
    # validated at construction against acme.client._FINALIZE_PARAM_WHITELIST
    # for the active CA_PROVIDER. Disjoint by design from whatever a CA
    # subclass's _extra_finalize_params() sets — see
    # doc/design/DESIGN_CA_FINALIZE_PARAM_CUSTOMIZATION.md.
    OPTIONAL_FINALIZE_PARAMS: dict[str, str] = {}

    # ── Domain management ───────────────────────────────────────────────────
    MANAGED_DOMAINS: List[str] = []
    RENEWAL_THRESHOLD_DAYS: int = 30

    # ── HTTP-01 / DNS-01 Challenge ─────────────────────────────────────────
    HTTP_CHALLENGE_MODE: str = "standalone"   # "standalone" | "webroot" | "dns"
    HTTP_CHALLENGE_PORT: int = 80
    WEBROOT_PATH: Optional[str] = None

    # ── DNS-01 Challenge ───────────────────────────────────────────────────
    DNS_PROVIDER: Literal["cloudflare", "route53", "google"] = "cloudflare"
    DNS_PROPAGATION_WAIT_SECONDS: int = 60

    # Cloudflare
    CLOUDFLARE_API_TOKEN: str = ""
    CLOUDFLARE_ZONE_ID: str = ""         # optional; auto-discovered from domain if empty

    # Route53
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_REGION: str = "us-east-1"
    AWS_ROUTE53_HOSTED_ZONE_ID: str = "" # optional; auto-discovered if empty

    # Google Cloud DNS
    GOOGLE_PROJECT_ID: str = ""
    GOOGLE_APPLICATION_CREDENTIALS: str = "" # path to service account JSON
    GOOGLE_CLOUD_DNS_ZONE_NAME: str = ""     # GCP managed zone name

    # ── ACME TLS (for testing against Pebble / self-signed CAs) ───────────
    ACME_CA_BUNDLE: str = ""       # Path to CA cert bundle; empty = system default
    ACME_INSECURE: bool = False    # Skip TLS verification (never use in production)

    # ── Experimental PQC domain key (test-CA only) ─────────────────────────
    # No public DV CA accepts an ML-DSA-signed CSR via ACME yet. This flag only
    # unlocks acme.crypto.generate_mldsa_key() for exercising CSR generation
    # against a PQC-capable test CA (e.g. a patched Pebble); it must never be
    # set true against a production ACME_DIRECTORY_URL / CA_PROVIDER.
    EXPERIMENTAL_MLDSA_DOMAIN_KEY: bool = False

    @field_validator("MANAGED_DOMAINS", mode="before")
    @classmethod
    def parse_domains(cls, v: object) -> List[str]:
        """Accept comma-separated string or list."""
        if isinstance(v, str):
            return [d.strip() for d in v.split(",") if d.strip()]
        return v  # type: ignore[return-value]

    @field_validator("HTTP_CHALLENGE_MODE")
    @classmethod
    def validate_challenge_mode(cls, v: str) -> str:
        """Validate supported HTTP challenge mode values."""
        allowed = {"standalone", "webroot", "dns"}
        if v not in allowed:
            raise ValueError(f"HTTP_CHALLENGE_MODE must be one of {allowed}")
        return v

    @model_validator(mode="after")
    def validate_eab_credentials(self) -> "Settings":
        """Reject partial EAB configuration before any network call is made."""
        if self.CA_PROVIDER in {"digicert", "zerossl", "sectigo"}:
            key_set = bool(self.ACME_EAB_KEY_ID)
            hmac_set = bool(self.ACME_EAB_HMAC_KEY)
            if key_set != hmac_set:
                missing = "ACME_EAB_HMAC_KEY" if key_set else "ACME_EAB_KEY_ID"
                raise ValueError(
                    f"{missing} must be set when CA_PROVIDER='{self.CA_PROVIDER}'. "
                    f"Both ACME_EAB_KEY_ID and ACME_EAB_HMAC_KEY are required together."
                )
        return self

    @model_validator(mode="after")
    def validate_optional_finalize_params(self) -> "Settings":
        """Reject any --optional-keys entry not whitelisted for CA_PROVIDER, before any network call."""
        if not self.OPTIONAL_FINALIZE_PARAMS:
            return self
        from acme.client import _FINALIZE_PARAM_WHITELIST

        whitelist = _FINALIZE_PARAM_WHITELIST.get(self.CA_PROVIDER, frozenset())
        for key in self.OPTIONAL_FINALIZE_PARAMS:
            if key == "csr":
                raise ValueError(
                    "'csr' cannot be set via --optional-keys; finalize_order() always sets it."
                )
            if key not in whitelist:
                raise ValueError(
                    f"--optional-keys key {key!r} is not whitelisted for CA_PROVIDER={self.CA_PROVIDER!r}."
                )
        return self

    @model_validator(mode="after")
    def validate_webroot(self) -> "Settings":
        """Require WEBROOT_PATH when webroot challenge mode is selected."""
        if self.HTTP_CHALLENGE_MODE == "webroot" and not self.WEBROOT_PATH:
            raise ValueError(
                "WEBROOT_PATH must be set when HTTP_CHALLENGE_MODE='webroot'"
            )
        return self

    @model_validator(mode="after")
    def validate_dns_config(self) -> "Settings":
        """Validate required DNS provider settings for DNS-01 mode."""
        if self.HTTP_CHALLENGE_MODE != "dns":
            return self
        if self.DNS_PROVIDER == "cloudflare" and not self.CLOUDFLARE_API_TOKEN:
            raise ValueError(
                "CLOUDFLARE_API_TOKEN must be set when DNS_PROVIDER='cloudflare'"
            )
        if self.DNS_PROVIDER == "google" and not self.GOOGLE_PROJECT_ID:
            raise ValueError(
                "GOOGLE_PROJECT_ID must be set when DNS_PROVIDER='google'"
            )
        return self

    @model_validator(mode="after")
    def resolve_acme_directory(self) -> "Settings":
        """Resolve ACME directory URL from provider presets or custom value."""
        if any(os.environ.get(k) for k in (
            "DIGICERT_ACME_DIRECTORY", "DIGICERT_EAB_KEY_ID", "DIGICERT_EAB_HMAC_KEY"
        )):
            warnings.warn(
                "DIGICERT_ACME_DIRECTORY/DIGICERT_EAB_KEY_ID/DIGICERT_EAB_HMAC_KEY are deprecated. "
                "Use CA_PROVIDER + ACME_EAB_KEY_ID + ACME_EAB_HMAC_KEY instead.",
                DeprecationWarning,
                stacklevel=2,
            )

        _PRESETS = {
            "digicert":            "https://acme.digicert.com/v2/DV/directory",
            "letsencrypt":         "https://acme-v02.api.letsencrypt.org/directory",
            "letsencrypt_staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
            "zerossl":             "https://acme.zerossl.com/v2/DV90",
            "sectigo":             "https://acme.sectigo.com/v2/DV",
        }
        if self.CA_PROVIDER in _PRESETS:
            self.ACME_DIRECTORY_URL = _PRESETS[self.CA_PROVIDER]
        elif not self.ACME_DIRECTORY_URL:
            raise ValueError("ACME_DIRECTORY_URL must be set when CA_PROVIDER='custom'")
        return self

    @model_validator(mode="after")
    def log_resolved_settings(self) -> "Settings":
        """Log the resolved config once construction succeeds.

        Runs last (declaration order) so mode-dependent fields like
        ACME_DIRECTORY_URL are already resolved. Never logs secrets:
        EAB credentials, API keys, cloud provider tokens.
        """
        logger.info(
            "Settings resolved: mode=acme ca_provider=%s directory_url=%s "
            "managed_domains=%d challenge_mode=%s llm_disabled=%s llm_provider=%s",
            self.CA_PROVIDER, self.ACME_DIRECTORY_URL, len(self.MANAGED_DOMAINS),
            self.HTTP_CHALLENGE_MODE, self.LLM_DISABLED, self.LLM_PROVIDER,
        )
        if self.ACME_INSECURE:
            logger.warning(
                "ACME_INSECURE=true: TLS verification of the CA at %s is DISABLED. "
                "This is for local testing against a self-signed CA (Pebble) only "
                "and leaves ACME traffic open to interception — never use it in "
                "production.",
                self.ACME_DIRECTORY_URL,
            )
        if self.CA_PROVIDER in _TEST_CA_PROVIDERS:
            logger.warning(
                "CA_PROVIDER=%s is a TEST certificate authority: the certificates it "
                "issues are not browser-trusted. Set CA_PROVIDER=letsencrypt (or "
                "another production CA) in .env before serving real traffic.",
                self.CA_PROVIDER,
            )
        return self


# Module-level singleton — import and use everywhere.
settings = Settings()
