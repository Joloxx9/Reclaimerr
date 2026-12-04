from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from niquests.exceptions import HTTPError

from backend.enums import Service
from backend.services.silo import SiloNotSupportedError, SiloService

LIBRARIES = {
    "items": [
        {"id": "1", "name": "Movies", "type": "movies", "paths": ["/media/movies"]},
        {"id": "2", "name": "TV", "type": "series", "paths": ["/media/tv"]},
    ]
}
ACCOUNTS = {
    "items": [{"id": "1", "username": "owner"}, {"id": "2", "username": "guest"}]
}
PROFILES = {
    "1": {"items": [{"id": "p1", "name": "Anna"}, {"id": "p2", "name": "Kids"}]},
    "2": {"items": [{"id": "p3", "name": "Kids"}]},
}


def movie(content_id: str, tmdb: str | None, *, library: str = "1") -> dict:
    return {
        "content_id": content_id,
        "type": "movie",
        "title": content_id,
        "year": 2020,
        "tmdb_id": tmdb,
        "imdb_id": "tt1",
        "genres": ["Drama"],
        "library_ids": [library],
        "added_at": "2026-01-01T00:00:00Z",
        "versions": [
            {
                "file_id": f"f-{content_id}",
                "library_id": library,
                "file_path": f"/media/movies/{content_id}/{content_id}.mkv",
                "file_size": 1000,
                "resolution": "2160p",
                "codec_video": "hevc",
                "dynamic_range": "dolby_vision",
                "codec_audio": "eac3",
                "audio_channels": 6,
                "bitrate_kbps": 20000,
                "container": "mkv",
            }
        ],
    }


def episode(season: int, number: int, *, size: int = 10) -> dict:
    content_id = f"episode-tvdb-9-{season}-{number}"
    return {
        "content_id": content_id,
        "type": "episode",
        "series_id": "series-tvdb-9",
        "season_number": season,
        "episode_number": number,
        "title": f"E{number}",
        "air_date": f"2020-0{season}-0{number}",
        "added_at": "2026-02-01T00:00:00Z",
        "versions": [
            {
                "file_id": f"f-{content_id}",
                "library_id": "2",
                "file_path": f"/media/tv/Show/Season {season}/S{season}E{number}.mkv",
                "file_size": size,
                "resolution": "1080p",
            }
        ],
    }


