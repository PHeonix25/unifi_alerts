"""Real UniFiClient + coordinator tests for the v2 system-log ``categories`` filter.

A fake controller registered on aioclient_mock applies the requested filter
the way UniFi Network does (OR across enums, newest first, total_page_count
computed after filtering), so these tests show the filter changing what the
coordinator sees rather than only the arguments it passes.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.unifi_alerts.const import (
    ALL_CATEGORIES,
    CATEGORY_NETWORK_CLIENT,
    CATEGORY_SECURITY_THREAT,
    CONF_CLEAR_TIMEOUT,
    CONF_ENABLED_CATEGORIES,
    CONF_POLL_INTERVAL,
    MAX_SYSTEM_LOG_PAGES,
    SYSTEM_LOG_PAGE_SIZE,
)
from custom_components.unifi_alerts.coordinator import UniFiAlertsCoordinator

from .conftest import find_calls, make_client, probe_url, queue_responses, system_log_url

CAP_WARNING = "v2 system-log page cap reached"


def _event(enum: str, key: str, age: timedelta, *, status: str = "NEW", text: str = "") -> dict:
    return {
        "category": enum,
        "key": key,
        "status": status,
        "timestamp": int((datetime.now(UTC) - age).timestamp() * 1000),
        "message_raw": text or key,
        "parameters": {},
        "severity": "HIGH",
    }


def _make_coordinator(aioclient_mock: AiohttpClientMocker, enabled: list[str]):
    hass = MagicMock()

    def _create_task(coro, **kwargs):
        coro.close()
        return MagicMock()

    hass.async_create_task = _create_task
    hass.async_create_background_task = _create_task
    client = make_client(aioclient_mock)
    config = {
        CONF_ENABLED_CATEGORIES: enabled,
        CONF_POLL_INTERVAL: 60,
        CONF_CLEAR_TIMEOUT: 30,
    }
    coord = UniFiAlertsCoordinator(hass, client, config, MagicMock(entry_id="test-entry"))
    coord.async_set_updated_data = MagicMock()
    return coord


def _serve_controller(aioclient_mock: AiohttpClientMocker, events: list[dict]) -> None:
    """Register a probe and a system-log/all that filters, orders and pages like the controller."""
    aioclient_mock.post(probe_url(), status=200, json={})

    async def _system_log(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        wanted = data.get("categories")
        matching = [e for e in events if wanted is None or e["category"] in wanted]
        matching.sort(key=lambda e: e["timestamp"], reverse=True)
        page = data["pageNumber"]
        start = page * data["pageSize"]
        body = {
            "data": matching[start : start + data["pageSize"]],
            "page_number": page,
            "total_element_count": len(matching),
            "total_page_count": math.ceil(len(matching) / data["pageSize"]),
        }
        return AiohttpClientMockResponse(method=method, url=url, json=body)

    aioclient_mock.post(system_log_url(), side_effect=_system_log)


def _threat_open_count(coord: UniFiAlertsCoordinator) -> int:
    return coord.get_category_state(CATEGORY_SECURITY_THREAT).open_count


class TestFilterReachesPastClientNoise:
    """With Threat alone enabled, client noise no longer uses up the page cap."""

    THREATS = 3

    def _events(self) -> list[dict]:
        # More client noise than the cap can page through, all newer than the threats.
        noise = [
            _event("CLIENT_DEVICES", "CLIENT_CONNECTED_WIRED_2", timedelta(seconds=30 * i))
            for i in range(SYSTEM_LOG_PAGE_SIZE * MAX_SYSTEM_LOG_PAGES + 50)
        ]
        threats = [
            _event("SECURITY", "THREAT_BLOCKED_V3", timedelta(hours=12, minutes=i))
            for i in range(self.THREATS)
        ]
        return noise + threats

    @pytest.mark.asyncio
    async def test_threat_only_counts_threats_beyond_the_old_reach(
        self, aioclient_mock: AiohttpClientMocker, caplog
    ):
        _serve_controller(aioclient_mock, self._events())
        coord = _make_coordinator(aioclient_mock, [CATEGORY_SECURITY_THREAT])

        with caplog.at_level(logging.WARNING):
            await coord._async_update_data()

        calls = find_calls("POST", system_log_url())
        assert len(calls) == 1
        assert calls[0].kwargs["json"]["categories"] == ["SECURITY"]
        assert _threat_open_count(coord) == self.THREATS
        assert CAP_WARNING not in caplog.text

    @pytest.mark.asyncio
    async def test_unfiltered_control_misses_the_same_threats(
        self, aioclient_mock: AiohttpClientMocker, caplog
    ):
        """Control on the fixture: unfiltered, the threats sit beyond the cap."""
        _serve_controller(aioclient_mock, self._events())
        coord = _make_coordinator(
            aioclient_mock, [CATEGORY_SECURITY_THREAT, CATEGORY_NETWORK_CLIENT]
        )

        with caplog.at_level(logging.WARNING):
            await coord._async_update_data()

        calls = find_calls("POST", system_log_url())
        assert len(calls) == MAX_SYSTEM_LOG_PAGES
        assert all("categories" not in c.kwargs["json"] for c in calls)
        assert _threat_open_count(coord) == 0
        assert CAP_WARNING in caplog.text


class TestClassificationUnderFilter:
    """The server-side filter narrows the fetch; classification still decides the category."""

    @pytest.mark.asyncio
    async def test_only_threat_keys_count_towards_threat(self, aioclient_mock: AiohttpClientMocker):
        minute = timedelta(minutes=1)
        _serve_controller(
            aioclient_mock,
            [
                _event("SECURITY", "THREAT_DETECTED", minute),
                _event("SECURITY", "THREAT_BLOCKED_V3", 2 * minute),
                _event("SECURITY", "FIREWALL_BLOCK", 3 * minute),
                _event("SECURITY", "HONEYPOT_DETECTED", 4 * minute),
                _event("SECURITY", "THREAT_DETECTED", 5 * minute, status="ARCHIVED"),
                _event("CLIENT_DEVICES", "CLIENT_ROAMED_2", 6 * minute),
            ],
        )
        coord = _make_coordinator(aioclient_mock, [CATEGORY_SECURITY_THREAT])

        await coord._async_update_data()

        assert _threat_open_count(coord) == 2


class TestFilterRejectedRecovery:
    """A filtered 400 mid-pagination restarts unfiltered from page 0, keeping only the retry's events."""

    @pytest.mark.asyncio
    async def test_retry_restarts_unfiltered_and_drops_partial_results(
        self, aioclient_mock: AiohttpClientMocker
    ):
        aioclient_mock.post(probe_url(), status=200, json={})
        first = _event("SECURITY", "THREAT_BLOCKED_V3", timedelta(minutes=1), text="partial")
        retried = _event("SECURITY", "THREAT_BLOCKED_V3", timedelta(minutes=2), text="retried")

        def page(events: list[dict], total_pages: int) -> dict:
            return {
                "status": 200,
                "json": {
                    "data": events,
                    "page_number": 0,
                    "total_element_count": len(events),
                    "total_page_count": total_pages,
                },
            }

        queue_responses(
            aioclient_mock,
            "post",
            system_log_url(),
            [page([first], 2), {"status": 400}, page([retried], 1)],
        )
        coord = _make_coordinator(aioclient_mock, [CATEGORY_SECURITY_THREAT])

        await coord._async_update_data()

        bodies = [c.kwargs["json"] for c in find_calls("POST", system_log_url())]
        assert [(b["pageNumber"], b.get("categories")) for b in bodies] == [
            (0, ["SECURITY"]),
            (1, ["SECURITY"]),
            (0, None),
        ]
        state = coord.get_category_state(CATEGORY_SECURITY_THREAT)
        assert state.open_count == 1
        assert state.last_alert is not None
        assert state.last_alert.message == "retried"
        assert coord._system_log_filter_rejected is True


class TestDefaultSelectionIsUnfiltered:
    """The default all-categories selection keeps today's unfiltered request."""

    @pytest.mark.asyncio
    async def test_all_categories_enabled_never_sends_a_filter(
        self, aioclient_mock: AiohttpClientMocker
    ):
        _serve_controller(
            aioclient_mock, [_event("SECURITY", "THREAT_DETECTED", timedelta(minutes=1))]
        )
        coord = _make_coordinator(aioclient_mock, list(ALL_CATEGORIES))

        await coord._async_update_data()

        calls = find_calls("POST", system_log_url())
        assert len(calls) == 1
        assert "categories" not in calls[0].kwargs["json"]
