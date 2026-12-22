"""The Setup Codes integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_SHOW_IN_SIDEBAR,
    DEFAULT_SHOW_IN_SIDEBAR,
    DOMAIN,
)
from .manager import SetupCodesManager
from .panel import async_register_panel, async_register_static, async_unregister_panel
from .store import SetupCodesStore
from .websocket_api import async_register as async_register_websocket

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type SetupCodesConfigEntry = ConfigEntry


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    await async_register_static(hass)
    async_register_websocket(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SetupCodesConfigEntry) -> bool:
    store = SetupCodesStore(hass)
    manager = SetupCodesManager(hass, store)
    hass.data[DOMAIN] = manager

    show_in_sidebar = entry.options.get(CONF_SHOW_IN_SIDEBAR, DEFAULT_SHOW_IN_SIDEBAR)
    await async_register_panel(hass, show_in_sidebar=show_in_sidebar)
    await manager.async_setup()

    def _remove_data() -> None:
        hass.data.pop(DOMAIN, None)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(manager.async_unload)
    entry.async_on_unload(_remove_data)
    entry.async_on_unload(lambda: async_unregister_panel(hass))
    _LOGGER.debug("Setup Codes is set up")
    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: SetupCodesConfigEntry
) -> None:
    """Re-scan and update panel visibility when options change."""
    show_in_sidebar = entry.options.get(CONF_SHOW_IN_SIDEBAR, DEFAULT_SHOW_IN_SIDEBAR)
    await async_register_panel(hass, show_in_sidebar=show_in_sidebar)
    manager = hass.data.get(DOMAIN)
    if manager is not None:
        await manager.async_sync()


async def async_unload_entry(hass: HomeAssistant, entry: SetupCodesConfigEntry) -> bool:
    return True