class FakeSilo:
    """Routes SiloService requests to canned Silo API answers."""

    def __init__(self, *, progress: dict[str, list[dict]] | None = None) -> None:
        self.progress = progress
        self.collections: list[dict] = []
        self.members: dict[str, list[str]] = {}
        self.calls: list[tuple[str, str, Any]] = []

    @staticmethod
    def _missing() -> HTTPError:
        return HTTPError("404", response=SimpleNamespace(status_code=404))

    async def request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if isinstance(params, list):
            query: dict[str, Any] = {}
            for key, value in params:
                query.setdefault(key, []).append(value)
            params = query
        self.calls.append((method, endpoint, kwargs.get("json")))
        if method == "GET":
            return self._get(endpoint, params)
        if method == "POST" and endpoint == "admin/collections":
            body = dict(kwargs["json"], id=f"c{len(self.collections) + 1}")
            self.collections.append(body)
            self.members[body["id"]] = []
            return body
        if method == "PUT" and "/items/" in endpoint:
            collection_id, item_id = endpoint.split("/")[2], endpoint.split("/")[4]
            assert "position" in kwargs["json"]
            self.members[collection_id].append(item_id)
            return None
        if method == "DELETE" and "/items/" in endpoint:
            collection_id, item_id = endpoint.split("/")[2], endpoint.split("/")[4]
            self.members[collection_id].remove(item_id)
            return None
        if method == "DELETE" and endpoint.startswith("admin/collections/"):
            assert kwargs["headers"] == {"If-Match": "*"}
            collection_id = endpoint.split("/")[2]
            self.collections = [c for c in self.collections if c["id"] != collection_id]
            return None
        if method == "POST" and endpoint == "scan":
            return None
        raise AssertionError(f"unexpected {method} {endpoint}")

    def _get(self, endpoint: str, params: dict[str, Any]) -> Any:
        if endpoint == "libraries":
            return LIBRARIES
        if endpoint == "admin/users":
            return ACCOUNTS
        if endpoint.startswith("admin/users/") and endpoint.endswith("/profiles"):
            return PROFILES[endpoint.split("/")[2]]
        if endpoint.endswith("/progress"):
            if self.progress is None:
                raise self._missing()
            return {"items": self.progress.get(endpoint.split("/")[4], [])}
        if endpoint.endswith("/favorites"):
            raise self._missing()
        if endpoint == "admin/playback-history":
            return {
                "items": [
                    {
                        "media_item_id": "movie-tmdb-1",
                        "profile_id": "p1",
                        "media_type": "movie",
                        "ended_at": "2026-03-01T20:00:00Z",
                        "completed": True,
                    },
                    {
                        "media_item_id": "movie-tmdb-1",
                        "profile_id": "p1",
                        "media_type": "movie",
                        "ended_at": "2026-03-05T20:00:00Z",
                        "completed": True,
                    },
                    {
                        "media_item_id": "episode-tvdb-9-1-2",
                        "profile_id": "p3",
                        "media_type": "episode",
                        "ended_at": "2026-03-02T20:00:00Z",
                        "completed": True,
                    },
                ]
            }
        if endpoint == "admin/catalog/items":
            kind = params.get("type")
            if kind == "movie":
                return {
                    "items": [
                        movie("movie-tmdb-1", "1"),
                        movie("movie-tmdb-2", "2"),
                        movie("local-abc", None),
                    ]
                }
            if kind == "series":
                return {
                    "items": [
                        {
                            "content_id": "series-tvdb-9",
                            "type": "series",
                            "title": "Show",
                            "tmdb_id": "99",
                            "tvdb_id": "9",
                            "genres": ["Comedy"],
                            "added_at": "2026-02-01T00:00:00Z",
                            "versions": [],
                        }
                    ]
                }
            if kind == "episode":
                return {
                    "items": [
                        episode(1, 1),
                        episode(1, 2, size=20),
                        episode(2, 1, size=5),
                    ]
                }
            ids = params.get("content_ids", [])
            catalog = {"movie-tmdb-1": "movie", "episode-tvdb-9-1-2": "episode"}
            return {
                "items": [
                    {
                        "content_id": cid,
                        "type": catalog[cid],
                        "series_id": "series-tvdb-9",
                    }
                    for cid in ids
                    if cid in catalog
                ]
            }
        if endpoint == "admin/collections":
            return {"items": list(self.collections)}
        if endpoint.startswith("admin/collections/") and endpoint.endswith("/items"):
            return {
                "items": [
                    {"media_item_id": item_id}
                    for item_id in self.members[endpoint.split("/")[2]]
                ]
            }
        raise AssertionError(f"unexpected GET {endpoint}")


def run_with(fake: FakeSilo, body):
    async def run():
        class Client(SiloService):
            __slots__ = ()

            async def _request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
                return await fake.request(method, endpoint, **kwargs)

        client = Client("synthetic", "http://silo.invalid")
        try:
            return await body(client)
        finally:
            await client.session.close()

    return asyncio.run(run())


def test_profiles_are_watch_users_and_shared_names_are_qualified():
    users = run_with(FakeSilo(), lambda c: c.get_users())
    assert [(u.id, u.name) for u in users] == [
        ("p1", "Anna"),
        ("p2", "Kids (owner)"),
        ("p3", "Kids (guest)"),
    ]


def test_movies_carry_files_and_history_watch_totals():
    movies = run_with(FakeSilo(), lambda c: c.get_aggregated_movies())
    by_tmdb = {m.external_ids.tmdb: m for m in movies}
    # an item without a TMDB id cannot be matched and is left out
    assert set(by_tmdb) == {1, 2}
    watched = by_tmdb[1]
    assert watched.view_count == 2
    assert watched.played_by_user_count == 1
    assert watched.last_viewed_at is not None
    assert watched.last_viewed_at.day == 5
    version = watched.versions[0]
    assert version.service is Service.SILO
    assert version.service_item_id == "movie-tmdb-1"
    assert version.service_media_id == "f-movie-tmdb-1"
    assert version.video_resolution == "2160p"
    assert version.video_dolby_vision and version.video_hdr
    assert version.video_bitrate == 20000  # kbps, like Plex
    assert version.media_server_genres == ["Drama"]
    assert by_tmdb[2].view_count == 0


