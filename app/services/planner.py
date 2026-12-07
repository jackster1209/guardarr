from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, datetime

from app.clients.common import ContractError
from app.db import inventory_identity
from app.domain import Inventory
from app.services.matcher import Matcher
from app.services.paths import PathError, digest, local_library_path, real_directory


INTEGRATION_GATES = (
    "Sonarr manual-import metadata and reprocessing contract pending",
    "Import mode, download identity and exact destination pending sandbox verification",
    "Pointer retention, repair ownership and concurrent import exclusion pending",
)


class Planner:
    def __init__(self, store, settings, sonarr, *, fixture=False):
        self.store = store
        self.settings = settings
        self.sonarr = sonarr
        self.fixture = fixture

    def review(self, job_ids, scope):
        inventory, refreshed = self.store.inventory(self.settings.sonarr_instance)
        rules = [rule for rule, _, _ in self.store.rules(self.settings.sonarr_instance)]
        matcher = Matcher(inventory, rules, self.settings.sonarr_instance)
        if scope is not None and scope not in matcher.series:
            raise ValueError("Selected series is missing from the inventory")
        jobs, sources = [], []
        for job_id in job_ids:
            job, files = self.store.job(self.settings.infini_instance, job_id)
            if job is None:
                raise ValueError("Unknown job")
            jobs.append(job)
            sources.extend((job, entry) for entry in files)
        active = [(job, entry) for job, entry in sources if not entry.ignored]
        matches = iter(matcher.batch([(entry.relative, job["name"]) for job, entry in active], scope))
        entries = []
        for index, (job, source) in enumerate(sources):
            entries.append({
                "index": index, "job": job, "source": source,
                "match": None if source.ignored else next(matches),
                "key": f"{job['id']}:{source.relative}",
            })
        return matcher, refreshed, jobs, entries

    async def build(self, job_ids, scope, selections, resolutions):
        matcher, refreshed, jobs, entries = self.review(job_ids, scope)
        blockers, operations = [], []
        if refreshed is None or (datetime.now(UTC) - datetime.fromisoformat(refreshed)).total_seconds() > max(
                60, self.settings.inventory_seconds * 2):
            blockers.append("Complete Sonarr inventory is unavailable or stale")
        if not selections:
            blockers.append("Select at least one source pointer")
        if scope is None:
            blockers.append("Select the target series for this batch")
        known = {row["key"] for row in entries}
        if set(selections) - known:
            blockers.append("A selected source pointer is missing")
        for row in entries:
            key, job, source, match = (row[name] for name in ("key", "job", "source", "match"))
            if key not in selections:
                continue
            episode_ids = tuple(selections[key])
            prefix = source.relative + " — "
            if job["dismissed"] or job["state"] not in {"ready", "blocked"} or (
                job["state"] == "blocked" and job["issue"] != "One or more source entries failed pointer validation"
            ):
                blockers.append(prefix + "Job is unavailable for review")
            if source.ignored or source.issue or not source.identity or match is None:
                blockers.append(prefix + (source.issue or "Source is excluded or unavailable"))
                continue
            episodes = [matcher.episodes.get(item) for item in episode_ids]
            if (not episodes or None in episodes or len(set(episode_ids)) != len(episode_ids)
                    or any(item.series_id != scope for item in episodes)):
                blockers.append(prefix + "Select unique episode IDs in the target series")
                continue
            best = match.best
            selected_match = next((item for item in match.candidates if item.episode_ids == episode_ids), None)
            owner_override = not best or best.episode_ids != episode_ids
            needs_resolution = match.uncertain or match.scope_conflict or owner_override
            if needs_resolution and key not in resolutions:
                blockers.append(prefix + "Explicitly confirm the unresolved or overridden mapping")
            series = matcher.series[scope]
            operations.append({
                "job_id": job["id"], "download_id": job["download_id"], "name": job["name"],
                "source": asdict(source), "job_storage": job["storage"], "completed": job["completed"],
                "series_id": series.id, "tvdb_id": series.tvdb_id, "series_path": series.path,
                "episode_ids": episode_ids,
                "targets": [{"id": item.id, "season": item.season, "number": item.number,
                             "title": item.title, "absolute": item.absolute} for item in episodes],
                "basis": "Manual override" if owner_override else selected_match.label,
                "resolved": key in resolutions, "evidence": match.evidence(),
            })
        assigned = Counter(item for operation in operations for item in operation["episode_ids"])
        for item, count in sorted(assigned.items()):
            if count > 1:
                blockers.append(f"Episode {item} is assigned to multiple source files")
        for path, count in sorted(Counter(op["source"]["sonarr_path"] for op in operations).items()):
            if count > 1:
                blockers.append(f"Source path {path} is used by multiple jobs")
        for identity, count in Counter(op["source"]["identity"] for op in operations).items():
            if identity and count > 1:
                blockers.append("The same source identity appears more than once")
        if operations:
            await self.check_targets(scope, operations, blockers)
        return {
            "jobs": list(job_ids), "series": scope, "selections": selections, "resolutions": sorted(resolutions),
            "download_instance": self.settings.infini_instance,
            "inventory_identity": inventory_identity(Inventory(tuple(matcher.series.values()),
                                                               tuple(matcher.episodes.values()))),
            "operations": operations, "blockers": list(dict.fromkeys(blockers)),
            "integration_gates": list(INTEGRATION_GATES), "fixture": self.fixture,
        }

    async def check_targets(self, scope, operations, blockers):
        try:
            fresh = {item.id: item for item in await self.sonarr.episodes(scope)}
            files = await self.sonarr.episode_files(scope)
        except ContractError as error:
            blockers.append("Fresh Sonarr target checks failed — " + str(error))
            return
        paths = {row["path"] for row in files}
        for operation in operations:
            for target in operation["targets"]:
                row = fresh.get(target["id"])
                if row is None or (row.season, row.number, row.title, row.absolute) != (
                    target["season"], target["number"], target["title"], target["absolute"]
                ):
                    blockers.append(f"Episode {target['id']} changed since inventory refresh")
                elif row.has_file is True or (row.file_id is not None and row.file_id > 0):
                    blockers.append(f"Episode {row.id} already has a file")
                elif row.has_file is not False or row.file_id != 0:
                    blockers.append(f"Episode {row.id} has unknown file association")
            if operation["source"]["sonarr_path"] in paths:
                blockers.append("Source path is already registered as an episode file")
            if not self.fixture:
                try:
                    series_dir = local_library_path(operation["series_path"], self.settings)
                    if not series_dir.is_relative_to(self.settings.library_root):
                        raise PathError("Series path is outside the configured library root")
                    real_directory(series_dir)
                except (PathError, OSError):
                    blockers.append("Target series directory is outside the library root or unavailable")
        if self.fixture:
            await self.check_fixture_destinations(scope, operations, paths, blockers)

    async def check_fixture_destinations(self, scope, operations, paths, blockers):
        by_job = defaultdict(list)
        for operation in operations:
            by_job[operation["job_storage"]].append(operation)
        destinations = set()
        for storage, planned in by_job.items():
            try:
                candidates = await self.sonarr.preview_metadata(scope, storage, planned)
            except ContractError as error:
                blockers.append("Fixture preview failed — " + str(error))
                continue
            for operation, candidate in zip(planned, candidates, strict=True):
                filename = operation["source"]["relative"]
                if (not candidate or not isinstance(candidate.get("rejections"), list)
                        or not candidate.get("quality") or not candidate.get("languages")):
                    blockers.append(filename + " — Candidate metadata missing")
                    continue
                if candidate["rejections"]:
                    blockers.append(filename + " — Candidate rejected: " + str(candidate["rejections"]))
                destination = candidate.get("fixtureDestination")
                if (not isinstance(destination, str) or not destination
                        or candidate.get("fixtureDestinationExists") is not False
                        or destination in paths or destination in destinations):
                    blockers.append(filename + " — Expected destination collides or is unknown")
                if isinstance(destination, str):
                    destinations.add(destination)
                operation["mock_metadata"] = candidate

    @staticmethod
    def fingerprint(payload):
        return digest(payload)
