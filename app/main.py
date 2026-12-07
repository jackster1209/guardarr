import asyncio
import hmac
import json
import re
import secrets
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.clients.common import ContractError, new_http, redact
from app.clients.infinidysk import InfiniDysk
from app.clients.sonarr import Sonarr
from app.config import Settings
from app.db import Store, now
from app.fixtures import FixtureSonarr, fixture_response, fixture_sources
from app.services.discovery import Discovery
from app.services.paths import inspect_sources
from app.services.planner import Planner
from app.services.rules import rule_from_plan, rule_values, validate_evidence


HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\.[a-f0-9]{64}")


def sign_csrf(request, nonce):
    return hmac.digest(request.app.state.csrf_secret, nonce.encode(), "sha256").hex()


def valid_csrf(request, token):
    if not TOKEN.fullmatch(token):
        return False
    nonce, signature = token.split(".")
    return hmac.compare_digest(sign_csrf(request, nonce), signature)


class Worker:
    def __init__(self, settings, store, discovery, sonarr):
        self.settings = settings
        self.store = store
        self.discovery = discovery
        self.sonarr = sonarr
        self.health = {"InfiniDysk": "Waiting for first scan", "Sonarr": "Waiting for inventory"}
        self.inventory_due = 0
        self.inventory_ok = False
        self.backoff = 1
        self.lock = asyncio.Lock()

    async def update(self, force=False):
        async with self.lock:
            if force or monotonic() >= self.inventory_due:
                try:
                    inventory = await self.sonarr.inventory()
                    await asyncio.to_thread(self.store.save_inventory, self.settings.sonarr_instance, inventory)
                    self.health["Sonarr"] = f"{self.sonarr.prefix} · {len(inventory.series)} series · {now()}"
                    self.inventory_due = monotonic() + self.settings.inventory_seconds
                    self.inventory_ok = True
                except ContractError as error:
                    self.health["Sonarr"] = str(error)
                    self.inventory_due = monotonic() + min(60, self.settings.inventory_seconds)
                    self.inventory_ok = False
            try:
                await self.discovery.refresh()
                self.health["InfiniDysk"] = f"Queue and history scanned · {now()}"
                self.backoff = 1
                return True
            except ContractError as error:
                self.health["InfiniDysk"] = str(error)
                self.backoff = min(self.backoff * 2, 16)
                return False

    async def loop(self):
        while True:
            await asyncio.sleep(min(240, self.settings.poll_seconds * self.backoff))
            await self.update()


def ids(values, *, deduplicate=True):
    try:
        output = [int(value) for value in values]
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid identifiers") from None
    if len(output) > 100 or any(not 0 < value <= 2**63 - 1 for value in output):
        raise HTTPException(400, "Invalid identifiers")
    return list(dict.fromkeys(output)) if deduplicate else output


def render(request, template, **data):
    settings = request.app.state.settings
    csrf = request.cookies.get("guardarr_csrf", "")
    fresh = not valid_csrf(request, csrf)
    if fresh:
        nonce = secrets.token_urlsafe(32)
        csrf = nonce + "." + sign_csrf(request, nonce)
    response = templates.TemplateResponse(
        request=request, name=template, context={"csrf": csrf, "fixture": settings.fixture_mode, **data},
    )
    if fresh:
        response.set_cookie("guardarr_csrf", csrf, httponly=True, samesite="strict",
                            secure=(settings.public_origin or str(request.base_url)).startswith("https://"))
    return response


async def local_form(request):
    settings = request.app.state.settings
    expected = settings.public_origin or str(request.base_url).rstrip("/")
    if request.headers.get("sec-fetch-site") == "cross-site" or (
            request.headers.get("origin") not in {None, expected}):
        raise HTTPException(403, "Same-origin form required")
    size = request.headers.get("content-length", "")
    if not size.isascii() or not size.isdigit() or len(size) > 6 or int(size) > 300_000:
        raise HTTPException(413, "Form is too large")
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        raise HTTPException(415, "Expected a URL-encoded form")
    form = await request.form()
    token = form.get("csrf", "")
    cookie = request.cookies.get("guardarr_csrf", "")
    if not valid_csrf(request, token) or not TOKEN.fullmatch(cookie) or not hmac.compare_digest(token, cookie):
        raise HTTPException(403, "Form token is missing or expired")
    return form


