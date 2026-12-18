"""Tests for the v2 system-log ``categories`` filter chosen by UniFiAlertsCoordinator.

The coordinator sends a filter only when every enabled category has
field-confirmed enums in SYSTEM_LOG_FILTER_ENUMS, and retries once unfiltered
when the controller rejects it. Request bodies and pagination are covered
against a real client in tests/unit/unifi_client/test_v2_category_filter.py.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.unifi_alerts.const import (
    ALL_CATEGORIES,
    CATEGORY_NETWORK_CLIENT,
    CATEGORY_NETWORK_DEVICE,
    CATEGORY_NETWORK_WAN,
    CATEGORY_POWER,
    CATEGORY_SECURITY_FIREWALL,
    CATEGORY_SECURITY_HONEYPOT,
    CATEGORY_SECURITY_THREAT,
    SYSTEM_LOG_CATEGORY_FALLBACK,
    SYSTEM_LOG_FILTER_ENUMS,
    SYSTEM_LOG_KEY_TO_CATEGORY,
    UNIFI_KEY_TO_CATEGORY,
)
from custom_components.unifi_alerts.unifi_auth import CannotConnectError, InvalidAuthError
from custom_components.unifi_alerts.unifi_client import SystemLogFilterRejectedError

from .conftest import make_full_coordinator, make_hass_and_client

UNMAPPED_CATEGORIES = [
    CATEGORY_NETWORK_CLIENT,
    CATEGORY_SECURITY_FIREWALL,
    CATEGORY_SECURITY_HONEYPOT,
    CATEGORY_POWER,
]

# Every v2 `category` enum value UniFi Network 11.1.61 accepts, from the list
# its HTTP 400 response gives for an unknown value. A snapshot of one firmware,
# not a compatibility claim.
ACCEPTED_V2_ENUMS = frozenset(
    {
        "SECURITY",
        "UNIFI_DEVICES",
        "SOFTWARE_UPDATES",
        "VPN",
        "POWER",
        "UNIFI_ETHERNET_PORTS",
        "CLIENT_DEVICES",
        "UNKNOWN",
        "AUDIT",
        "INTERNET_AND_WAN",
    }
)

# Reviewed inventory: the exact keys whose source enum was checked when their
# category was added to SYSTEM_LOG_FILTER_ENUMS. A key added to one of these
# categories must be checked the same way (does it arrive under the
# category's enums?) before it is added here.
REVIEWED_FILTERED_KEYS = {
    CATEGORY_SECURITY_THREAT: {
        "THREAT_BLOCKED_KNOWN_DESTINATION_CLIENT",
        "THREAT_BLOCKED_KNOWN_SOURCE_IP",
        "THREAT_BLOCKED_KNOWN_DESTINATION_IP",
        "THREAT_BLOCKED",
        "THREAT_DETECTED",
        "IDS_ALERT",
        "IPS_ALERT",
    },
    CATEGORY_NETWORK_WAN: {
        "WAN_TRANSITION",
        "WAN_FAILOVER",
        "WAN_DISCONNECTED",
        "WAN_CONNECTED",
        "INTERNET_UNREACHABLE",
        "INTERNET_RESTORED",
    },
    CATEGORY_NETWORK_DEVICE: {
        "DEVICE_DISCONNECTED",
        "DEVICE_CONNECTED",
        "DEVICE_LOST_CONTACT",
        "DEVICE_ADOPTED",
        "DEVICE_RESTARTED",
        "DEVICE_UPGRADED",
        "AP_DISCONNECTED",
        "AP_CONNECTED",
        "SWITCH_DISCONNECTED",
        "SWITCH_CONNECTED",
        "GATEWAY_DISCONNECTED",
        "GATEWAY_CONNECTED",
    },
}


def _v2_coordinator(enabled: list[str]):
    hass, client = make_hass_and_client()
    client.probe_system_log_endpoint = AsyncMock(return_value=True)
    return make_full_coordinator(hass, client, enabled=enabled), client


def _sent_categories(client) -> list[frozenset[str] | None]:
    return [c.kwargs.get("categories") for c in client.fetch_system_log_alarms.await_args_list]


class TestFilterSelection:
    """Which enums the coordinator asks for, given the enabled categories."""

    @pytest.mark.parametrize(
        ("category", "expected"),
        [
            (CATEGORY_SECURITY_THREAT, {"SECURITY"}),
            (CATEGORY_NETWORK_WAN, {"INTERNET_AND_WAN", "VPN"}),
            (CATEGORY_NETWORK_DEVICE, {"UNIFI_DEVICES", "SOFTWARE_UPDATES"}),
        ],
        ids=["threat", "wan", "device"],
    )
    @pytest.mark.asyncio
    async def test_mapped_category_alone_sends_its_enums(self, category, expected):
        coord, client = _v2_coordinator([category])
        await coord._async_update_data()
        assert _sent_categories(client) == [frozenset(expected)]

    @pytest.mark.asyncio
    async def test_all_mapped_categories_send_the_union(self):
        coord, client = _v2_coordinator(
            [CATEGORY_SECURITY_THREAT, CATEGORY_NETWORK_WAN, CATEGORY_NETWORK_DEVICE]
        )
        await coord._async_update_data()
        assert _sent_categories(client) == [
            frozenset({"SECURITY", "INTERNET_AND_WAN", "VPN", "UNIFI_DEVICES", "SOFTWARE_UPDATES"})
        ]

    @pytest.mark.parametrize("unmapped", UNMAPPED_CATEGORIES)
    @pytest.mark.parametrize("with_threat", [False, True], ids=["alone", "with_threat"])
    @pytest.mark.asyncio
    async def test_any_unmapped_category_disables_the_filter(self, unmapped, with_threat):
        enabled = [unmapped, CATEGORY_SECURITY_THREAT] if with_threat else [unmapped]
        coord, client = _v2_coordinator(enabled)
        await coord._async_update_data()
        assert _sent_categories(client) == [None]

    @pytest.mark.asyncio
    async def test_all_categories_enabled_sends_no_filter(self):
        coord, client = _v2_coordinator(list(ALL_CATEGORIES))
        await coord._async_update_data()
        assert _sent_categories(client) == [None]

    @pytest.mark.asyncio
    async def test_no_categories_enabled_sends_no_filter(self):
        """An empty selection must not become an empty filter, which matches nothing."""
        coord, client = _v2_coordinator([])
        await coord._async_update_data()
        assert _sent_categories(client) == [None]

    @pytest.mark.asyncio
    async def test_overlapping_enums_are_deduplicated(self):
        overlapping = {
            CATEGORY_SECURITY_THREAT: frozenset({"SECURITY"}),
            CATEGORY_SECURITY_FIREWALL: frozenset({"SECURITY", "CLIENT_DEVICES"}),
        }
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT, CATEGORY_SECURITY_FIREWALL])
        with patch.dict(
            "custom_components.unifi_alerts.coordinator.SYSTEM_LOG_FILTER_ENUMS",
            overlapping,
            clear=True,
        ):
            await coord._async_update_data()
        assert _sent_categories(client) == [frozenset({"SECURITY", "CLIENT_DEVICES"})]

    @pytest.mark.asyncio
    async def test_filter_applies_on_the_forced_v2_path(self):
        """Legacy confirmed dead and probe not positive: v2 is forced, and still filtered."""
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        client.probe_system_log_endpoint = AsyncMock(return_value=False)
        client.legacy_alarm_endpoint_confirmed_unavailable.return_value = True
        await coord._async_update_data()
        client.categorise_alarms.assert_not_awaited()
        assert _sent_categories(client) == [frozenset({"SECURITY"})]

    @pytest.mark.asyncio
    async def test_filter_is_sent_alongside_the_unchanged_watermark(self):
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        watermark = datetime.now(UTC) - timedelta(hours=2)
        coord.get_category_state(CATEGORY_SECURITY_THREAT).last_cleared_at = watermark
        await coord._async_update_data()
        client.fetch_system_log_alarms.assert_awaited_once_with(
            "default", since=watermark, categories=frozenset({"SECURITY"})
        )


class TestFilterRejection:
    """A filtered HTTP 400 is retried unfiltered; the rejection is remembered only on success."""

    @pytest.mark.asyncio
    async def test_rejected_filter_retries_unfiltered_and_is_remembered(self, caplog):
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        watermark = datetime.now(UTC) - timedelta(hours=2)
        coord.get_category_state(CATEGORY_SECURITY_THREAT).last_cleared_at = watermark
        client.fetch_system_log_alarms.side_effect = [SystemLogFilterRejectedError("400"), [], []]

        with caplog.at_level(logging.WARNING):
            await coord._async_update_data()
            await coord._async_update_data()

        assert client.fetch_system_log_alarms.await_args_list == [
            call("default", since=watermark, categories=frozenset({"SECURITY"})),
            call("default", since=watermark),
            call("default", since=watermark, categories=None),
        ]
        warnings = [r for r in caplog.records if "rejected a filtered system-log" in r.message]
        assert len(warnings) == 1
        assert "['SECURITY']" in warnings[0].message
        assert "reloaded" in warnings[0].message

    @pytest.mark.asyncio
    async def test_failed_retry_propagates_and_filter_is_tried_again(self):
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        client.fetch_system_log_alarms.side_effect = [
            SystemLogFilterRejectedError("400"),
            CannotConnectError("HTTP 400"),
            [],
        ]

        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        await coord._async_update_data()

        assert _sent_categories(client) == [frozenset({"SECURITY"}), None, frozenset({"SECURITY"})]

    @pytest.mark.asyncio
    async def test_auth_failure_on_retry_raises_reauth_and_filter_is_kept(self):
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        client.fetch_system_log_alarms.side_effect = [
            SystemLogFilterRejectedError("400"),
            InvalidAuthError("401"),
            [],
        ]

        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()
        await coord._async_update_data()

        assert _sent_categories(client)[-1] == frozenset({"SECURITY"})

    @pytest.mark.parametrize(
        ("error", "raised"),
        [
            (CannotConnectError("HTTP 500"), UpdateFailed),
            (CannotConnectError("TimeoutError"), UpdateFailed),
            (InvalidAuthError("401"), ConfigEntryAuthFailed),
        ],
        ids=["server_error", "timeout", "auth"],
    )
    @pytest.mark.asyncio
    async def test_other_errors_never_trigger_the_retry(self, error, raised):
        coord, client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        client.fetch_system_log_alarms.side_effect = error

        with pytest.raises(raised):
            await coord._async_update_data()

        client.fetch_system_log_alarms.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_new_coordinator_tries_the_filter_again(self):
        first, first_client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        first_client.fetch_system_log_alarms.side_effect = [
            SystemLogFilterRejectedError("400"),
            [],
        ]
        await first._async_update_data()

        second, second_client = _v2_coordinator([CATEGORY_SECURITY_THREAT])
        await second._async_update_data()

        assert _sent_categories(second_client) == [frozenset({"SECURITY"})]


class TestFilterMapInvariants:
    """Guards that keep SYSTEM_LOG_FILTER_ENUMS honest as the key maps grow."""

    def test_every_filtered_category_is_a_real_category(self):
        assert set(SYSTEM_LOG_FILTER_ENUMS) <= set(ALL_CATEGORIES)

    def test_every_enum_is_one_the_controller_accepts(self):
        for enums in SYSTEM_LOG_FILTER_ENUMS.values():
            assert enums
            assert enums <= ACCEPTED_V2_ENUMS

    def test_fallback_enums_are_covered(self):
        """An enum that falls back to a filtered category must be in its filter."""
        for enum, category in SYSTEM_LOG_CATEGORY_FALLBACK.items():
            if category in SYSTEM_LOG_FILTER_ENUMS:
                assert enum in SYSTEM_LOG_FILTER_ENUMS[category], (enum, category)

    def test_legacy_prefixes_cannot_match_v2_keys(self):
        """The coverage argument relies on v2 keys never matching a legacy EVT_ prefix."""
        assert all(prefix.startswith("EVT_") for prefix in UNIFI_KEY_TO_CATEGORY)

    def test_exact_keys_of_filtered_categories_were_reviewed(self):
        """Adding an exact key to a filtered category fails here until its source enum is checked.

        Exact keys win over the event's enum, so a key filed under an enum
        outside the category's filter would be silently dropped by the filter.
        """
        for category in SYSTEM_LOG_FILTER_ENUMS:
            mapped = {k for k, v in SYSTEM_LOG_KEY_TO_CATEGORY.items() if v == category}
            assert mapped == REVIEWED_FILTERED_KEYS.get(category, set()), category
