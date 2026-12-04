"""Tests for the polling coordinator's IP self-healing."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ewpe_smart.const import (
    CONF_HOST,
    CONF_KEY,
    CONF_MAC,
    CONF_NAME,
    DOMAIN,
    MAX_FAILED_POLLS,
)
from custom_components.ewpe_smart.coordinator import EwpeCoordinator
from custom_components.ewpe_smart.device import EwpeDevice, EwpeError
from custom_components.ewpe_smart.protocol import EwpeConnectionError, EwpeTimeout

MAC = "AA:BB:CC:DD:EE:FF"


class _FakePing:
    def __init__(self, out: bytes, returncode: int) -> None:
        self.out = out
        self.returncode = returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return self.out, b""


def _ping_exec(out: bytes, returncode: int) -> AsyncMock:
    return AsyncMock(return_value=_FakePing(out, returncode))


@pytest.fixture(autouse=True)
def no_real_ping():
    with patch("asyncio.create_subprocess_exec", _ping_exec(b"", 1)) as exec_mock:
        yield exec_mock


def _coordinator(hass: HomeAssistant) -> EwpeCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        data={
            CONF_HOST: "192.168.1.10",
            CONF_MAC: MAC,
            CONF_KEY: "abcdefghijklmnop",
            CONF_NAME: "Living room AC",
        },
    )
    entry.add_to_hass(hass)
    device = EwpeDevice(
        host="192.168.1.10", mac=MAC, name="Living room AC", key=b"abcdefghijklmnop"
    )
    return EwpeCoordinator(hass, entry, device, 30)


def _status_that_fails_on(host: str, error: type[EwpeError] = EwpeTimeout):
    async def get_status(self: EwpeDevice, cols=None):  # noqa: ANN001
        if self.host == host:
            raise error(f"Cannot reach {self.host}")
        return {"Pow": 1}

    return get_status


@pytest.mark.asyncio
async def test_timeout_follows_device_to_new_ip(hass: HomeAssistant) -> None:
    """A moved device is found by MAC, and the new IP is stored on the entry."""
    coordinator = _coordinator(hass)
    scan_result = [{"cid": MAC, "address": "192.168.1.55", "name": "Living room AC"}]

    with (
        patch.object(EwpeDevice, "get_status", _status_that_fails_on("192.168.1.10")),
        patch(
            "custom_components.ewpe_smart.coordinator.scan",
            new=AsyncMock(return_value=scan_result),
        ),
    ):
        data = await coordinator._async_update_data()

    assert data == {"Pow": 1}
    assert coordinator.device.host == "192.168.1.55"
    assert coordinator.config_entry.data[CONF_HOST] == "192.168.1.55"


@pytest.mark.asyncio
async def test_timeout_without_rediscovery_fails(hass: HomeAssistant) -> None:
    """A device that answers no scan leaves the stored IP untouched."""
    coordinator = _coordinator(hass)

    with (
        patch.object(EwpeDevice, "get_status", _status_that_fails_on("192.168.1.10")),
        patch(
            "custom_components.ewpe_smart.coordinator.scan",
            new=AsyncMock(
                return_value=[{"cid": "11:22:33:44:55:66", "address": "1.2.3.4"}]
            ),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    assert coordinator.device.host == "192.168.1.10"
    assert coordinator.config_entry.data[CONF_HOST] == "192.168.1.10"


@pytest.mark.asyncio
async def test_icmp_unreachable_also_triggers_rediscovery(hass: HomeAssistant) -> None:
    """A stale IP answering with ICMP unreachable is a move, not a dead device."""
    coordinator = _coordinator(hass)
    scan_result = [{"cid": MAC, "address": "192.168.1.55", "name": "Living room AC"}]

    with (
        patch.object(
            EwpeDevice,
            "get_status",
            _status_that_fails_on("192.168.1.10", EwpeConnectionError),
        ),
        patch(
            "custom_components.ewpe_smart.coordinator.scan",
            new=AsyncMock(return_value=scan_result),
        ),
    ):
        data = await coordinator._async_update_data()

    assert data == {"Pow": 1}
    assert coordinator.config_entry.data[CONF_HOST] == "192.168.1.55"


@pytest.mark.asyncio
async def test_short_gap_keeps_last_state(hass: HomeAssistant) -> None:
    """Polls that fail fewer than MAX_FAILED_POLLS times in a row keep the data."""
    coordinator = _coordinator(hass)
    coordinator.data = {"Pow": 1}
    fail = AsyncMock(side_effect=UpdateFailed("No reply"))

    with patch.object(coordinator, "_fetch_status", fail):
        for _ in range(MAX_FAILED_POLLS - 1):
            assert await coordinator._async_update_data() == {"Pow": 1}
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_success_resets_failed_poll_count(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    coordinator.data = {"Pow": 1}
    fetch = AsyncMock(
        side_effect=[UpdateFailed("x")] * (MAX_FAILED_POLLS - 1)
        + [{"Pow": 0}]
        + [UpdateFailed("x")] * (MAX_FAILED_POLLS - 1)
    )

    with patch.object(coordinator, "_fetch_status", fetch):
        for _ in range(MAX_FAILED_POLLS - 1):
            await coordinator._async_update_data()
        assert await coordinator._async_update_data() == {"Pow": 0}
        coordinator.data = {"Pow": 0}
        for _ in range(MAX_FAILED_POLLS - 1):
            assert await coordinator._async_update_data() == {"Pow": 0}


@pytest.mark.asyncio
async def test_first_poll_failure_is_not_hidden(hass: HomeAssistant) -> None:
    """Without earlier data there is nothing to keep, so setup still fails."""
    coordinator = _coordinator(hass)

    with (
        patch.object(
            coordinator, "_fetch_status", AsyncMock(side_effect=UpdateFailed("x"))
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_failure_reports_ping_reply(hass: HomeAssistant) -> None:
    """The final failure says whether the unit still answers ping."""
    coordinator = _coordinator(hass)
    out = b"64 bytes from 192.168.1.10: seq=0 ttl=255 time=31.430 ms\n"

    with (
        patch("asyncio.create_subprocess_exec", _ping_exec(out, 0)),
        patch.object(
            coordinator,
            "_fetch_status",
            AsyncMock(side_effect=UpdateFailed("No reply")),
        ),
        pytest.raises(UpdateFailed, match=r"answers ping in 31.430 ms"),
    ):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_ping_without_reply_or_binary(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    assert await coordinator._ping() == "no ping reply"

    with patch(
        "asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError)
    ):
        assert await coordinator._ping() == "ping not available"
