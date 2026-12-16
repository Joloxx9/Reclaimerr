"""Silo's own media requests, read as a request source next to Seerr.

Silo has a built-in request system: a household profile asks for a title, Silo
routes it to Radarr or Sonarr and remembers who asked and when. This adapter
reads those requests through Silo's administrator API and shapes them like
Seerr requests, so every requester rule (requested, requester has watched,
requester watched after the request, days since the latest request) works on a
server that uses Silo instead of Seerr.

Requesters are Silo *profiles*, the same unit Silo keeps watch history for, so
a requester's plays are found under the profile id and name the Silo media
server backend already records -- no user mapping is needed.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from backend.enums import MediaType, SeerrRequestStatus
from backend.models.services.seerr import (
    SeerrRequest,
    SeerrRequestedSeason,
    SeerrUser,
)

if TYPE_CHECKING:
    from backend.services.silo import SiloService

# Silo's admin request list caps a page at 50.
_REQUEST_PAGE_SIZE = 50

_STATUS_BY_SILO_STATUS: dict[str, SeerrRequestStatus] = {
    "pending": SeerrRequestStatus.PENDING,
    "approved": SeerrRequestStatus.APPROVED,
    "queued": SeerrRequestStatus.APPROVED,
    "downloading": SeerrRequestStatus.APPROVED,
    "completed": SeerrRequestStatus.COMPLETED,
}

_MEDIA_TYPE_BY_SILO_TYPE: dict[str, MediaType] = {
    "movie": MediaType.MOVIE,
    "series": MediaType.SERIES,
}


def silo_requester_id(profile_id: str) -> int:
    """A stable positive integer for one Silo profile.

    Requester ids are integers everywhere downstream (and are stored inside
    rules once a requester is picked), while Silo profile ids are opaque text.
    A truncated hash keeps the number stable across restarts without any
    stored mapping; 48 bits make a collision within one household negligible.
    """
    digest = hashlib.sha256(f"silo-profile:{profile_id}".encode()).digest()
    return int.from_bytes(digest[:6], "big") or 1


def _parse_time(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _request_status(row: dict[str, Any]) -> SeerrRequestStatus | None:
    outcome = str(row.get("outcome") or "active").strip().lower()
    if outcome == "declined":
        return SeerrRequestStatus.DECLINED
    if outcome in {"cancelled", "failed"}:
        # Neither counts as somebody still wanting the title.
        return SeerrRequestStatus.FAILED
    return _STATUS_BY_SILO_STATUS.get(str(row.get("status") or "").strip().lower())


class SiloRequestSource:
    """Read-only Seerr-shaped view of one Silo server's media requests."""

    def __init__(self, silo: SiloService) -> None:
        self.silo = silo

    async def _profile_names(self) -> dict[str, str]:
        return {user.id: user.name for user in await self.silo.get_users()}

    async def get_all_users(self) -> list[SeerrUser]:
        """Every household profile, as a requester that can be picked in rules."""
        return [
            SeerrUser(
                id=silo_requester_id(user.id),
                username=user.name,
                display_name=user.name,
                # Not a Jellyfin id: this slot is just an identity value, and the
                # Silo profile id is what Silo watch history is recorded under.
                jellyfin_user_id=user.id,
            )
            for user in await self.silo.get_users()
        ]

    async def get_all_requests(self, filter: str = "all") -> list[SeerrRequest]:  # noqa: A002
        """Every request Silo holds, newest first, in Seerr's shape."""
        del filter  # Silo's admin list returns every state when unfiltered.
        names = await self._profile_names()
        requests: list[SeerrRequest] = []
        async for row in self.silo._pages(
            "admin/requests", {"limit": _REQUEST_PAGE_SIZE}
        ):
            request = self._to_request(row, names)
            if request is not None:
                requests.append(request)
        return requests

    @staticmethod
    def _to_request(row: dict[str, Any], names: dict[str, str]) -> SeerrRequest | None:
        media_type = _MEDIA_TYPE_BY_SILO_TYPE.get(
            str(row.get("media_type") or "").strip().lower()
        )
        status = _request_status(row)
        created_at = _parse_time(row.get("created_at"))
        try:
            tmdb_id = int(row.get("tmdb_id") or 0)
        except (TypeError, ValueError):
            tmdb_id = 0
        profile_id = str(row.get("requested_by_profile_id") or "").strip()
        account_id = str(row.get("requested_by_user_id") or "").strip()
        requester = profile_id or (f"account:{account_id}" if account_id else "")
        if (
            media_type is None
            or status is None
            or created_at is None
            or tmdb_id <= 0
            or not requester
        ):
            return None

        seasons: tuple[SeerrRequestedSeason, ...] = ()
        if media_type is MediaType.SERIES:
            # An empty list means the whole series, which is also what a Seerr
            # request without season detail means downstream.
            numbers: set[int] = set()
            for raw in row.get("seasons") or ():
                try:
                    numbers.add(int(raw))
                except (TypeError, ValueError):
                    continue
            seasons = tuple(
                SeerrRequestedSeason(season_number=number, created_at=created_at)
                for number in sorted(numbers)
            )

        name = names.get(profile_id) if profile_id else None
        requested_by: dict[str, Any] = {}
        if name:
            requested_by["username"] = name
            requested_by["displayName"] = name
        if profile_id:
            requested_by["jellyfinUserId"] = profile_id

        return SeerrRequest(
            id=silo_requester_id(f"request:{row.get('id') or ''}"),
            status=status,
            media_id=0,
            media_type=media_type,
            tmdb_id=tmdb_id,
            created_at=created_at,
            requested_by_id=silo_requester_id(requester),
            is_4k=False,
            requested_seasons=seasons,
            raw={"requestedBy": requested_by, "silo": dict(row)},
        )
