"""Offline service-routing tests using Home Assistant's DeviceEntry and service registry.

Run with Home Assistant and the integration's manifest requirement installed:
    python -m unittest discover -s tests
"""

from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components import toyota_na
from custom_components.toyota_na.const import COMMAND_MAP, DOMAIN, DOOR_LOCK, REFRESH

SINGLE_OWNER = hasattr(dr.DeviceEntry, "config_entry_id")


class TestVehicleServices(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config_dir = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(config_dir)
        self.registry = self.enterContext(patch.object(dr, "async_get")).return_value
        self.vehicle = SimpleNamespace(
            vin="test-vin",
            subscribed=True,
            send_command=AsyncMock(),
            poll_vehicle_refresh=AsyncMock(),
        )
        self.coordinator = SimpleNamespace(
            data=[self.vehicle],
            async_set_updated_data=Mock(),
            async_request_refresh=AsyncMock(),
        )
        self.hass.data[DOMAIN] = {"toyota": {"coordinator": self.coordinator}}
        await toyota_na.async_setup(self.hass, {})

    def device(self, owner="toyota", **kwargs):
        ownership = (
            {"config_entry_id": owner} if SINGLE_OWNER else {"config_entries": {owner}}
        )
        self.registry.async_get.return_value = dr.DeviceEntry(
            identifiers={(DOMAIN, self.vehicle.vin)}, **(ownership | kwargs)
        )

    async def call(self, action=DOOR_LOCK):
        await self.hass.services.async_call(
            DOMAIN, action, {"vehicle": "test-device"}, blocking=True
        )

    async def test_lock_uses_device_owner_without_deprecated_property(self):
        self.device()
        unrelated = AsyncMock()
        self.hass.data[DOMAIN]["other"] = {
            "coordinator": SimpleNamespace(
                data=[SimpleNamespace(vin=self.vehicle.vin, subscribed=True, send_command=unrelated)]
            )
        }
        if SINGLE_OWNER:
            self.enterContext(
                patch.object(
                    dr.DeviceEntry,
                    "config_entries",
                    create=True,
                    new_callable=PropertyMock,
                    side_effect=AssertionError("read the deprecated config_entries"),
                )
            )
        await self.call()
        self.vehicle.send_command.assert_awaited_once_with(COMMAND_MAP[DOOR_LOCK])
        unrelated.assert_not_awaited()

    async def test_unavailable_owner_does_not_use_another_account(self):
        self.device(owner="unloaded")
        self.hass.data[DOMAIN]["unloaded"] = {}
        await self.call()
        self.hass.data[DOMAIN]["unloaded"]["coordinator"] = SimpleNamespace(data=None)
        self.hass.config_entries = SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True)
        )
        await self.call()
        self.assertTrue(
            await toyota_na.async_unload_entry(
                self.hass, SimpleNamespace(entry_id="unloaded")
            )
        )
        await self.call()
        self.vehicle.send_command.assert_not_awaited()

    async def test_missing_domain_data_is_safe(self):
        self.device()
        self.hass.data.pop(DOMAIN)
        await self.call()
        self.vehicle.send_command.assert_not_awaited()

    async def test_refresh_still_updates_selected_coordinator(self):
        self.device()
        with patch.object(toyota_na, "asyncio") as clock:
            clock.sleep = AsyncMock()
            await self.call(REFRESH)
        self.vehicle.poll_vehicle_refresh.assert_awaited_once_with()
        self.coordinator.async_set_updated_data.assert_called_once_with(self.coordinator.data)
        self.coordinator.async_request_refresh.assert_awaited_once_with()
        self.vehicle.send_command.assert_not_awaited()

    @skipUnless(SINGLE_OWNER, "composites are only available on newer Home Assistant")
    async def test_composite_uses_loaded_toyota_entry_not_primary(self):
        self.device(owner="other", composite_subentries={"other": {None}, "toyota": {None}})
        await self.call()
        self.vehicle.send_command.assert_awaited_once_with(COMMAND_MAP[DOOR_LOCK])

    @skipUnless(not SINGLE_OWNER, "legacy devices can have multiple config entries")
    async def test_shared_device_uses_loaded_toyota_entry(self):
        self.device(config_entries={"other", "unloaded", "toyota"})
        await self.call()
        self.vehicle.send_command.assert_awaited_once_with(COMMAND_MAP[DOOR_LOCK])