def grouped_jobs(store, settings):
    jobs = store.jobs(settings.infini_instance)
    inventory, _ = store.inventory(settings.sonarr_instance)
    names = {row.id: f"{row.title} ({row.year or 'year unknown'})" for row in inventory.series}
    groups = {}
    labels, latest = {}, {}
    for row in store.plans(settings.sonarr_instance, [job["id"] for job in jobs]):
        payload = json.loads(row["payload"])
        for job_id in payload["jobs"]:
            latest.setdefault(job_id, row)
        seasons = {target["season"] for op in payload["operations"] for target in op["targets"]}
        label = names.get(payload["series"])
        if label:
            if len(seasons) == 1:
                label += f" · Season {next(iter(seasons))}"
            for job_id in payload["jobs"]:
                labels.setdefault(job_id, label)
    jobs = [dict(row) for row in jobs]
    for job in jobs:
        plan = latest.get(job["id"])
        if job["state"] == "ready" and plan:
            job["state"] = "approved" if plan["approved"] and not plan["stale"] else "needs_review"
        label = "Dismissed" if job["dismissed"] else labels.get(job["id"], "Unassigned")
        groups.setdefault(label, []).append(job)
    return jobs, groups


def create_app(settings=None, transport=None, inspect=None):
    settings = settings if settings is not None else Settings.from_env()
    if settings.fixture_mode:
        settings = replace(settings, sonarr_url="http://sonarr.fixture", infini_url="http://infinidysk.fixture",
                           sonarr_key="fixture-sonarr", infini_key="fixture-sab", sonarr_prefix="auto",
                           sonarr_instance="fixture:" + settings.sonarr_instance,
                           infini_instance="fixture:" + settings.infini_instance)
        transport = transport or httpx.MockTransport(fixture_response)
        inspect = inspect or fixture_sources

    @asynccontextmanager
    async def lifespan(app):
        store = Store(settings.db)
        store.migrate()
        async with new_http(transport) as http:
            sonarr = (FixtureSonarr if settings.fixture_mode else Sonarr)(http, settings)
            discovery = Discovery(store, InfiniDysk(http, settings), settings, inspect or inspect_sources)
            worker = Worker(settings, store, discovery, sonarr)
            app.state.store = store
            app.state.planner = Planner(store, settings, sonarr, fixture=settings.fixture_mode)
            app.state.worker = worker
            if settings.fixture_mode:
                await worker.update()
            task = asyncio.create_task(background(worker))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def background(worker):
        if not settings.fixture_mode:
            await worker.update()
        await worker.loop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.csrf_secret = secrets.token_bytes(32)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts), www_redirect=False)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def safe_headers(request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    async def health():
        return {"status": "ok", "imports": "disabled"}

    @app.get("/")
    async def dashboard(request: Request):
        jobs, groups = grouped_jobs(app.state.store, settings)
        return render(request, "dashboard.html", jobs=jobs, groups=groups, health=app.state.worker.health)

    @app.post("/refresh")
    async def refresh(request: Request):
        await local_form(request)
        await app.state.worker.update(force=True)
        return RedirectResponse("/", 303)

    @app.get("/review")
    async def review(request: Request):
        job_ids = ids(request.query_params.getlist("jobs"))
        scope = ids([request.query_params["series"]])[0] if request.query_params.get("series") else None
        if not job_ids:
            return RedirectResponse("/", 303)
        try:
            matcher, refreshed, jobs, entries = await asyncio.to_thread(app.state.planner.review, job_ids, scope)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        inventory = sorted(matcher.series.values(), key=lambda row: (row.title.casefold(), row.year or 0, row.id))
        episodes = sorted(matcher.by_series[scope], key=lambda row: (row.season, row.number, row.id))
        return render(request, "review.html", entries=entries, jobs=jobs, scope=scope, refreshed=refreshed,
                      series=inventory, episode_lookup=matcher.episodes, series_lookup=matcher.series,
                      episodes=episodes, query=urlencode([("jobs", value) for value in job_ids]),
                      prior=app.state.store.plans(settings.sonarr_instance, job_ids))

    @app.get("/series-options")
    async def series_options(request: Request, q: str = "", current: int | None = None):
        cached, _ = app.state.store.inventory(settings.sonarr_instance)
        series = sorted((row for row in cached.series if row.id == current or q.casefold() in
                         f"{row.title} {row.year} {row.tvdb_id} {' '.join(row.aliases)}".casefold()),
                        key=lambda row: (row.title.casefold(), row.year or 0, row.id))
        return render(request, "series_options.html", series=series, scope=current)

    @app.post("/plans")
    async def new_plan(request: Request):
        form = await local_form(request)
        job_ids = ids(form.getlist("jobs"))
        scopes = ids(form.getlist("series"))
        if not job_ids or len(scopes) != 1:
            raise HTTPException(400, "Choose jobs and one target series")
        selected_indices = ids(form.getlist("selected"))
        selections, resolutions = {}, set()
        try:
            for index in selected_indices:
                key = form.get(f"key_{index}")
                if not key or key in selections:
                    raise ValueError("Unknown or duplicated selected source")
                values = form.get(f"episodes_{index}", "").replace(",", " ").split()
                proposed = form.get(f"candidate_{index}", "").split()
                selections[key] = ids(values or proposed, deduplicate=False)
                if form.get(f"resolve_{index}") == "yes":
                    resolutions.add(key)
            healthy = await app.state.worker.update()
            payload = await app.state.planner.build(job_ids, scopes[0], selections, resolutions)
            if not healthy:
                payload["blockers"].append("Fresh downloader scan unavailable")
            if not app.state.worker.inventory_ok:
                payload["blockers"].append("Fresh inventory scan unavailable")
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        plan_id = app.state.store.save_plan(settings.sonarr_instance, app.state.planner.fingerprint(payload), payload)
        return RedirectResponse(f"/plans/{plan_id}", 303)

    def get_plan(plan_id):
        row = app.state.store.plan(settings.sonarr_instance, plan_id)
        if row is None:
            raise HTTPException(404, "Plan not found")
        return row, json.loads(row["payload"])

    @app.get("/plans/{plan_id}")
    async def show_plan(request: Request, plan_id: int):
        row, payload = get_plan(plan_id)
        query = urlencode([("jobs", item) for item in payload["jobs"]] + [("series", payload["series"])])
        return render(request, "plan.html", plan=row, payload=payload, query=query)

    @app.get("/plans/{plan_id}/diagnostic")
    async def diagnostic(plan_id: int):
        row, payload = get_plan(plan_id)
        return JSONResponse(redact({"plan": plan_id, "hash": row["hash"], "local_approval": row["approved"],
                                    "stale": row["stale"], **payload}, settings.secrets),
                            headers={"Content-Disposition": f'attachment; filename="guardarr-plan-{plan_id}.json"'})

    @app.post("/plans/{plan_id}/approve")
    async def approve(request: Request, plan_id: int):
        form = await local_form(request)
        row, payload = get_plan(plan_id)
        if (form.get("hash") != row["hash"] or payload["blockers"] or row["stale"]
                or not payload["operations"] or form.get("confirm") != "yes"):
            raise HTTPException(409, "This plan cannot be approved")
        healthy = await app.state.worker.update(force=True)
        try:
            fresh = await app.state.planner.build(payload["jobs"], payload["series"], payload["selections"],
                                                  set(payload["resolutions"]))
        except ValueError:
            fresh = None
        reason = ""
        if (not healthy or not app.state.worker.inventory_ok or fresh is None
                or app.state.planner.fingerprint(fresh) != row["hash"]):
            reason = "Sources, target state or evidence changed or could not be rechecked"
        try:
            app.state.store.approve(settings.sonarr_instance, plan_id, row["hash"], reason)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return RedirectResponse(f"/plans/{plan_id}", 303)

    @app.post("/jobs/{job_id}/dismiss")
    async def dismiss(request: Request, job_id: int):
        form = await local_form(request)
        if not app.state.store.dismiss(settings.infini_instance, job_id, form.get("dismiss") == "yes"):
            raise HTTPException(404, "Job not found")
        return RedirectResponse("/", 303)

    @app.get("/rules")
    async def rules(request: Request):
        inventory, _ = app.state.store.inventory(settings.sonarr_instance)
        return render(request, "rules.html", rows=app.state.store.rules(settings.sonarr_instance),
                      series={row.id: row for row in inventory.series})

    @app.post("/plans/{plan_id}/rule")
    async def new_rule(request: Request, plan_id: int):
        form = await local_form(request)
        row, payload = get_plan(plan_id)
        if not row["approved"] or row["stale"]:
            raise HTTPException(409, "Approve the mappings before saving a rule")
        try:
            rule = rule_from_plan(payload, settings.sonarr_instance, form.get("offset"), form.get("span"),
                                  form.get("explicit"))
            healthy = await app.state.worker.update(force=True)
            fresh = await app.state.planner.build(payload["jobs"], payload["series"], payload["selections"],
                                                  set(payload["resolutions"]))
            if (not healthy or not app.state.worker.inventory_ok or fresh["blockers"]
                    or app.state.planner.fingerprint(fresh) != row["hash"]):
                raise ValueError("Approved mapping evidence is currently unavailable or blocked")
            if form.get("save") == "yes":
                app.state.store.save_rule(rule, {"plan": plan_id, "hash": row["hash"],
                                                 "approved": row["approved"]})
                return RedirectResponse("/rules", 303)
        except (ValueError, TypeError) as error:
            raise HTTPException(400, redact(str(error), settings.secrets)) from None
        return render(request, "rule_preview.html", plan=row, rule=rule, payload=payload)

    @app.post("/rules/{rule_id}")
    async def change_rule(request: Request, rule_id: int):
        form = await local_form(request)
        matches = [(rule, provenance) for rule, _, provenance in app.state.store.rules(settings.sonarr_instance)
                   if rule.id == rule_id]
        if not matches:
            raise HTTPException(404, "Rule not found")
        rule, provenance = matches[0]
        try:
            if int(form.get("revision", "0")) != rule.revision:
                raise ValueError("Rule revision changed")
            if form.get("delete") == "yes":
                app.state.store.delete_rule(settings.sonarr_instance, rule_id, rule.revision)
            else:
                offset, span, explicit = rule_values(form.get("offset"), form.get("span"), form.get("explicit"))
                changed = replace(rule, offset=offset, span=span, explicit=explicit,
                                  enabled=form.get("enabled") == "yes")
                if (offset, span, explicit) != (rule.offset, rule.span, rule.explicit):
                    _, original = get_plan(provenance["plan"])
                    validate_evidence(changed, original)
                app.state.store.save_rule(changed)
        except (ValueError, TypeError) as error:
            raise HTTPException(400, redact(str(error), settings.secrets)) from None
        return RedirectResponse("/rules", 303)

    @app.get("/audit")
    async def audit(request: Request):
        return render(request, "audit.html", rows=app.state.store.audit())

    @app.get("/settings")
    async def settings_page(request: Request):
        return render(request, "settings.html", health=app.state.worker.health, settings=settings)

    return app
