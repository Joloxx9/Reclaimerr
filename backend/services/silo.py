"""Silo media server backend, built on Silo's native ``/api/v2`` API.

Silo (https://siloserver.org) is a self-hosted media server. This client reads
its catalog, household profiles and playback history through the native
administrator API rather than its Jellyfin-compatible surface.

How Silo maps onto Reclaimerr's media-server model:

- A watch "user" is a Silo *profile* (a household member). Several profiles can
  share one login account; watch state, history and favorites are per profile.
- Movie and series item IDs are Silo ``content_id`` values; an episode's item
  ID is its own ``content_id`` and a file version's media ID is Silo's
  ``file_id``. Silo has no addressable season items, so seasons carry no
  service ID.
- Watch counts come from Silo's finalized playback history. When the server
  also exposes per-profile progress, a title a profile marked watched without
  a recorded play still counts as one view.
- Silo never deletes or moves media files. File removal goes through Radarr
  and Sonarr; ``delete_item`` only reports that Silo cannot do it.
- Leaving Soon collections are Silo administrator collections with manual
  membership, created in the libraries that hold their items and found again
  by title, as on Jellyfin and Emby.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Literal, TypeAlias

import niquests
from niquests.exceptions import HTTPError, ReadTimeout
from tenacity import (
    retry,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from backend.core.codecs import (
    normalize_audio_codec_family,
    normalize_video_codec_family,
)
from backend.core.logger import LOG
from backend.core.utils.filesystem import normalize_fpath
from backend.core.utils.misc import as_int
from backend.core.utils.request import format_http_failure, should_retry_on_status
from backend.enums import LeavingSoonCollectionSort, MediaType, Service
from backend.models.live_playback import LiveSession, PlaybackSnapshot
from backend.models.media import (
    AggregatedEpisodeData,
    AggregatedMovieData,
    AggregatedSeasonData,
    AggregatedSeriesData,
    EpisodeVersionData,
    ExternalIDs,
    MovieVersionData,
    NativePlaybackSnapshot,
)
from backend.models.services.health import HealthResult
from backend.utils.helpers import LeavingSoonVisibility

JsonDict: TypeAlias = dict[str, Any]

API = "api/v2"
_PAGE_SIZE = 200
_CONTENT_ID_BATCH = 200
_MOVIE_LIBRARY_TYPES = frozenset({"movies", "movie"})
_SERIES_LIBRARY_TYPES = frozenset({"series", "tv", "shows"})
# Silo reports a resolution tier, not pixel dimensions. These are the nominal
# frame sizes of each tier, so width/height rules see the tier's usual size.
_RESOLUTION_DIMENSIONS: dict[str, tuple[int, int]] = {
    "4320p": (7680, 4320),
    "2160p": (3840, 2160),
    "1440p": (2560, 1440),
    "1080p": (1920, 1080),
    "720p": (1280, 720),
    "576p": (720, 576),
    "480p": (720, 480),
}
_HDR_RANGES = frozenset({"hdr10", "hdr10_plus", "hlg", "dolby_vision", "hdr_unknown"})
_COLLECTION_DESCRIPTION = "Managed by Reclaimerr: titles scheduled for removal."


class SiloNotSupportedError(ValueError):
    """Raised for an operation Silo deliberately does not offer."""


@dataclass(slots=True, frozen=True)
class SiloUser:
    """One Silo household profile, the unit Silo keeps watch state for."""

    id: str
    name: str
    account_id: str
    account_name: str


@dataclass(slots=True)
class _Watch:
    """One profile's watch state for one catalog item."""

    play_count: int = 0
    last_played: datetime | None = None
    completed: bool = False


@dataclass(slots=True)
class _WatchIndex:
    """Watch state of every profile, keyed by catalog item."""

    # content_id -> profile_id -> state
    by_item: dict[str, dict[str, _Watch]] = field(default_factory=dict)
    complete: bool = True

    def item(self, content_id: str) -> dict[str, _Watch]:
        return self.by_item.get(content_id, {})

    def record(
        self,
        content_id: str,
        profile_id: str,
        *,
        played_at: datetime | None,
        plays: int,
        completed: bool,
    ) -> None:
        state = self.by_item.setdefault(content_id, {}).setdefault(profile_id, _Watch())
        state.play_count += plays
        if completed:
            state.completed = True
        if played_at is not None and (
            state.last_played is None or played_at > state.last_played
        ):
            state.last_played = played_at


def _parse_time(raw: object) -> datetime | None:
    """Parse a Silo RFC 3339 timestamp into an aware UTC datetime."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse_date(raw: object) -> datetime | None:
    """Parse a Silo YYYY-MM-DD date."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _tmdb(raw: object) -> int | None:
    text = str(raw or "").strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def _external_ids(item: Mapping[str, Any]) -> ExternalIDs | None:
    tmdb = _tmdb(item.get("tmdb_id"))
    if tmdb is None:
        return None
    return ExternalIDs(
        tmdb=tmdb,
        imdb=str(item.get("imdb_id") or "").strip() or None,
        tmdb_collection=None,
        tvdb=str(item.get("tvdb_id") or "").strip() or None,
    )


