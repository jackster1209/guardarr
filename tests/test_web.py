from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.fixtures import fixture_response, fixture_sources
from app.main import create_app


def fixture_app(tmp_path, state=None, inspect=fixture_sources):
    cfg = Settings(db=tmp_path / "test.db", fixture_mode=True, poll_seconds=3600)
    use_state = state if state is not None else {}

    def respond(request):
        assert request.method == "GET"
        response = fixture_response(request)
        path = request.url.path
        if path.endswith("/episode") and request.url.params["seriesId"] == "1" and use_state.get("occupied"):
            rows = response.json()
            rows[1].update(hasFile=True, episodeFileId=123)
            return httpx.Response(200, json=rows)
        if path.endswith("/manualimport") and use_state.get("collision"):
            rows = response.json()
            rows[0]["fixtureDestinationExists"] = True
            return httpx.Response(200, json=rows)
        if path.endswith("/manualimport") and use_state.get("reject"):
            rows = response.json()
            rows[0]["rejections"] = [{"reason": "Synthetic rejection"}]
            return httpx.Response(200, json=rows)
        return response

    return create_app(cfg, httpx.MockTransport(respond), inspect)


def form_for(app, client, scope=1, select=13):
    jobs = app.state.store.jobs(app.state.settings.infini_instance)
    job = next(row for row in jobs if row["state"] == "ready")
    response = client.get(f"/review?jobs={job['id']}&series={scope}")
    csrf = client.cookies["guardarr_csrf"]
    assert response.status_code == 200
    _, files = app.state.store.job(app.state.settings.infini_instance, job["id"])
    active = [(i, file) for i, file in enumerate(files, 1) if not file.ignored][:select]
    data = {"csrf": csrf, "jobs": job["id"], "series": scope, "selected": [i for i, _ in active]}
    for i, file in active:
        data[f"key_{i}"] = f"{job['id']}:{file.relative}"
        data[f"episodes_{i}"] = f"{101 + 2 * (i - 1)}, {102 + 2 * (i - 1)}"
        data[f"resolve_{i}"] = "yes"
    return data, response


