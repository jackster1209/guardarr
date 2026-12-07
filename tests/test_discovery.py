from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.clients.common import ContractError, new_http
from app.clients.infinidysk import InfiniDysk
from app.clients.sonarr import Sonarr
from app.config import Settings
from app.db import Store
from app.domain import Download, SourceFile
from app.fixtures import fixture_response
from app.probe import run
from app.services.discovery import Discovery


def download(ident="one", name="Example", status="Completed", storage="/mnt/guardarr/one", completed=1):
    return Download(ident, name, "guardarr", status, storage, completed, {"status": status})


async def test_discovery_paginated_queue_to_history_restart_and_reuse(tmp_path):
    calls = []
    state = {"queue": [download(status="Downloading", storage="")], "history": []}
    cfg = Settings(db=tmp_path / "state.db", infini_url="http://sab.fixture", infini_key="unit-key")

    def respond(request):
        assert request.method == "GET"
        assert request.headers["X-Api-Key"] == "unit-key"
        query = request.url.params
        assert ("pageSize" if query["mode"] == "history" else "limit") in query
        calls.append((query["mode"], int(query["start"])))
        category_field = "cat" if query["mode"] == "queue" else "category"
        rows = [dict(nzo_id=row.id, name=row.name, status=row.status,
                     storage=row.storage, completed=row.completed, apikey="unit-key",
                     log="link?apikey=unit-key", **{category_field: row.category}) for row in state[query["mode"]]]
        start = int(query["start"])
        return httpx.Response(200, json={query["mode"]: {"slots": rows[start:start + 1], "noofslots": len(rows)}})

    def inspect(storage, settings):
        return (SourceFile("Title.mkv", f"{storage}/Title.mkv", "sig"),), ""

    store = Store(cfg.db)
    store.migrate()
    async with new_http(httpx.MockTransport(respond)) as http:
        discovery = Discovery(store, InfiniDysk(http, cfg), cfg, inspect)
        await discovery.refresh()
        first, = store.jobs(cfg.infini_instance)
        assert first["state"] == "downloading"
        state["queue"] = []
        state["history"] = [replace(download("tv"), category="tv"),
                            replace(download("case"), category="Guardarr"), download(), download("same_title")]
        await discovery.refresh()
        await discovery.refresh()
        restarted = Store(Path(cfg.db))
        restarted.migrate()
        rows = {row["download_id"]: row for row in restarted.jobs(cfg.infini_instance)}
        assert set(rows) == {"one", "same_title"}
        assert rows["one"]["id"] == first["id"] and rows["one"]["state"] == "ready"
        assert "unit-key" not in rows["one"]["snapshot"]
        assert ("history", 4) in calls
        state["history"] = [download(name="A reused title")]
        await discovery.refresh()
        rows = {row["download_id"]: row for row in restarted.jobs(cfg.infini_instance)}
        assert rows["one"]["reused"] and rows["one"]["state"] == "blocked"
        assert "Missing from" in rows["same_title"]["issue"]
        state["history"] = [download()]
        await discovery.refresh()
        assert next(row for row in restarted.jobs(cfg.infini_instance) if row["id"] == first["id"])["reused"]


@pytest.mark.parametrize("mode_response", [
    lambda request: httpx.Response(401, json={"error": "super token"}),
    lambda request: httpx.Response(200, json={"status": False, "error": "super token"}),
    lambda request: httpx.Response(200, json={"history": {"slots": {"key": "super token"}}}),
    lambda request: httpx.Response(200, json={"history": {"slots": [], "noofslots": 10}}),
    lambda request: httpx.Response(200, json={"history": {"slots": [{"nzo_id": "x", "category": "tv"}]}}),
])
async def test_bad_auth_shape_and_pagination_fail_closed(mode_response, caplog):
    cfg = Settings(infini_url="http://sab.fixture", infini_key="super token", infini_auth="query")
    async with new_http(httpx.MockTransport(mode_response)) as http:
        with pytest.raises(ContractError) as exc:
            await InfiniDysk(http, cfg).scan("history")
    assert "super token" not in caplog.text + str(exc.value)
    assert "super+token" not in caplog.text + str(exc.value)


async def test_unavailable_connection_and_redirect_are_safe(caplog):
    requests = []

    def unreachable(request):
        requests.append(request.method)
        raise httpx.ConnectError(f"private {request.url}", request=request)

    cfg = Settings(infini_url="http://sab.fixture", infini_key="my-secret")
    async with new_http(httpx.MockTransport(unreachable)) as http:
        with pytest.raises(ContractError, match="Service connection failed"):
            await InfiniDysk(http, cfg).scan("queue")
    assert requests == ["GET", "GET"]
    assert "my-secret" not in caplog.text

    def redirect(request):
        assert request.url.host == "sab.fixture"
        return httpx.Response(302, headers={"Location": "http://unexpected.fixture/api"})

    async with new_http(httpx.MockTransport(redirect)) as http:
        with pytest.raises(ContractError, match="HTTP 302"):
            await InfiniDysk(http, cfg).page("history")


def test_failed_unknown_and_returning_imported_jobs(tmp_path):
    cfg = Settings(db=tmp_path / "state.db")
    store = Store(cfg.db)
    store.migrate()
    discovery = Discovery(store, None, cfg, lambda path, settings: ((SourceFile("x", "/x", "a"),), ""))
    discovery.reconcile([], [download("failed", status="Failed"), download("unknown", status="complete"),
                             download("imported")])
    rows = {row["download_id"]: row for row in store.jobs(cfg.infini_instance)}
    assert rows["failed"]["state"] == "failed_download"
    assert rows["unknown"]["state"] == "blocked"
    with store.session(write=True) as db:
        db.execute("UPDATE jobs SET state='imported' WHERE id=?", (rows["imported"]["id"],))
    discovery.reconcile([], [])
    discovery.reconcile([], [download("imported")])
    rows = {row["download_id"]: row for row in store.jobs(cfg.infini_instance)}
    assert rows["imported"]["state"] == "imported"


async def test_sonarr_prefix_auth_complete_inventory_and_probe_redaction():
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path))
        if request.url.host == "sonarr.fixture":
            assert request.headers["X-Api-Key"] == "private-key"
        if request.url.path == "/api/v5/system/status":
            return httpx.Response(404)
        path = request.url.copy_with(path=request.url.path.replace("/api/v3/", "/api/v5/"))
        response = fixture_response(httpx.Request(request.method, path))
        if path.path == "/api/v5/system/status":
            return httpx.Response(200, json={"appName": "Sonarr", "version": "5.2.1", "apiKey": "private-key"})
        return response

    cfg = Settings(sonarr_url="http://sonarr.fixture", sonarr_key="private-key",
                   infini_url="http://sab.fixture", infini_key="other-secret")
    async with new_http(httpx.MockTransport(respond)) as http:
        sonarr = Sonarr(http, cfg)
        inventory = await sonarr.inventory()
        result = await run(cfg, http)
    assert sonarr.prefix == "/api/v3"
    assert {row.id for row in inventory.series} == {1, 2, 3}
    assert len(inventory.episodes) == 28
    assert result["sonarr"]["system/status"]["version"] == "5.2.1"
    assert result["infinidysk"]["history:start=0,pageSize=2"]["guardarr_rows"] == 1
    assert all(method == "GET" and "manualimport" not in path for method, path in requests)
    for private in ("private-key", "other-secret", "demo-pack", "Johnny Test", "/example/tv", "apiKey"):
        assert private not in str(result)
