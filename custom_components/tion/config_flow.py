"""Config flow for the TION integration."""
from __future__ import annotations

import base64
import json
import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    Tokens,
    TionAuthError,
    TionError,
    login_check_confirmation_code,
    login_get_confirmation_code,
    login_get_token,
    refresh_tokens,
)
from .const import CONF_CAPTCHA, CONF_EMAIL, CONF_REFRESH_TOKEN, DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_REFRESH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_REFRESH_TOKEN): str,
    }
)

STEP_EMAIL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required("password"): str,
        vol.Required(CONF_CAPTCHA): str,
    }
)


def _token_subject(access_token: str) -> str | None:
    """Return the user id embedded in the access token, if any."""
    parts = access_token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:  # noqa: BLE001 - token may be opaque
        return None
    return claims.get("sub")


class TionConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TION."""

    VERSION = 1

    def __init__(self) -> None:
        self._tokens: Tokens | None = None
        self._email: str = ""
        self._email_token: Any = None
        self._challenge: str = ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["refresh_token", "email"])

    async def async_step_refresh_token(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            refresh_token = user_input[CONF_REFRESH_TOKEN].strip()
            session = async_get_clientsession(self.hass)
            try:
                tokens = await refresh_tokens(session, refresh_token)
            except TionAuthError:
                errors["base"] = "invalid_auth"
            except TionError:
                errors["base"] = "cannot_connect"
            else:
                return await self._async_create_entry(tokens)
        return self.async_show_form(
            step_id="refresh_token", data_schema=STEP_REFRESH_SCHEMA, errors=errors
        )

    async def async_step_email(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            try:
                email_token, challenge = await login_get_confirmation_code(
                    session,
                    user_input[CONF_EMAIL].strip(),
                    user_input["password"],
                    user_input[CONF_CAPTCHA].strip(),
                )
            except TionAuthError as err:
                errors["base"] = "invalid_captcha" if "aptcha" in str(err) else "invalid_auth"
            except TionError:
                errors["base"] = "cannot_connect"
            else:
                self._email = user_input[CONF_EMAIL].strip()
                self._email_token = email_token
                self._challenge = challenge
                return await self.async_step_confirmation_code()
        return self.async_show_form(
            step_id="email", data_schema=STEP_EMAIL_SCHEMA, errors=errors
        )

    async def async_step_confirmation_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            try:
                login_token, password_challenge = await login_check_confirmation_code(
                    session, self._email_token, self._challenge, user_input["confirmation_code"].strip()
                )
                tokens = await login_get_token(session, login_token, password_challenge)
            except TionAuthError:
                errors["base"] = "invalid_code"
            except TionError:
                errors["base"] = "cannot_connect"
            else:
                return await self._async_create_entry(tokens)
        return self.async_show_form(
            step_id="confirmation_code",
            data_schema=vol.Schema({vol.Required("confirmation_code"): str}),
            errors=errors,
        )

    async def _async_create_entry(self, tokens: Tokens) -> ConfigFlowResult:
        subject = _token_subject(tokens.access_token)
        if subject:
            await self.async_set_unique_id(subject)
            self._abort_if_unique_id_configured()
        title = self._email or "TION"
        return self.async_create_entry(
            title=title,
            data={CONF_EMAIL: self._email, **tokens.as_dict()},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Update the refresh token without removing the entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            try:
                tokens = await refresh_tokens(session, user_input[CONF_REFRESH_TOKEN].strip())
            except TionAuthError:
                errors["base"] = "invalid_auth"
            except TionError:
                errors["base"] = "cannot_connect"
            else:
                entry = self._get_reconfigure_entry()
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, **tokens.as_dict()}
                )
                return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure", data_schema=STEP_REFRESH_SCHEMA, errors=errors
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return TionOptionsFlow(config_entry)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            try:
                tokens = await refresh_tokens(session, user_input[CONF_REFRESH_TOKEN].strip())
            except TionAuthError:
                errors["base"] = "invalid_auth"
            except TionError:
                errors["base"] = "cannot_connect"
            else:
                entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, **tokens.as_dict()})
                return self.async_abort(reason="reauth_successful")
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=STEP_REFRESH_SCHEMA, errors=errors
        )


class TionOptionsFlow(config_entries.OptionsFlow):
    """Options for the TION integration."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        current = self.config_entry.options.get("scan_interval", 60)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional("scan_interval", default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=30, max=3600)
                    )
                }
            ),
        )