def test_progress_counts_a_watched_title_without_a_recorded_play():
    fake = FakeSilo(
        progress={
            "p2": [
                {
                    "media_item_id": "movie-tmdb-2",
                    "completed": True,
                    "updated_at": "2026-04-01T00:00:00Z",
                },
                {"media_item_id": "movie-tmdb-1", "completed": False},
            ]
        }
    )
    movies = run_with(fake, lambda c: c.get_aggregated_movies())
    by_tmdb = {m.external_ids.tmdb: m for m in movies}
    assert by_tmdb[2].view_count == 1
    assert by_tmdb[2].played_by_user_count == 1
    assert by_tmdb[1].view_count == 2


def test_series_group_episodes_by_season_with_silo_episode_ids():
    [series] = run_with(FakeSilo(), lambda c: c.get_aggregated_series())
    assert series.id == "series-tvdb-9"
    assert series.path == "/media/tv/Show"
    assert series.size == 35
    assert series.view_count == 1
    assert series.media_server_genres == ["Comedy"]
    season_one, season_two = series.season_data
    assert (season_one.season_number, season_one.episode_count) == (1, 2)
    assert season_one.path == "/media/tv/Show/Season 1"
    assert season_one.service_season_id is None
    assert season_one.view_count == 1
    assert season_two.size == 5
    second = season_one.episode_data[1]
    assert second.silo_episode_id == "episode-tvdb-9-1-2"
    assert second.view_count == 1


def test_native_snapshots_and_playback_events_use_profile_ids():
    fake = FakeSilo()
    snapshots = run_with(fake, lambda c: c.get_native_playback_user_snapshots())
    assert {
        (s.source_item_id, s.provider_media_type, s.source_user_id) for s in snapshots
    } == {
        ("movie-tmdb-1", "movie", "p1"),
        ("episode-tvdb-9-1-2", "episode", "p3"),
    }
    events = run_with(fake, lambda c: c.get_playback_reporting_events())
    assert events[0]["ItemType"] == "Movie"
    assert events[0]["UserId"] == "p1"


def test_leaving_soon_collection_follows_expected_items():
    fake = FakeSilo()

    async def body(client: SiloService):
        await client.sync_leaving_soon_collections(
            movie_title="Leaving Soon",
            series_title=None,
            movie_item_ids={"a", "b"},
            series_item_ids=set(),
        )
        [collection] = fake.collections
        assert collection["collection_type"] == "manual"
        assert collection["library_ids"] == ["1"]
        assert sorted(fake.members[collection["id"]]) == ["a", "b"]

        await client.sync_leaving_soon_collections(
            movie_title="Leaving Soon",
            series_title=None,
            movie_item_ids={"b", "c"},
            series_item_ids=set(),
        )
        assert sorted(fake.members[collection["id"]]) == ["b", "c"]

        await client.prune_leaving_soon_items(
            movie_title="Leaving Soon",
            series_title=None,
            movie_item_ids={"c"},
            series_item_ids=set(),
        )
        assert fake.members[collection["id"]] == ["b"]

        await client.delete_leaving_soon_collections(movie_title="Leaving Soon")
        assert fake.collections == []

    run_with(fake, body)


def test_silo_never_deletes_files_and_scans_the_owning_library():
    fake = FakeSilo()

    async def body(client: SiloService):
        with pytest.raises(SiloNotSupportedError):
            await client.delete_item("movie-tmdb-1")
        assert await client.scan_item_path("/media/tv/Show/Season 1") is True
        assert (
            await client.scan_item_path("/elsewhere/x.mkv", warn_unmatched=False)
            is False
        )

    run_with(fake, body)
    assert (
        "POST",
        "scan",
        {"library_id": "2", "path": "/media/tv/Show/Season 1"},
    ) in fake.calls