def _genres(item: Mapping[str, Any]) -> list[str] | None:
    raw = item.get("genres")
    if not isinstance(raw, list):
        return None
    names = [str(g).strip() for g in raw if str(g or "").strip()]
    return names or None


def _version_media(version: Mapping[str, Any]) -> dict[str, Any]:
    """Map one Silo file version onto Reclaimerr's per-file media fields."""
    resolution = str(version.get("resolution") or "").strip().lower() or None
    width, height = _RESOLUTION_DIMENSIONS.get(resolution or "", (None, None))
    dynamic_range = str(version.get("dynamic_range") or "").strip().lower()
    video_codec = str(version.get("codec_video") or "").strip() or None
    audio_codec = str(version.get("codec_audio") or "").strip() or None
    bitrate_kbps = as_int(version.get("bitrate_kbps"))
    return {
        "video_codec": video_codec,
        "video_codec_family": normalize_video_codec_family(video_codec),
        "video_hdr": dynamic_range in _HDR_RANGES if dynamic_range else None,
        "video_dolby_vision": (
            dynamic_range == "dolby_vision" if dynamic_range else None
        ),
        # Kept in kbps, the unit Plex reports, so no consumer rescales it.
        "video_bitrate": bitrate_kbps or None,
        "video_width": width,
        "video_height": height,
        "video_resolution": resolution,
        "audio_codec": audio_codec,
        "audio_codec_family": normalize_audio_codec_family(audio_codec),
        "audio_channels": as_int(version.get("audio_channels")),
    }


def _file_path(version: Mapping[str, Any]) -> str | None:
    path = normalize_fpath(str(version.get("file_path") or ""))
    return path or None


def _common_parent(paths: Iterable[str]) -> str | None:
    """Return the deepest folder that contains every path."""
    parents = [PurePosixPath(p).parent.parts for p in paths if p]
    if not parents:
        return None
    common: list[str] = []
    for segment in zip(*parents, strict=False):
        if len(set(segment)) != 1:
            break
        common.append(segment[0])
    if not common:
        return None
    return str(PurePosixPath(*common))


def _played_seconds(entry: Mapping[str, Any]) -> int | None:
    """Seconds a finalized Silo play actually ran."""
    played = entry.get("played_seconds")
    if isinstance(played, (int, float)) and played > 0:
        return int(played)
    started = _parse_time(entry.get("started_at"))
    ended = _parse_time(entry.get("ended_at"))
    if started is None or ended is None or ended < started:
        return None
    paused = entry.get("paused_seconds")
    paused_seconds = paused if isinstance(paused, (int, float)) and paused > 0 else 0
    return max(0, int((ended - started).total_seconds() - paused_seconds))


