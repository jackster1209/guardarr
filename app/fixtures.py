"""Synthetic upstream responses and pointer metadata for offline demonstration."""

from pathlib import PurePosixPath

import httpx

from app.domain import SourceFile
from app.clients.common import ContractError, records
from app.clients.infinidysk import InfiniDysk
from app.clients.sonarr import Sonarr
from app.services.paths import digest


JOHNNY_TITLES = (
    "Johnny vs. Bling-Bling Boy 3", "Stinkin' Johnny",
    "Johnny X and the Attack of the Snowmen", "Johnny vs. Dukey",
    "Here Johnny, Here Boy", "Johnny Applesauce",
    "Johnny'mon", "Bath Time for Johnny",
    "Johnny Test: Monster Starter", "Johnny Holiday",
    "Coming to a Johnny Near You", "When Johnny Comes Marching Home",
    "Johnnyitis", "Johnny Mustache",
    "Johnny Fu", "Johnny Escape From Bling-Bling Island",
    "Johnny's Monkey Business", "Johnny Bench",
    "Johnny Long Legs", "Johnny Test in Outer Space",
    "Johnny Cart Racing", "Johnny Smells Good",
    "Return of Johnny'mon", "Johnny Dukey Doo",
    "Johnny X: A New Beginning", "Johnny X: The Final Ending",
)
FIXTURE_STORAGE = "/example/completed-symlinks/guardarr/pack"


class FixtureSonarr(Sonarr):
    """Synthetic candidate and destination contract, used only by offline fixtures."""

    async def preview_metadata(self, series_id, storage, operations):
        rows = records(await self.get("manualimport", {"folder": storage, "seriesId": series_id}))
        matched = {}
        for row in rows:
            if not isinstance(row.get("path"), str) or row["path"] in matched:
                raise ContractError("Invalid or duplicate fixture candidate path")
            matched[row["path"]] = row
        return [matched.get(op["source"]["sonarr_path"]) for op in operations]


def johnny_files():
    for index in range(0, len(JOHNNY_TITLES), 2):
        left, right = JOHNNY_TITLES[index:index + 2]
        if index == 2:
            left = left.replace("Snowmen", "Snowman")
        yield f"[Example] Johnny Test (2005) S03E{index // 2 + 1:02} {left} ... {right}.1080p.mkv"


def fixture_sources(storage, settings):
    if not storage or storage != FIXTURE_STORAGE:
        return (), "Unknown fixture folder"
    return tuple(SourceFile(
        name, str(PurePosixPath(storage) / name), digest(name), ignored=name == "sample.mkv",
    ) for name in (*johnny_files(), "sample.mkv")), ""


def episode_row(series_id, ident, season, number, title, absolute=None):
    return dict(id=ident, seriesId=series_id, seasonNumber=season, episodeNumber=number,
                title=title, absoluteEpisodeNumber=absolute, episodeFileId=0, hasFile=False)


def fixture_response(request):
    assert request.method == "GET"
    path, params = request.url.path, request.url.params
    if path == "/api":
        mode = params["mode"]
        if mode == "version":
            return httpx.Response(200, json={"version": "2.0.0"})
        rows = {
            "queue": [dict(nzo_id="demo-pending", cat="guardarr", filename="A queued release",
                           status="Downloading")],
            "history": [
                dict(nzo_id="demo-pack", category="guardarr", name="Johnny Test (2005) Season 3",
                     status="Completed", storage=FIXTURE_STORAGE, completed=1800000000),
                dict(nzo_id="unrelated", category="tv", name="A normal Sonarr job",
                     status="Completed", storage="/example/completed-symlinks/tv/job"),
            ],
        }[mode]
        start, limit = int(params["start"]), int(params[InfiniDysk.page_fields[mode]])
        return httpx.Response(200, json={mode: {"slots": rows[start:start + limit], "noofslots": len(rows)}})
    if path == "/api/v5/system/status":
        return httpx.Response(200, json=dict(appName="Sonarr", version="5.0.0"))
    if path == "/api/v5/series":
        return httpx.Response(200, json=[
            dict(id=1, tvdbId=9001, title="Johnny Test", year=2005, seriesType="standard", path="/example/tv/2005"),
            dict(id=2, tvdbId=9002, title="Johnny Test", year=2021, seriesType="standard", path="/example/tv/2021"),
            dict(id=3, tvdbId=9003, title="Orbit Study", year=2020, seriesType="anime", path="/example/tv/orbit"),
        ])
    if path == "/api/v5/episode":
        rows = {
            "1": [episode_row(1, 100 + i, 3, i, title) for i, title in enumerate(JOHNNY_TITLES, 1)],
            "2": [episode_row(2, 201, 3, 1, "A Synthetic Reboot Adventure")],
            "3": [episode_row(3, 301, 2, 1, "At the Far Observatory", 25)],
        }
        return httpx.Response(200, json=rows[params["seriesId"]])
    if path == "/api/v5/episodefile":
        return httpx.Response(200, json=[])
    if path == "/api/v5/manualimport":
        if params.get("folder") != FIXTURE_STORAGE:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[
            {"path": f"{FIXTURE_STORAGE}/{name}", "quality": {"quality": {"id": 3}},
             "languages": [{"id": 1}], "releaseGroup": "Example", "rejections": [],
             "fixtureDestination": f"/example/tv/{params['seriesId']}/Season 03/Release {number:02}.mkv",
             "fixtureDestinationExists": False}
            for number, name in enumerate(johnny_files(), 1)
        ])
    return httpx.Response(404)
