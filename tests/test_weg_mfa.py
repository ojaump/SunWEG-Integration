"""Tests for SunWEG accounts with two-step verification.

The API is faked at the HTTP boundary, so the client, the flow and the entry
setup all run for real.
"""

import base64
import json
import re
import time

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.sunweg.const import (
    CONF_PLANTS,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    DOMAIN,
    PROVIDER_WEG,
)
from custom_components.sunweg.diagnostics import async_get_config_entry_diagnostics
from custom_components.sunweg.weg.const import API_BASE

from .conftest import PLANT_FIXTURE, PLANT_ID

CREDS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"}
CODE = "123456"


class FakeApi:
    """Answers the way api.sunweg.net does."""

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register the endpoints."""
        self.logins: list[dict] = []
        self.mfa = True
        self.terms = False
        self.reject_token = False
        aioclient_mock.post(f"{API_BASE}/login/autenticacao", side_effect=self._login)
        aioclient_mock.get(re.compile(f"{API_BASE}/.*"), side_effect=self._get)

    async def _login(self, method, url, data) -> AiohttpClientMockResponse:
        self.logins.append(data)
        code = data.get("mfaCode")
        if data["senha"] != CREDS[CONF_PASSWORD]:
            body = {"success": False, "erro": "invalido"}
        elif self.terms:
            body = {"success": False, "aceitar_termos": True}
        elif self.mfa and not code:
            body = {"success": False, "mfa_required": True}
        elif self.mfa and code != CODE:
            body = {"success": False, "erro": "mfa_invalid_code"}
        else:
            claims = json.dumps({"exp": time.time() + 86400}).encode()
            payload = base64.urlsafe_b64encode(claims).decode().rstrip("=")
            body = {
                "success": True,
                "token": f"header.{payload}.signature",
                "usuario": {"id": 15510},
            }
        return AiohttpClientMockResponse(method, url, json=body)

    async def _get(self, method, url, data) -> AiohttpClientMockResponse:
        if self.reject_token:
            return AiohttpClientMockResponse(method, url, status=401)
        body = PLANT_FIXTURE
        if "getdadosresumo" in str(url):
            body = {"usinas": [{"id": PLANT_ID, "nome": "Granja 03"}]}
        return AiohttpClientMockResponse(method, url, json=body)


@pytest.fixture
def api(aioclient_mock: AiohttpClientMocker) -> FakeApi:
    """Fake the SunWEG API."""
    return FakeApi(aioclient_mock)


async def _sign_in(hass: HomeAssistant, creds: dict = CREDS) -> dict:
    """Start the flow, pick WEG and send the credentials."""
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": PROVIDER_WEG}
    )
    return await flow.async_configure(result["flow_id"], creds)


async def _set_up(hass: HomeAssistant):
    """Go through the whole flow and return the loaded entry."""
    flow = hass.config_entries.flow
    result = await _sign_in(hass)
    if result["step_id"] == "mfa":
        result = await flow.async_configure(result["flow_id"], {"code": CODE})
    assert result["step_id"] == "plants"
    result = await flow.async_configure(
        result["flow_id"], {CONF_PLANTS: [str(PLANT_ID)], CONF_SCAN_INTERVAL: 300}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].state is ConfigEntryState.LOADED
    return result["result"]


async def test_session_survives_a_reload(hass: HomeAssistant, api: FakeApi) -> None:
    """The code is asked for once, not on every restart or options change."""
    entry = await _set_up(hass)
    assert [login.get("mfaCode") for login in api.logins] == [None, CODE]

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert not result["errors"]
    assert len(api.logins) == 2


async def test_wrong_code_can_be_retried(hass: HomeAssistant, api: FakeApi) -> None:
    """A wrong code is not reported as a wrong password."""
    result = await _sign_in(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": "000000"}
    )
    assert result["step_id"] == "mfa"
    assert result["errors"] == {"base": "invalid_code"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["step_id"] == "plants"


async def test_other_login_errors(hass: HomeAssistant, api: FakeApi) -> None:
    """A wrong password and pending terms keep their own messages."""
    result = await _sign_in(hass, {**CREDS, CONF_PASSWORD: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}

    api.terms = True
    result = await _sign_in(hass)
    assert result["errors"] == {"base": "terms_required"}


async def test_account_without_mfa_is_unchanged(
    hass: HomeAssistant, api: FakeApi
) -> None:
    """No code is asked for, no session is stored, and a dead token is renewed."""
    api.mfa = False
    entry = await _set_up(hass)
    assert CONF_TOKEN not in entry.data

    client = entry.runtime_data.client
    client._token = None
    logins = len(api.logins)
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert len(api.logins) == logins + 1


async def test_expired_session_starts_reauth(hass: HomeAssistant, api: FakeApi) -> None:
    """An expired session asks the user, without sending codes meanwhile."""
    entry = await _set_up(hass)
    logins = len(api.logins)

    api.reject_token = True
    for _ in range(3):
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
    assert len(api.logins) == logins

    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]

    # A blank password means the stored one.
    api.reject_token = False
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {})
    assert result["step_id"] == "mfa"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_after_mfa_is_turned_off(
    hass: HomeAssistant, api: FakeApi
) -> None:
    """The stored session is dropped once the account no longer needs it."""
    entry = await _set_up(hass)
    api.reject_token = True
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    api.reject_token = api.mfa = False
    flow = hass.config_entries.flow.async_progress()[0]
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] is None


async def test_diagnostics_redact_the_session(
    hass: HomeAssistant, api: FakeApi
) -> None:
    """The stored session is as sensitive as the password."""
    entry = await _set_up(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert entry.data[CONF_TOKEN] not in str(diagnostics)