def preview(client, data):
    response = client.post("/plans", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    path = response.headers["location"]
    return path, client.get(path + "/diagnostic").json()


def approve(client, path, payload):
    return client.post(path + "/approve", data={
        "csrf": client.cookies["guardarr_csrf"], "hash": payload["hash"], "confirm": "yes",
    }, follow_redirects=False)


def test_full_batch_ui_preview_approval_rules_and_restart(tmp_path):
    app = fixture_app(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        dashboard = client.get("/")
        assert dashboard.status_code == 200 and "Normal Sonarr" not in dashboard.text
        assert "Offline fixtures" in dashboard.text and "A queued release" in dashboard.text
        assert client.get("/static/htmx.min.js").status_code == 200
        assert client.get("/healthz").json()["imports"] == "disabled"
        data, response = form_for(app, client)
        assert "Sample or extra excluded" in response.text
        assert "S03E25" in response.text
        path, payload = preview(client, data)
        assert payload["fixture"] is True and not payload["blockers"]
        assert len(payload["operations"]) == 13
        for i, operation in enumerate(payload["operations"]):
            assert operation["episode_ids"] == [101 + 2 * i, 102 + 2 * i]
            assert operation["series_id"] == 1
            assert operation["mock_metadata"]["quality"]["quality"]["id"] == 3
        assert "fixture-sonarr" not in str(payload) and "fixture-sab" not in str(payload)
        assert approve(client, path, payload).status_code == 303
        assert client.get(path + "/diagnostic").json()["local_approval"]
        values = {"csrf": data["csrf"], "span": "2", "offset": "0"}
        assert "Remembered rule preview" in client.post(path + "/rule", data=values).text
        assert client.post(path + "/rule", data=values | {"save": "yes"}).status_code == 200
        assert "seasonal:example" in client.get("/rules").text
        assert "approved mappings" in client.get("/audit").text
    restarted = fixture_app(tmp_path)
    with TestClient(restarted, base_url="http://localhost") as client:
        assert client.get(path + "/diagnostic").json()["local_approval"]
        assert "seasonal:example" in client.get("/rules").text
        csrf = client.cookies["guardarr_csrf"]
        edit = {"csrf": csrf, "span": "2", "offset": "0", "revision": "1"}
        assert client.post("/rules/1", data=edit).status_code == 200
        assert "Revision 2" in client.get("/rules").text
        assert client.post("/rules/1", data=edit | {"delete": "yes"}).status_code == 400
        assert client.post("/rules/1", data=edit | {"delete": "yes", "revision": "2"}).status_code == 200
        assert "seasonal:example" not in client.get("/rules").text


def test_selected_reboot_never_silently_changes_and_override_is_explicit(tmp_path):
    app = fixture_app(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        data, review = form_for(app, client, scope=2, select=1)
        assert "Global title evidence conflicts" in review.text
        assert "Johnny Test (2005)" in review.text
        assert "A Synthetic Reboot Adventure" in review.text
        i = data["selected"][0]
        data[f"episodes_{i}"] = "201"
        del data[f"resolve_{i}"]
        path, unresolved = preview(client, data)
        assert any("Explicitly confirm" in row for row in unresolved["blockers"])
        assert approve(client, path, unresolved).status_code == 409
        data[f"resolve_{i}"] = "yes"
        path, resolved = preview(client, data)
        assert not resolved["blockers"]
        assert resolved["operations"][0]["episode_ids"] == [201]
        assert resolved["operations"][0]["basis"] == "Manual override"
        assert resolved["operations"][0]["evidence"]["candidates"][0]["series_id"] == 1
        assert approve(client, path, resolved).status_code == 303
        assert client.get("/series-options?q=9002").text.count("<option") == 2


@pytest.mark.parametrize("flag,expected", [
    ("occupied", "Episode 102 already has a file"),
    ("collision", "Expected destination collides"),
    ("reject", "Candidate rejected"),
])
def test_occupied_pair_collision_and_rejected_metadata(tmp_path, flag, expected):
    app = fixture_app(tmp_path, {flag: True})
    with TestClient(app, base_url="http://localhost") as client:
        data, _ = form_for(app, client, select=1)
        path, payload = preview(client, data)
        assert any(expected in row for row in payload["blockers"])
        assert approve(client, path, payload).status_code == 409


def test_duplicate_assignment_and_csrf(tmp_path):
    app = fixture_app(tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        data, _ = form_for(app, client, select=2)
        first, second = data["selected"]
        data[f"episodes_{second}"] = data[f"episodes_{first}"]
        assert client.post("/plans", data=data | {"csrf": "bad"}).status_code == 403
        assert client.post("/plans", data=data, headers={"Origin": "http://elsewhere"}).status_code == 403
        assert client.post("/plans", data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.get("/", headers={"Host": "wrong.fixture"}).status_code == 400
        _, payload = preview(client, data)
        assert any("assigned to multiple source files" in row for row in payload["blockers"])


@pytest.mark.parametrize("changed_after_approval", [False, True])
def test_pointer_change_invalidates_mapping_approval(tmp_path, changed_after_approval):
    state = {"change": False}

    def inspect(storage, settings):
        sources, issue = fixture_sources(storage, settings)
        if state["change"]:
            sources = tuple(replace(file, identity="changed") if i == 0 else file
                            for i, file in enumerate(sources))
        return sources, issue

    app = fixture_app(tmp_path, inspect=inspect)
    with TestClient(app, base_url="http://localhost") as client:
        data, _ = form_for(app, client, select=1)
        path, payload = preview(client, data)
        if changed_after_approval:
            assert approve(client, path, payload).status_code == 303
            assert client.get(path + "/diagnostic").json()["local_approval"]
        state["change"] = True
        if changed_after_approval:
            client.post("/refresh", data={"csrf": data["csrf"]})
        else:
            assert approve(client, path, payload).status_code == 303
        result = client.get(path + "/diagnostic").json()
        assert not result["local_approval"] and result["stale"]


@pytest.mark.parametrize("change", ["occupied", "collision", "reject"])
def test_fresh_target_or_candidate_change_invalidates_plan(tmp_path, change):
    state = {}
    app = fixture_app(tmp_path, state)
    with TestClient(app, base_url="http://localhost") as client:
        data, _ = form_for(app, client, select=1)
        path, payload = preview(client, data)
        state[change] = True
        assert approve(client, path, payload).status_code == 303
        result = client.get(path + "/diagnostic").json()
        assert result["local_approval"] is None and result["stale"]


def test_enabled_imports_rejected(monkeypatch):
    monkeypatch.setenv("GUARDARR_ENABLE_IMPORTS", "true")
    with pytest.raises(ValueError, match="unavailable"):
        Settings.from_env()
