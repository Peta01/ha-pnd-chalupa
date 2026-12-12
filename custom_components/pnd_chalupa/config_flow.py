"""Konfigurace přes UI: e-mail + heslo do PND, číslo elektroměru, historie od."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_NAME, CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    DateSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .const import CONF_ELM, CONF_HISTORY_FROM, DEFAULT_HISTORY_DAYS, DOMAIN
from .pnd import PndAuthError, PndClient, PndError

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
EMAIL = TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL))


class PndConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1
    _error_detail = ""

    async def _validate(self, username: str, password: str, elm: str | None) -> dict[str, str]:
        self._error_detail = ""
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar())
        try:
            client = PndClient(session, username, password)
            await client.login()
            if elm is not None and not await self._elm_exists(client, elm):
                return {CONF_ELM: "elm_not_found"}
        except PndAuthError:
            return {"base": "invalid_auth"}
        except (PndError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("PND: ověření přihlášení selhalo: %r", err)
            self._error_detail = repr(err)
            return {"base": "cannot_connect"}
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("PND: neočekávaná chyba při ověření")
            self._error_detail = repr(err)
            return {"base": "unknown"}
        finally:
            session.detach()  # sdílený konektor HA se nezavírá
        return {}

    async def _elm_exists(self, client: PndClient, elm: str) -> bool:
        """ELM v definici účtu; když definice nejde načíst, zkusit stáhnout data."""
        try:
            return elm in str(await client.definition())
        except PndError as err:
            _LOGGER.warning("PND: definici účtu nelze načíst (%s), ověřuji ELM daty", err)
        day = date.today() - timedelta(days=3)
        payload = await client.fetch_raw(elm, day, day + timedelta(days=1))
        return bool(payload.get("hasData"))

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            elm = user_input[CONF_ELM].strip()
            await self.async_set_unique_id(elm)
            self._abort_if_unique_id_configured()
            errors = await self._validate(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD], elm)
            if not errors:
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={**user_input, CONF_ELM: elm},
                )

        default_from = (dt_util.now().date() - timedelta(days=DEFAULT_HISTORY_DAYS)).isoformat()
        schema = vol.Schema({
            vol.Required(CONF_NAME, default="Chalupa"): str,
            vol.Required(CONF_USERNAME): EMAIL,
            vol.Required(CONF_PASSWORD): PASSWORD,
            vol.Required(CONF_ELM): str,
            vol.Required(CONF_HISTORY_FROM, default=default_from): DateSelector(),
        })
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={"error": self._error_detail},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._validate(
                entry.data[CONF_USERNAME], user_input[CONF_PASSWORD], None)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD}),
            description_placeholders={"username": entry.data[CONF_USERNAME],
                                      "error": self._error_detail},
            errors=errors,
        )
