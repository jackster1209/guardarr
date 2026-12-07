import argparse
import asyncio
import json
import re
from dataclasses import replace

import httpx
from collections import Counter

from app.clients.common import ContractError, new_http, records, shape
from app.clients.infinidysk import InfiniDysk
from app.clients.sonarr import Sonarr
from app.config import Settings
from app.fixtures import fixture_response


def version(value):
    return value if isinstance(value, str) and re.fullmatch(r"v?\d+(?:\.\d+){1,4}", value) else None


async def run(settings, http):
    sonarr = Sonarr(http, settings)
    infini = InfiniDysk(http, settings)
    result = {"method": "GET", "sonarr": {}, "infinidysk": {}}

    async def inspect(section, name, read, summarize=shape):
        try:
            value = await read()
            result[section][name] = {"ok": True, **summarize(value)}
            return value
        except ContractError as error:
            result[section][name] = {"ok": False, "error": str(error)}
            return None

    status = await inspect("sonarr", "system/status", sonarr.status,
                           lambda data: {"version": version(data.get("version")), "shape": shape(data)})
    if status is not None:
        result["sonarr"]["prefix"] = sonarr.prefix
        series = await inspect("sonarr", "series", lambda: sonarr.get("series"),
                               lambda data: {"shape": shape(records(data)), "sample_count": len(data)})
        if isinstance(series, list) and series and isinstance(series[0], dict):
            ident = series[0].get("id")
            if type(ident) is int and ident > 0:
                for endpoint in ("episode", "episodefile"):
                    await inspect("sonarr", endpoint, lambda: sonarr.get(endpoint, {"seriesId": ident}),
                                  lambda data: {"shape": shape(records(data)), "sample_count": len(data)})
        # No manualimport call: Sonarr's scanner may inspect media contents.
    await inspect("infinidysk", "version", lambda: infini.page("version"),
                  lambda data: {"version": version(data.get("version")), "shape": shape(data)})
    for mode in ("queue", "history"):
        def summarize(data):
            wrapper = data.get(mode)
            if not isinstance(wrapper, dict):
                raise ContractError("SAB envelope absent")
            rows = records(wrapper.get("slots"))
            dedicated = [row for row in rows if row.get(infini.category_fields[mode]) == settings.category]
            recognized = {"Completed", "Failed", "Queued", "Downloading", "Paused", "Fetching",
                          "Extracting", "Verifying", "Repairing", "Moving", "Running", "Checking"}
            return {
                "shape": shape(data), "sample_rows": len(rows), "guardarr_rows": len(dedicated),
                "guardarr_status_counts": dict(Counter(
                    row["status"] if isinstance(row.get("status"), str) and row["status"] in recognized
                    else "other" for row in dedicated
                )),
            }
        field = infini.page_fields[mode]
        first = await inspect("infinidysk", f"{mode}:start=0,{field}=2",
                              lambda: infini.page(mode, 0, 2), summarize)
        second = await inspect("infinidysk", f"{mode}:start=2,{field}=2",
                               lambda: infini.page(mode, 2, 2), summarize)
        if first is not None and second is not None:
            left = {row["nzo_id"] for row in first[mode]["slots"] if isinstance(row.get("nzo_id"), str)}
            right = {row["nzo_id"] for row in second[mode]["slots"] if isinstance(row.get("nzo_id"), str)}
            result["infinidysk"][f"{mode}:sample_pages_overlap"] = bool(left & right)
    return result


async def probe():
    settings = Settings.from_env()
    transport = None
    if settings.fixture_mode:
        settings = replace(settings, sonarr_url="http://sonarr.fixture", infini_url="http://infinidysk.fixture",
                           sonarr_key="fixture-sonarr", infini_key="fixture-sab", sonarr_prefix="auto")
        transport = httpx.MockTransport(fixture_response)
    async with new_http(transport) as http:
        result = await run(settings, http)
    result["fixtures"] = settings.fixture_mode
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return int(any(not entry["ok"] for section in ("sonarr", "infinidysk")
                   for entry in result[section].values() if isinstance(entry, dict) and "ok" in entry))


def main():
    parser = argparse.ArgumentParser(description="GET-only deployed contract probe. Output omits data values.")
    parser.parse_args()
    try:
        return asyncio.run(probe())
    except (ValueError, OSError):
        print("Guardarr configuration is invalid or a secret file is unavailable.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
