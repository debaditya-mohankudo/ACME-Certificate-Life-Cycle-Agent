"""
Test suite for MCP server security validations and exception handling.

Tests cover:
- CA provider validation
- ACME directory URL validation
- Exception handling in all tools
- No MCP revocation or test-cert generation tool; write tools take no CA override
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import mcp_server


class TestCAInputValidation:
    """Test CA provider and ACME directory URL validation."""

    def test_unknown_ca_provider_rejected(self, monkeypatch):
        """Verify unknown CA provider is rejected."""
        monkeypatch.setattr(mcp_server, "_temporary_settings_override", _noop_settings_override)
        monkeypatch.setattr(mcp_server, "_operation_lock", _noop_operation_lock)
        
        with pytest.raises(ValueError) as excinfo:
            mcp_server._resolve_ca_inputs(
                ca_input_mode="custom",
                ca_provider="evil-ca",
                acme_directory_url="https://example.com/acme/directory",
            )
        assert "evil-ca" not in str(excinfo.value)
        assert "custom, digicert" in str(excinfo.value)  # Shows valid choices

    def test_non_http_directory_url_rejected(self, monkeypatch):
        """Verify non-HTTP URLs are rejected."""
        with pytest.raises(ValueError) as excinfo:
            mcp_server._resolve_ca_inputs(
                ca_input_mode="custom",
                ca_provider="custom",
                acme_directory_url="file:///etc/passwd",
            )
        assert "http" in str(excinfo.value)

    def test_ftp_directory_url_rejected(self, monkeypatch):
        """Verify FTP URLs are rejected."""
        with pytest.raises(ValueError) as excinfo:
            mcp_server._resolve_ca_inputs(
                ca_input_mode="custom",
                ca_provider="custom",
                acme_directory_url="ftp://attacker.com/malicious",
            )
        assert "http" in str(excinfo.value)

    def test_valid_https_url_accepted(self):
        """Verify valid HTTPS URLs are accepted."""
        ca_provider, url = mcp_server._resolve_ca_inputs(
            ca_input_mode="custom",
            ca_provider="custom",
            acme_directory_url="https://example.com/acme/directory",
        )
        assert ca_provider == "custom"
        assert url == "https://example.com/acme/directory"

    def test_valid_http_url_accepted(self):
        """Verify valid HTTP URLs are accepted (for testing)."""
        ca_provider, url = mcp_server._resolve_ca_inputs(
            ca_input_mode="custom",
            ca_provider="custom",
            acme_directory_url="http://localhost:14000/dir",
        )
        assert ca_provider == "custom"
        assert url == "http://localhost:14000/dir"

    def test_known_ca_provider_accepted(self):
        """Verify known CA providers are accepted."""
        for provider in ["digicert", "letsencrypt", "letsencrypt_staging", "zerossl", "sectigo", "custom"]:
            ca_provider, url = mcp_server._resolve_ca_inputs(
                ca_input_mode="custom",
                ca_provider=provider,
                acme_directory_url="https://example.com/acme/directory",
            )
            assert ca_provider == provider

    def test_config_mode_ignores_custom_inputs(self):
        """Verify config mode ignores custom ca_provider and url."""
        ca_provider, url = mcp_server._resolve_ca_inputs(
            ca_input_mode="config",
            ca_provider="invalid-provider",  # Should be ignored
            acme_directory_url="file:///evil",  # Should be ignored
        )
        assert ca_provider is None
        assert url is None


class TestExceptionHandling:
    """Test exception handling in MCP tools."""

    def test_health_handles_exception(self, monkeypatch):
        """Verify health tool returns error dict on exception."""
        def raise_error(**kwargs):
            raise ValueError("Test error")
        
        monkeypatch.setattr(mcp_server, "_resolve_ca_inputs", raise_error)
        
        result = asyncio.run(mcp_server.health(ca_input_mode="config"))
        assert result["status"] == "failed"
        assert result["ok"] is False
        assert "error" in result
        assert isinstance(result["error"], str)

    def test_renew_once_handles_exception(self, monkeypatch):
        """Verify renew_once tool returns error dict on exception."""
        def raise_error(**kwargs):
            raise RuntimeError("Renewal failed")

        monkeypatch.setattr(mcp_server, "_run_renew_once", raise_error)
        monkeypatch.setattr(mcp_server, "_operation_lock", _noop_operation_lock)

        result = asyncio.run(mcp_server.renew_once())
        assert result["status"] == "failed"
        assert "error" in result


class TestIrreversibleActionsNotExposed:
    """An LLM client must not be able to revoke, nor redirect a write to another CA."""

    def test_no_revoke_tool_is_registered(self):
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert not {n for n in names if "revoke" in n.lower()}
        assert "renew_once" in names  # the listing itself works

    def test_no_test_cert_generation_tool_is_registered(self):
        """A generated cert is published into the live store, so no LLM client may trigger it."""
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert "generate_test_cert" not in names
        assert not hasattr(mcp_server, "generate_test_cert")

    def test_write_tools_take_no_ca_override(self):
        tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
        for name in ("renew_once",):
            props = tools[name].inputSchema.get("properties", {})
            assert not {"acme_directory_url", "ca_provider", "ca_input_mode"} & set(props), name

    def test_renew_once_uses_the_configured_settings(self, monkeypatch):
        import config

        seen = {}

        def fake_run(domains, checkpoint, settings=None):
            seen["settings"] = settings
            return {}

        monkeypatch.setattr(mcp_server, "_run_renew_once", fake_run)
        monkeypatch.setattr(mcp_server, "_operation_lock", _noop_operation_lock)
        result = asyncio.run(mcp_server.renew_once())
        assert result["status"] == "success"
        assert seen["settings"] is config.settings


# ============================================================================
# Test Fixtures & Helpers
# ============================================================================

async def _noop_operation_lock_async(*, required: bool):
    """Context manager that does nothing."""
    yield


from contextlib import asynccontextmanager

@asynccontextmanager
async def _noop_operation_lock(*, required: bool):
    """Async context manager that does nothing."""
    yield


from contextlib import contextmanager

@contextmanager
def _noop_settings_override(settings_override=None):
    """Context manager that does nothing."""
    yield
