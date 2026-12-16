"""Silo's own media requests feed the same requester rules Seerr does.

The risky half is the switch: a Silo whose request system is off must never
become a request source, or every title would read as "nobody asked for this"
-- which for a cleanup rule is a delete.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

from backend.core.service_manager import service_manager
from backend.enums import MediaType, SeerrRequestStatus, Service
from backend.services.seerr_cache import SeerrSnapshotCache
from backend.services.silo import SiloService, SiloUser
from backend.services.silo_requests import SiloRequestSource, silo_requester_id
from backend.tasks.cleanup import _compute_requester_has_watched_for_key

SILO_CONFIG_ID = 12
WatchMap = dict[tuple[MediaType, int], dict[Service, dict[str, datetime]]]
PROFILES = [
    SiloUser(id="p-anna", name="Anna", account_id="1", account_name="home"),
    SiloUser(id="p-tom", name="Tom", account_id="1", account_name="home"),
]


class _Silo(SiloService):
    """A SiloService whose methods a test may replace (the real one has slots)."""


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "r1",
        "media_type": "movie",
        "tmdb_id": 603,
        "status": "completed",
        "outcome": "active",
        "seasons": [],
        "requested_by_user_id": "1",
        "requested_by_profile_id": "p-anna",
        "created_at": "2026-12-01T10:00:00.000Z",
    }
    row.update(overrides)
    return row


def _silo(rows: list[dict[str, Any]], *, requests_enabled: bool | None = True):
    silo = _Silo("key", "http://silo")
    silo.requests_enabled = requests_enabled
    seen_params: list[dict[str, Any] | None] = []

    async def pages(endpoint: str, params: dict[str, Any] | None = None):
        assert endpoint == "admin/requests"
        seen_params.append(params)
        for row in rows:
            yield row

    silo._pages = pages  # type: ignore[method-assign]
    silo.get_users = AsyncMock(return_value=list(PROFILES))  # type: ignore[method-assign]
    return silo, seen_params


def test_requester_id_is_stable_and_distinct() -> None:
    assert silo_requester_id("p-anna") == silo_requester_id("p-anna")
    assert silo_requester_id("p-anna") != silo_requester_id("p-tom")
    assert silo_requester_id("p-anna") > 0


def test_statuses_and_outcomes_map_to_seerr_states() -> None:
    cases = {
        ("pending", "active"): SeerrRequestStatus.PENDING,
        ("approved", "active"): SeerrRequestStatus.APPROVED,
        ("queued", "active"): SeerrRequestStatus.APPROVED,
        ("downloading", "active"): SeerrRequestStatus.APPROVED,
        ("completed", "active"): SeerrRequestStatus.COMPLETED,
        ("pending", "declined"): SeerrRequestStatus.DECLINED,
        ("approved", "cancelled"): SeerrRequestStatus.FAILED,
        ("queued", "failed"): SeerrRequestStatus.FAILED,
    }
    for (status, outcome), expected in cases.items():
        request = SiloRequestSource._to_request(
            _row(status=status, outcome=outcome), {"p-anna": "Anna"}
        )
        assert request is not None
        assert request.status is expected, (status, outcome)


def test_request_carries_who_and_when() -> None:
    request = SiloRequestSource._to_request(_row(), {"p-anna": "Anna"})
    assert request is not None
    assert request.media_type is MediaType.MOVIE
    assert request.tmdb_id == 603
    assert request.created_at == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert request.requested_by_id == silo_requester_id("p-anna")
    assert request.raw is not None
    assert request.raw["requestedBy"] == {
        "username": "Anna",
        "displayName": "Anna",
        "jellyfinUserId": "p-anna",
    }


def test_series_seasons_and_whole_series() -> None:
    seasons = SiloRequestSource._to_request(
        _row(media_type="series", tmdb_id=1399, seasons=[2, 1, 2]), {}
    )
    assert seasons is not None
    assert seasons.media_type is MediaType.SERIES
    assert [s.season_number for s in seasons.requested_seasons] == [1, 2]

    whole = SiloRequestSource._to_request(
        _row(media_type="series", tmdb_id=1399, seasons=[]), {}
    )
    assert whole is not None
    assert whole.requested_seasons == ()


def test_unusable_rows_are_skipped() -> None:
    for broken in (
        _row(media_type="music"),
        _row(status="weird"),
        _row(tmdb_id=0),
        _row(created_at=None),
        _row(requested_by_profile_id="", requested_by_user_id=""),
    ):
        assert SiloRequestSource._to_request(broken, {}) is None


def test_requests_are_paged_at_silos_page_cap() -> None:
    async def run() -> None:
        silo, seen = _silo([_row(), _row(id="r2", tmdb_id=604)])
        requests = await SiloRequestSource(silo).get_all_requests(filter="all")
        assert [r.tmdb_id for r in requests] == [603, 604]
        assert seen == [{"limit": 50}]

    asyncio.run(run())


def test_silo_is_a_request_source_only_while_requests_are_enabled() -> None:
    for enabled, expected in ((True, True), (False, False), (None, False)):
        silo, _ = _silo([], requests_enabled=enabled)
        with (
            patch.object(service_manager, "_seerr_clients", {}),
            patch.object(service_manager, "_seerr", None),
            patch.object(service_manager, "_silo_clients", {SILO_CONFIG_ID: silo}),
        ):
            assert (SILO_CONFIG_ID in service_manager.request_sources()) is expected
            assert service_manager.has_request_source is expected
            # Changing Seerr data never reaches Silo.
            assert service_manager.seerr_clients() == {}


def test_request_settings_check_is_cached_and_survives_failures() -> None:
    async def run() -> None:
        silo = _Silo("key", "http://silo")
        silo._get_optional = AsyncMock(return_value={"requests_enabled": True})  # type: ignore[method-assign]
        assert await silo.refresh_requests_enabled() is True
        assert await silo.refresh_requests_enabled() is True
        assert silo._get_optional.await_count == 1

        # A failed re-check keeps the last known answer.
        silo._get_optional = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
        assert await silo.refresh_requests_enabled(max_age=0) is True

        # A server without the operation has no request system.
        silo._get_optional = AsyncMock(return_value=None)  # type: ignore[method-assign]
        assert await silo.refresh_requests_enabled(max_age=0) is False

    asyncio.run(run())


def test_snapshot_from_silo_matches_requester_to_their_silo_plays() -> None:
    async def run() -> None:
        silo, _ = _silo(
            [
                _row(id="r1", tmdb_id=603, requested_by_profile_id="p-anna"),
                _row(
                    id="r2",
                    tmdb_id=604,
                    requested_by_profile_id="p-tom",
                    outcome="declined",
                ),
            ]
        )
        cache = SeerrSnapshotCache()
        with (
            patch.object(service_manager, "_seerr_clients", {}),
            patch.object(service_manager, "_seerr", None),
            patch.object(service_manager, "_silo_clients", {SILO_CONFIG_ID: silo}),
            patch.object(
                silo, "refresh_requests_enabled", AsyncMock(return_value=True)
            ),
        ):
            snapshot, error = await cache.get_request_snapshot(
                require_fresh=True, allow_stale_on_failure=False
            )
            users = await cache.get_users()

        assert error is None
        assert snapshot is not None
        anna = f"{SILO_CONFIG_ID}:{silo_requester_id('p-anna')}"
        movie: tuple[MediaType, int] = (MediaType.MOVIE, 603)
        assert snapshot.requester_ids_by_key == {movie: {anna}}
        assert snapshot.requester_identity_keys_by_user_id[anna] >= {"anna", "p-anna"}
        assert {u.user.display_name for u in users} == {"Anna", "Tom"}

        requested_at = snapshot.first_request_at_by_key_user[movie][anna]
        # Silo records plays under the profile id.
        watched_after: WatchMap = {
            movie: {Service.SILO: {"p-anna": datetime(2026, 12, 5, tzinfo=UTC)}}
        }
        assert requested_at < datetime(2026, 12, 5, tzinfo=UTC)
        assert _compute_requester_has_watched_for_key(
            media_key=movie,
            snapshot=snapshot,
            watch_by_service_and_user=watched_after,
            mappings=[],
        ) == (True, True)

        # Another profile's play is not the requester's.
        tom_watched: WatchMap = {
            movie: {Service.SILO: {"p-tom": datetime(2026, 12, 5, tzinfo=UTC)}}
        }
        assert _compute_requester_has_watched_for_key(
            media_key=movie,
            snapshot=snapshot,
            watch_by_service_and_user=tom_watched,
            mappings=[],
        ) == (False, False)

    asyncio.run(run())