class SiloService:
    """Silo media server backend over the native ``/api/v2`` API."""

    __slots__ = (
        "api_key",
        "service_url",
        "service_type",
        "session",
        "_libraries",
        "_users",
        "_watch_index",
        "_watch_lock",
        "_profile_lock",
        "_profile_ready",
        "requests_enabled",
        "_requests_checked_at",
    )

    def __init__(self, api_key: str, base_url: str) -> None:
        self.api_key = api_key
        self.service_url = base_url.rstrip("/")
        self.service_type: Literal[Service.SILO] = Service.SILO
        self.session = niquests.AsyncSession(timeout=300)
        self.session.headers.update(
            {"Authorization": f"Bearer {api_key}", "accept": "application/json"}
        )
        self._libraries: list[JsonDict] | None = None
        self._users: list[SiloUser] | None = None
        # One sync reads movies and series back to back; both use the same
        # history snapshot instead of paging the whole history twice.
        self._watch_index: tuple[float, _WatchIndex] | None = None
        self._watch_lock = asyncio.Lock()
        self._profile_lock = asyncio.Lock()
        self._profile_ready = False
        # Whether Silo's own request system is on; None until first checked.
        self.requests_enabled: bool | None = None
        self._requests_checked_at: float | None = None

    # ------------------------------------------------------------------ HTTP

    async def _ensure_admin_profile(self) -> None:
        """Act as the account's primary profile.

        Silo grants administrator powers only to an account's primary profile.
        An account key picks its profile per request with X-Profile-Id, and a
        household with several profiles must name it; a profile key already
        carries its own and the header is harmless.
        """
        if self._profile_ready:
            return
        async with self._profile_lock:
            if self._profile_ready:
                return
            response = await self.session.get(
                f"{self.service_url}/{API}/profiles", timeout=30
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("items") if isinstance(payload, dict) else payload
            primary = next(
                (
                    str(row["id"])
                    for row in (rows if isinstance(rows, list) else [])
                    if isinstance(row, dict) and row.get("is_primary") and row.get("id")
                ),
                None,
            )
            if primary:
                self.session.headers["X-Profile-Id"] = primary
            self._profile_ready = True

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=(
            retry_if_exception_type((ConnectionError, TimeoutError, ReadTimeout))
            | retry_if_exception(should_retry_on_status)
        ),
    )
    async def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        await self._ensure_admin_profile()
        response = await self.session.request(
            method,
            f"{self.service_url}/{API}/{endpoint.lstrip('/')}",
            params=params,
            json=json,
            headers=dict(headers or {}),
            timeout=timeout,
        )
        response.raise_for_status()
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def _get(
        self,
        endpoint: str,
        params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._request("GET", endpoint, params=params, timeout=timeout)

    async def _pages(
        self, endpoint: str, params: Mapping[str, Any] | None = None
    ) -> AsyncIterator[JsonDict]:
        """Yield every item of a cursor-paginated Silo collection."""
        query: dict[str, Any] = {"limit": _PAGE_SIZE, **(params or {})}
        while True:
            payload = await self._get(endpoint, query, timeout=120)
            if not isinstance(payload, dict):
                raise RuntimeError(f"Silo returned an invalid page for {endpoint}")
            items = payload.get("items")
            if not isinstance(items, list):
                raise RuntimeError(f"Silo returned an invalid page for {endpoint}")
            for item in items:
                if isinstance(item, dict):
                    yield item
            page = payload.get("page") or {}
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            if not cursor or not page.get("has_more", True):
                return
            query["cursor"] = cursor

    async def _get_optional(
        self, endpoint: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        """GET that answers None when this Silo server lacks the operation."""
        try:
            return await self._get(endpoint, params)
        except HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status in {404, 405, 501}:
                return None
            raise

    # -------------------------------------------------------------- requests

    async def refresh_requests_enabled(self, *, max_age: float = 300.0) -> bool | None:
        """Check whether Silo's request system is switched on.

        Silo is only used as a request source while its requests are enabled, so
        a server that never used them cannot make every title read as
        "nobody asked for this". A failed check keeps the last known answer.
        """
        now = time.monotonic()
        if (
            self._requests_checked_at is not None
            and now - self._requests_checked_at < max_age
        ):
            return self.requests_enabled
        try:
            payload = await self._get_optional("admin/request-settings")
        except Exception as exc:
            LOG.warning(f"Silo request settings check failed: {exc}")
            return self.requests_enabled
        self._requests_checked_at = now
        self.requests_enabled = bool(
            isinstance(payload, dict) and payload.get("requests_enabled") is True
        )
        return self.requests_enabled

    # ---------------------------------------------------------------- health

    async def health(self) -> HealthResult:
        """Check the server and that the key may use the administrator API."""
        try:
            await self._get("admin/users", {"limit": 1}, timeout=30)
        except Exception as exc:
            return HealthResult.failed(
                format_http_failure(action="silo health check", exception=exc)
            )
        return HealthResult.healthy()

    @staticmethod
    async def test_service(url: str, api_key: str) -> bool:
        client = SiloService(api_key=api_key, base_url=url)
        try:
            return bool(await client.health())
        finally:
            await client.session.close()

    # ------------------------------------------------------------- libraries

    async def _get_libraries(self) -> list[JsonDict]:
        if self._libraries is None:
            payload = await self._get("libraries")
            items = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                raise RuntimeError("Silo returned an invalid library list")
            self._libraries = [
                lib
                for lib in items
                if isinstance(lib, dict) and lib.get("enabled") is not False
            ]
        return self._libraries

    async def _libraries_of(self, types: frozenset[str]) -> list[dict[str, str]]:
        return [
            {"id": str(lib["id"]), "name": str(lib.get("name") or lib["id"])}
            for lib in await self._get_libraries()
            if str(lib.get("type") or "").lower() in types and lib.get("id")
        ]

    async def get_movie_libraries(self) -> list[dict[str, str]]:
        return await self._libraries_of(_MOVIE_LIBRARY_TYPES)

    async def get_series_libraries(self) -> list[dict[str, str]]:
        return await self._libraries_of(_SERIES_LIBRARY_TYPES)

    async def _library_names(self) -> dict[str, str]:
        return {
            str(lib["id"]): str(lib.get("name") or lib["id"])
            for lib in await self._get_libraries()
            if lib.get("id")
        }

    # ----------------------------------------------------------------- users

    async def get_accounts(self) -> list[JsonDict]:
        """Return every Silo login account; transport failures raise."""
        return [account async for account in self._pages("admin/users")]

    async def get_users(self) -> list[SiloUser]:
        """Return every household profile of every account.

        A profile name repeated across accounts is qualified with the account
        name, so per-user watch keys stay unique.
        """
        if self._users is not None:
            return list(self._users)
        accounts = [a async for a in self._pages("admin/users")]
        profiles: list[tuple[str, str, str, str]] = []
        for account in accounts:
            account_id = str(account.get("id") or "").strip()
            if not account_id:
                continue
            account_name = str(account.get("username") or account_id).strip()
            payload = await self._get(f"admin/users/{account_id}/profiles")
            rows = payload.get("items") if isinstance(payload, dict) else payload
            for row in rows if isinstance(rows, list) else []:
                profile_id = str((row or {}).get("id") or "").strip()
                if profile_id:
                    name = str(row.get("name") or "").strip() or account_name
                    profiles.append((profile_id, name, account_id, account_name))
        counts: dict[str, int] = defaultdict(int)
        for _, name, _, _ in profiles:
            counts[name.casefold()] += 1
        self._users = [
            SiloUser(
                id=profile_id,
                name=(
                    f"{name} ({account_name})"
                    if counts[name.casefold()] > 1 and name != account_name
                    else name
                ),
                account_id=account_id,
                account_name=account_name,
            )
            for profile_id, name, account_id, account_name in profiles
        ]
        return list(self._users)

    # --------------------------------------------------------------- catalog

    async def _catalog(
        self,
        item_type: Literal["movie", "series", "episode"],
        library_id: str | None = None,
    ) -> list[JsonDict]:
        params: dict[str, Any] = {"type": item_type, "include_file_paths": "true"}
        if library_id is not None:
            params["library_id"] = library_id
        return [item async for item in self._pages("admin/catalog/items", params)]

    async def _catalog_by_ids(self, content_ids: Iterable[str]) -> list[JsonDict]:
        ids = list(dict.fromkeys(i for i in content_ids if i))
        items: list[JsonDict] = []
        for start in range(0, len(ids), _CONTENT_ID_BATCH):
            batch = ids[start : start + _CONTENT_ID_BATCH]
            params: list[tuple[str, Any]] = [
                ("include_file_paths", "true"),
                ("limit", _PAGE_SIZE),
                *(("content_ids", cid) for cid in batch),
            ]
            payload = await self._get("admin/catalog/items", params, timeout=60)
            rows = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError("Silo returned an invalid catalog page")
            items.extend(row for row in rows if isinstance(row, dict))
        return items

    async def is_inventory_empty(
        self,
        media_type: MediaType,
        included_libraries: list[str] | None = None,
    ) -> bool:
        """Confirm the catalog (or the given libraries) holds no titles."""
        scopes: list[dict[str, Any]] = (
            [{}]
            if included_libraries is None
            else [{"library_id": library_id} for library_id in included_libraries]
        )
        for scope in scopes:
            payload = await self._get(
                "admin/catalog/items",
                {
                    "type": "movie" if media_type is MediaType.MOVIE else "series",
                    "limit": 1,
                    **scope,
                },
            )
            if not (isinstance(payload, dict) and payload.get("items") == []):
                return False
        return True

    # ----------------------------------------------------------- watch state

    async def _get_watch_index(self) -> _WatchIndex:
        """Read every profile's watch state, reusing a snapshot for a minute."""
        async with self._watch_lock:
            loop = asyncio.get_running_loop()
            cached = self._watch_index
            if cached is not None and loop.time() - cached[0] < 60:
                return cached[1]
            index = await self._read_watch_index()
            self._watch_index = (loop.time(), index)
            return index

    async def _read_watch_index(self) -> _WatchIndex:
        index = _WatchIndex()
        async for entry in self._pages("admin/playback-history", {"completed": "true"}):
            content_id = str(entry.get("media_item_id") or "").strip()
            profile_id = str(entry.get("profile_id") or "").strip()
            if not content_id or not profile_id:
                continue
            index.record(
                content_id,
                profile_id,
                played_at=_parse_time(entry.get("ended_at")),
                plays=1,
                completed=True,
            )
        # Per-profile progress also holds titles a profile marked watched, or
        # watched before playback history existed. Older or upstream Silo
        # servers lack the operation; history alone then decides.
        for user in await self.get_users():
            endpoint = f"admin/users/{user.account_id}/profiles/{user.id}/progress"
            try:
                first = await self._get_optional(endpoint, {"limit": 1})
            except Exception as exc:
                LOG.warning(f"Silo progress read failed for profile {user.id}: {exc}")
                index.complete = False
                continue
            if first is None:
                break
            async for row in self._pages(endpoint):
                if row.get("completed") is not True:
                    continue
                content_id = str(row.get("media_item_id") or "").strip()
                if not content_id:
                    continue
                state = index.item(content_id).get(user.id)
                if state is not None and state.play_count > 0:
                    continue
                index.record(
                    content_id,
                    user.id,
                    played_at=_parse_time(row.get("updated_at")),
                    plays=1,
                    completed=True,
                )
        return index

    @staticmethod
    def _summarize(states: Iterable[_Watch]) -> tuple[int, datetime | None, int]:
        """Total plays, latest play and profile count for one item."""
        view_count = 0
        last: datetime | None = None
        played_by = 0
        for state in states:
            view_count += state.play_count
            if state.completed:
                played_by += 1
            if state.last_played and (last is None or state.last_played > last):
                last = state.last_played
        return view_count, last, played_by

    async def get_native_playback_user_snapshots(self) -> list[NativePlaybackSnapshot]:
        """Every profile's completed movies and episodes."""
        index = await self._get_watch_index()
        names = {user.id: user.name for user in await self.get_users()}
        kinds = await self._item_kinds(index.by_item.keys())
        snapshots: list[NativePlaybackSnapshot] = []
        for content_id, states in index.by_item.items():
            raw_kind = kinds.get(content_id)
            if raw_kind == "movie":
                kind: Literal["movie", "episode"] = "movie"
            elif raw_kind == "episode":
                kind = "episode"
            else:
                continue
            for profile_id, state in states.items():
                snapshots.append(
                    NativePlaybackSnapshot(
                        source_item_id=content_id,
                        provider_media_type=kind,
                        source_user_id=profile_id,
                        source_username=names.get(profile_id),
                        play_count=state.play_count,
                        completed=state.completed,
                        last_activity_at=state.last_played,
                    )
                )
        return snapshots

    async def _item_kinds(self, content_ids: Iterable[str]) -> dict[str, str]:
        return {
            str(item.get("content_id")): str(item.get("type"))
            for item in await self._catalog_by_ids(content_ids)
        }

    async def get_favorite_tmdb_ids_by_user(
        self, media_type: Literal["movie", "series"]
    ) -> dict[str, set[int]]:
        """Return favorite TMDB IDs grouped by profile name."""
        favorites: dict[str, set[str]] = {}
        for user in await self.get_users():
            endpoint = f"admin/users/{user.account_id}/profiles/{user.id}/favorites"
            if await self._get_optional(endpoint, {"limit": 1}) is None:
                return {}
            ids = {
                str(row.get("item_id") or "").strip()
                async for row in self._pages(endpoint)
            }
            ids.discard("")
            if ids:
                favorites[user.name] = ids
        wanted = {cid for ids in favorites.values() for cid in ids}
        tmdb_by_id = {
            str(item.get("content_id")): tmdb
            for item in await self._catalog_by_ids(wanted)
            if item.get("type") == media_type
            and (tmdb := _tmdb(item.get("tmdb_id"))) is not None
        }
        result: dict[str, set[int]] = {}
        for name, ids in favorites.items():
            tmdb_ids = {tmdb_by_id[cid] for cid in ids if cid in tmdb_by_id}
            if tmdb_ids:
                result[name] = tmdb_ids
        return result

    # -------------------------------------------------------- playback events

    async def get_playback_reporting_plugin_status(self) -> bool:
        """Silo records playback history natively; no plugin is involved."""
        return True

    async def has_playback_reporting_plugin(self) -> bool:
        return True

    async def get_playback_reporting_events(
        self, since: datetime | None = None
    ) -> list[dict[str, object]]:
        """Return finalized plays in the Playback Reporting row shape.

        ``UserId`` is the Silo profile ID, matching ``get_users``.
        """
        params: dict[str, Any] = {}
        if since is not None:
            when = since if since.tzinfo else since.replace(tzinfo=UTC)
            params["ended_after"] = when.astimezone(UTC).isoformat()
        rows: list[dict[str, object]] = []
        async for entry in self._pages("admin/playback-history", params):
            media_type = str(entry.get("media_type") or "").lower()
            if media_type not in {"movie", "episode"}:
                continue
            ended = _parse_time(entry.get("ended_at"))
            if ended is None:
                continue
            rows.append(
                {
                    "ItemType": "Movie" if media_type == "movie" else "Episode",
                    "ItemId": str(entry.get("media_item_id") or ""),
                    "UserId": str(entry.get("profile_id") or ""),
                    "PlayDuration": _played_seconds(entry),
                    "DateCreated": ended.isoformat(),
                    "SessionId": str(entry.get("session_id") or ""),
                }
            )
        return rows

    # ---------------------------------------------------------- aggregation

    async def get_aggregated_movies(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedMovieData]:
        """Every movie with its files and its watch totals across profiles."""
        libraries = await self.get_movie_libraries()
        if included_libraries is not None:
            wanted_ids = set(included_libraries)
            libraries = [lib for lib in libraries if lib["id"] in wanted_ids]
        names = await self._library_names()
        wanted = {lib["id"] for lib in libraries}
        index = await self._get_watch_index()

        movies: dict[str, AggregatedMovieData] = {}
        for library in libraries:
            for item in await self._catalog("movie", library["id"]):
                content_id = str(item.get("content_id") or "")
                if not content_id or content_id in movies:
                    continue
                external_ids = _external_ids(item)
                if external_ids is None:
                    continue
                added_at = _parse_time(item.get("added_at"))
                versions = [
                    self._movie_version(
                        content_id, version, names, added_at, _genres(item)
                    )
                    for version in item.get("versions") or []
                    if isinstance(version, dict)
                    and str(version.get("library_id") or "") in wanted
                ]
                if not versions:
                    continue
                view_count, last_viewed, played_by = self._summarize(
                    index.item(content_id).values()
                )
                movies[content_id] = AggregatedMovieData(
                    name=str(item.get("title") or ""),
                    year=as_int(item.get("year")),
                    external_ids=external_ids,
                    versions=versions,
                    view_count=view_count,
                    last_viewed_at=last_viewed,
                    played_by_user_count=played_by,
                    watch_history_complete=index.complete,
                )
        return list(movies.values())

    def _movie_version(
        self,
        content_id: str,
        version: Mapping[str, Any],
        library_names: Mapping[str, str],
        added_at: datetime | None,
        genres: list[str] | None = None,
    ) -> MovieVersionData:
        library_id = str(version.get("library_id") or "")
        path = _file_path(version)
        return MovieVersionData(
            service=Service.SILO,
            service_item_id=content_id,
            service_media_id=str(version.get("file_id") or ""),
            library_id=library_id,
            library_name=library_names.get(library_id, library_id),
            path=path,
            size=as_int(version.get("file_size")) or 0,
            added_at=added_at,
            file_name=PurePosixPath(path).name if path else None,
            container=str(version.get("container") or "").strip() or None,
            media_server_genres=genres,
            **_version_media(version),
        )

    async def get_aggregated_series(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedSeriesData]:
        """Every series with per-season and per-episode files and watch totals."""
        libraries = await self.get_series_libraries()
        if included_libraries is not None:
            wanted_ids = set(included_libraries)
            libraries = [lib for lib in libraries if lib["id"] in wanted_ids]
        names = await self._library_names()
        index = await self._get_watch_index()

        result: list[AggregatedSeriesData] = []
        seen: set[str] = set()
        for library in libraries:
            library_id = library["id"]
            episodes_by_series: dict[str, list[JsonDict]] = defaultdict(list)
            for episode in await self._catalog("episode", library_id):
                series_id = str(episode.get("series_id") or "")
                if series_id:
                    episodes_by_series[series_id].append(episode)
            for item in await self._catalog("series", library_id):
                content_id = str(item.get("content_id") or "")
                if not content_id or content_id in seen:
                    continue
                external_ids = _external_ids(item)
                if external_ids is None:
                    continue
                seen.add(content_id)
                result.append(
                    self._series(
                        item,
                        external_ids,
                        episodes_by_series.get(content_id, []),
                        library_id=library_id,
                        library_name=names.get(library_id, library["name"]),
                        index=index,
                    )
                )
        return result

    def _series(
        self,
        item: Mapping[str, Any],
        external_ids: ExternalIDs,
        episodes: list[JsonDict],
        *,
        library_id: str,
        library_name: str,
        index: _WatchIndex,
    ) -> AggregatedSeriesData:
        series_id = str(item["content_id"])
        by_season: dict[int, list[JsonDict]] = defaultdict(list)
        for episode in episodes:
            season = as_int(episode.get("season_number"))
            number = as_int(episode.get("episode_number"))
            if season is not None and number is not None:
                by_season[season].append(episode)

        seasons: list[AggregatedSeasonData] = []
        series_profiles: dict[str, _Watch] = {}
        all_paths: list[str] = []
        for season_number, season_episodes in sorted(by_season.items()):
            season = self._season(
                series_id,
                season_number,
                season_episodes,
                library_id=library_id,
                library_name=library_name,
                index=index,
            )
            seasons.append(season)
            all_paths.extend(season.episode_paths or [])
            for episode in season_episodes:
                for profile_id, state in index.item(
                    str(episode.get("content_id") or "")
                ).items():
                    merged = series_profiles.setdefault(profile_id, _Watch())
                    merged.play_count += state.play_count
                    merged.completed = merged.completed or state.completed
                    if state.last_played and (
                        merged.last_played is None
                        or state.last_played > merged.last_played
                    ):
                        merged.last_played = state.last_played

        view_count, last_viewed, played_by = self._summarize(series_profiles.values())
        season_paths = [s.path for s in seasons if s.path]
        series_path = _common_parent(f"{p}/." for p in season_paths) or _common_parent(
            all_paths
        )
        added = [s.added_at for s in seasons if s.added_at]
        return AggregatedSeriesData(
            id=series_id,
            name=str(item.get("title") or ""),
            year=as_int(item.get("year")),
            service=Service.SILO,
            library_name=library_name,
            library_id=library_id,
            path=series_path,
            added_at=min(added) if added else _parse_time(item.get("added_at")),
            external_ids=external_ids,
            size=sum(s.size for s in seasons),
            view_count=view_count,
            last_viewed_at=last_viewed,
            played_by_user_count=played_by,
            media_server_genres=_genres(item),
            season_data=seasons,
            watch_history_complete=index.complete,
        )

    def _season(
        self,
        series_id: str,
        season_number: int,
        episodes: list[JsonDict],
        *,
        library_id: str,
        library_name: str,
        index: _WatchIndex,
    ) -> AggregatedSeasonData:
        episode_data: list[AggregatedEpisodeData] = []
        paths: list[str] = []
        for episode in sorted(
            episodes, key=lambda e: as_int(e.get("episode_number")) or 0
        ):
            content_id = str(episode.get("content_id") or "")
            added_at = _parse_time(episode.get("added_at"))
            versions = tuple(
                self._episode_version(content_id, v, library_id, library_name, added_at)
                for v in episode.get("versions") or []
                if isinstance(v, dict)
            )
            episode_paths = [v.path for v in versions if v.path]
            paths.extend(episode_paths)
            view_count, last_viewed, _ = self._summarize(
                index.item(content_id).values()
            )
            episode_data.append(
                AggregatedEpisodeData(
                    episode_number=as_int(episode.get("episode_number")) or 0,
                    view_count=view_count,
                    name=str(episode.get("title") or "").strip() or None,
                    air_date=_parse_date(episode.get("air_date")),
                    last_viewed_at=last_viewed,
                    added_at=added_at,
                    size=sum(v.size for v in versions),
                    path=episode_paths[0] if episode_paths else None,
                    silo_episode_id=content_id or None,
                    versions=versions,
                )
            )

        media = [v for e in episode_data for v in e.versions]
        last_values = [e.last_viewed_at for e in episode_data if e.last_viewed_at]
        added_values = [e.added_at for e in episode_data if e.added_at]
        air_values = [e.air_date for e in episode_data if e.air_date]
        widths = [v.video_width for v in media if v.video_width]
        heights = [v.video_height for v in media if v.video_height]
        channels = [v.audio_channels for v in media if v.audio_channels]
        return AggregatedSeasonData(
            service_series_id=series_id,
            season_number=season_number,
            size=sum(e.size or 0 for e in episode_data),
            episode_count=len(episode_data),
            view_count=sum(e.view_count for e in episode_data),
            last_viewed_at=max(last_values) if last_values else None,
            added_at=min(added_values) if added_values else None,
            air_date=min(air_values) if air_values else None,
            service_season_id=None,
            path=_common_parent(paths),
            episode_paths=paths or None,
            episode_data=episode_data,
            has_hdr=any(v.video_hdr for v in media) if media else None,
            has_dolby_vision=any(v.video_dolby_vision for v in media)
            if media
            else None,
            max_video_width=max(widths) if widths else None,
            max_video_height=max(heights) if heights else None,
            video_codec_families=sorted(
                {str(v.video_codec_family) for v in media if v.video_codec_family}
            )
            or None,
            audio_codec_families=sorted(
                {str(v.audio_codec_family) for v in media if v.audio_codec_family}
            )
            or None,
            max_audio_channels=max(channels) if channels else None,
        )

    @staticmethod
    def _episode_version(
        content_id: str,
        version: Mapping[str, Any],
        library_id: str,
        library_name: str,
        added_at: datetime | None,
    ) -> EpisodeVersionData:
        media = _version_media(version)
        return EpisodeVersionData(
            service=Service.SILO,
            service_item_id=content_id,
            service_media_id=str(version.get("file_id") or ""),
            library_id=str(version.get("library_id") or library_id),
            library_name=library_name,
            path=_file_path(version),
            size=as_int(version.get("file_size")) or 0,
            added_at=added_at,
            video_resolution=media["video_resolution"],
            video_width=media["video_width"],
            video_height=media["video_height"],
            video_codec_family=media["video_codec_family"],
            video_hdr=media["video_hdr"],
            video_dolby_vision=media["video_dolby_vision"],
            video_bitrate=media["video_bitrate"],
            audio_codec_family=media["audio_codec_family"],
            audio_channels=media["audio_channels"],
        )

    # ------------------------------------------------------- live playback

    async def get_live_sessions(self) -> PlaybackSnapshot:
        """Live Silo plays, with each file's path and the episode's series."""
        payload = await self._get("admin/sessions", {"limit": 200}, timeout=10)
        rows = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return PlaybackSnapshot(available=False)
        live = [
            row
            for row in rows
            if isinstance(row, dict)
            and str(row.get("media_type") or "").lower() in {"movie", "episode"}
        ]
        if not live:
            return PlaybackSnapshot()
        try:
            catalog = {
                str(item.get("content_id")): item
                for item in await self._catalog_by_ids(
                    str(row.get("media_item_id") or "") for row in live
                )
            }
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            reason = f"session path lookup failed; {type(exc).__name__}" + (
                f"; HTTP {status}" if isinstance(status, int) else ""
            )
            catalog = {}
            unavailable: str | None = reason
        else:
            unavailable = None
        sessions: list[LiveSession] = []
        for row in live:
            item_id = str(row.get("media_item_id") or "").strip() or None
            file_id = str(row.get("media_file_id") or "").strip() or None
            item = catalog.get(item_id or "", {})
            paths = tuple(
                path
                for version in item.get("versions") or []
                if isinstance(version, dict)
                and (file_id is None or str(version.get("file_id")) == file_id)
                and (path := _file_path(version))
            )
            parents = tuple(p for p in (str(item.get("series_id") or "").strip(),) if p)
            sessions.append(LiveSession(item_id, file_id, paths, parents))
        return PlaybackSnapshot(tuple(sessions), unavailable is None, unavailable)

    # ------------------------------------------------------- library upkeep

    async def scan_item_path(self, path: str, warn_unmatched: bool = True) -> bool:
        """Ask Silo to rescan the library subtree that holds ``path``."""
        target = normalize_fpath(path, strip_ending_slash=True)
        if not target:
            return False
        for library in await self._get_libraries():
            for root in library.get("paths") or []:
                root_path = normalize_fpath(str(root), strip_ending_slash=True)
                if root_path and (
                    target == root_path or target.startswith(root_path + "/")
                ):
                    await self._request(
                        "POST",
                        "scan",
                        json={"library_id": str(library["id"]), "path": target},
                        timeout=60,
                    )
                    return True
        if warn_unmatched:
            LOG.warning(f"Silo has no library containing '{path}'; scan skipped")
        return False

    async def delete_item(self, item_id: str) -> None:
        raise SiloNotSupportedError(
            f"Silo does not delete media files (item {item_id}); remove them "
            "through Radarr or Sonarr"
        )

    async def delete_movie_version(self, item_id: str, _media_source_id: str) -> None:
        await self.delete_item(item_id)

    async def get_series_episode_order(self, item_id: str, **_: Any) -> str | None:
        """Silo numbers seasons and episodes in aired order."""
        return "aired"

    # ----------------------------------------------------- Leaving Soon

    async def sync_leaving_soon_collections(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = LeavingSoonCollectionSort.DEFAULT,
        item_deadlines: Mapping[str, datetime] | None = None,
        movie_poster: bytes | None = None,
        series_poster: bytes | None = None,
        movie_thumb: bytes | None = None,
        series_thumb: bytes | None = None,
        collection_visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        """Make each managed collection hold exactly the given items.

        The collection is created on first use and deleted once empty. Order,
        artwork and visibility settings are left to Silo's collection editor.
        """
        del collection_sort, item_deadlines, collection_visibility
        del movie_poster, series_poster, movie_thumb, series_thumb
        for title, kind, item_ids in (
            (movie_title, "movies", movie_item_ids),
            (series_title, "series", series_item_ids),
        ):
            if title := str(title or "").strip():
                await self._sync_collection(title, kind, item_ids)

    async def delete_leaving_soon_collections(
        self, *, movie_title: str | None = None, series_title: str | None = None
    ) -> None:
        await self.sync_leaving_soon_collections(
            movie_title=movie_title,
            series_title=series_title,
            movie_item_ids=set(),
            series_item_ids=set(),
        )

    async def prune_leaving_soon_items(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        **_: Any,
    ) -> None:
        """Remove items from the managed collections before they are deleted."""
        for title, kind, item_ids in (
            (movie_title, "movies", movie_item_ids),
            (series_title, "series", series_item_ids),
        ):
            title = str(title or "").strip()
            remove = {str(i).strip() for i in item_ids if str(i).strip()}
            if not title or not remove:
                continue
            collection = await self._find_collection(title)
            if collection is None:
                continue
            current = await self._collection_item_ids(collection["id"])
            for item_id in current & remove:
                await self._remove_collection_item(collection["id"], item_id)

    async def _find_collection(self, title: str) -> JsonDict | None:
        """The manual collection with this exact title, if there is one."""
        payload = await self._get("admin/collections")
        rows = payload.get("items") if isinstance(payload, dict) else payload
        for row in rows if isinstance(rows, list) else []:
            if (
                isinstance(row, dict)
                and row.get("title") == title
                and row.get("collection_type") == "manual"
            ):
                return row
        return None

    async def _collection_item_ids(self, collection_id: str) -> set[str]:
        return {
            str(row.get("media_item_id") or "")
            async for row in self._pages(f"admin/collections/{collection_id}/items")
        } - {""}

    async def _remove_collection_item(self, collection_id: str, item_id: str) -> None:
        await self._request(
            "DELETE", f"admin/collections/{collection_id}/items/{item_id}"
        )

    async def _sync_collection(self, title: str, kind: str, item_ids: set[str]) -> None:
        expected = {str(i).strip() for i in item_ids if str(i).strip()}
        collection = await self._find_collection(title)
        if not expected:
            if collection is not None:
                await self._request(
                    "DELETE",
                    f"admin/collections/{collection['id']}",
                    headers={"If-Match": "*"},
                )
            return

        if collection is None:
            libraries = (
                await self.get_movie_libraries()
                if kind == "movies"
                else await self.get_series_libraries()
            )
            library_ids = [lib["id"] for lib in libraries]
            if not library_ids:
                return
            collection = await self._request(
                "POST",
                "admin/collections",
                json={
                    "title": title,
                    "collection_type": "manual",
                    "library_id": library_ids[0],
                    "library_ids": library_ids,
                    "description": _COLLECTION_DESCRIPTION,
                    "visibility": "visible",
                },
            )
            if not isinstance(collection, dict) or not collection.get("id"):
                raise RuntimeError(f"Silo did not return the new collection '{title}'")
            current: set[str] = set()
        else:
            current = await self._collection_item_ids(collection["id"])

        for item_id in sorted(current - expected):
            await self._remove_collection_item(collection["id"], item_id)
        position = len(current & expected)
        for item_id in sorted(expected - current):
            try:
                await self._request(
                    "PUT",
                    f"admin/collections/{collection['id']}/items/{item_id}",
                    json={"position": position},
                )
                position += 1
            except HTTPError as exc:
                if getattr(exc.response, "status_code", None) not in {404, 422}:
                    raise
                LOG.debug(f"Silo skipped Leaving Soon item {item_id}: not in catalog")
