import asyncio

from app.clients.common import ContractError, get_json, integer, records, redact
from app.domain import Episode, Inventory, Series


def aliases(row, field):
    found = row.get(field) or []
    if not isinstance(found, list):
        return ()
    return tuple(dict.fromkeys(
        value for item in found
        if isinstance(value := item.get("title") if isinstance(item, dict) else item, str) and value
    ))


def series_record(row):
    if not isinstance(row.get("title"), str) or not row["title"].strip():
        raise ContractError("Missing series title")
    return Series(
        integer(row, "id"), integer(row, "tvdbId"), row["title"],
        row.get("year") if type(row.get("year")) is int and row["year"] > 0 else None,
        row.get("seriesType") if isinstance(row.get("seriesType"), str) else "",
        aliases(row, "alternateTitles"),
        row.get("path") if isinstance(row.get("path"), str) else "", row,
    )


def episode_record(row, series_id):
    if integer(row, "seriesId") != series_id:
        raise ContractError("Sonarr returned an episode from a different series")
    absolute = row.get("absoluteEpisodeNumber")
    file_id = row.get("episodeFileId")
    return Episode(
        integer(row, "id"), series_id, integer(row, "seasonNumber", 0),
        integer(row, "episodeNumber", 0), row.get("title") if isinstance(row.get("title"), str) else "",
        absolute if type(absolute) is int and absolute > 0 else None,
        row.get("hasFile") if type(row.get("hasFile")) is bool else None,
        file_id if type(file_id) is int and file_id >= 0 else None,
        aliases(row, "alternateTitles"), row,
    )


class Sonarr:
    def __init__(self, http, settings):
        self.http = http
        self.base = settings.sonarr_url
        self.key = settings.sonarr_key
        self.configured_prefix = settings.sonarr_prefix
        self.secrets = settings.secrets
        self.prefix = None

    async def read(self, prefix, endpoint, params=None):
        if not self.base or not self.key:
            raise ContractError("Sonarr URL or key is unset")
        return redact(await get_json(
            self.http, self.base + prefix + "/" + endpoint,
            headers={"X-Api-Key": self.key}, params=params,
        ), self.secrets)

    async def status(self):
        prefixes = ("/api/v5", "/api/v3") if self.configured_prefix == "auto" else (self.configured_prefix,)
        for prefix in prefixes:
            try:
                status = await self.read(prefix, "system/status")
            except ContractError as error:
                if self.configured_prefix == "auto" and error.status in {404, 405}:
                    continue
                raise
            if isinstance(status, dict) and isinstance(status.get("version"), str):
                if any(str(status.get(field, "")).lower() == "sonarr"
                       for field in ("appName", "instanceName", "appDataName")):
                    self.prefix = prefix
                    return status
            if self.configured_prefix != "auto":
                raise ContractError("Sonarr status did not identify the application and version")
        raise ContractError("Unable to confirm a Sonarr API prefix with system/status")

    async def get(self, endpoint, params=None):
        if self.prefix is None:
            await self.status()
        return await self.read(self.prefix, endpoint, params)

    async def episodes(self, series_id):
        rows = records(await self.get("episode", {"seriesId": series_id}))
        return tuple(episode_record(row, series_id) for row in rows)

    async def episode_files(self, series_id):
        rows = records(await self.get("episodefile", {"seriesId": series_id}))
        for row in rows:
            integer(row, "id")
            if (integer(row, "seriesId") != series_id or not isinstance(row.get("path"), str)
                    or not row["path"]):
                raise ContractError("Sonarr episode file is missing its path or series association")
        return rows

    async def inventory(self):
        await self.status()
        series = tuple(sorted(map(series_record, records(await self.get("series"))), key=lambda row: row.id))
        if len({row.id for row in series}) != len(series):
            raise ContractError("Duplicate series IDs")
        episodes = []
        # At most four read requests in flight. Commit a complete snapshot or keep the old one.
        for start in range(0, len(series), 4):
            results = await asyncio.gather(
                *(self.episodes(row.id) for row in series[start:start + 4]), return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
                episodes.extend(result)
        if len({row.id for row in episodes}) != len(episodes):
            raise ContractError("Duplicate episode IDs")
        return Inventory(series, tuple(sorted(episodes, key=lambda row: row.id)))
