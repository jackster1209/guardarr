import asyncio
from collections import defaultdict
from dataclasses import asdict

from app.db import encode, now


QUEUE_PROGRESS = {"Queued", "Downloading", "Paused", "Fetching", "Checking", "Extracting",
                  "Verifying", "Repairing", "Moving", "Running", "Completed"}
FAILURES = {"Failed", "Deleted", "Aborted"}


class Discovery:
    def __init__(self, store, client, settings, inspect):
        self.store = store
        self.client = client
        self.settings = settings
        self.inspect = inspect
        self.lock = asyncio.Lock()

    async def refresh(self):
        async with self.lock:
            # Read queue first so a transition to history during the scan has a chance to be seen.
            queue = await self.client.scan("queue")
            history = await self.client.scan("history")
            await asyncio.to_thread(self.reconcile, queue, history)

    def reconcile(self, queue, history):
        observations = defaultdict(list)
        for in_history, downloads in ((False, queue), (True, history)):
            for download in downloads:
                if download.category == self.settings.category:
                    observations[download.id].append((in_history, download))
        instance = self.settings.infini_instance
        existing = {job["download_id"]: job for job in self.store.jobs(instance)}
        changes = []
        for key, observations_for_job in sorted(observations.items()):
            histories = [row for in_history, row in observations_for_job if in_history]
            row = histories[0] if histories else observations_for_job[0][1]
            prior = existing.get(key)
            reused = (
                len({item.name for _, item in observations_for_job}) > 1
                or len({item.storage for item in histories if item.storage}) > 1
                or len({item.completed for item in histories if item.completed}) > 1
                or bool(prior and (prior["reused"] or prior["name"] != row.name
                                  or histories and prior["storage"] and row.storage
                                  and prior["storage"] != row.storage
                                  or histories and prior["completed"] and row.completed
                                  and prior["completed"] != row.completed))
            )
            state, issue, files = self.classify(row, histories, prior, reused)
            changes.append((row, bool(histories), bool(reused), state, issue, files))
        timestamp = now()
        with self.store.session(write=True) as db:
            for row, in_history, reused, state, issue, files in changes:
                prior = existing.get(row.id)
                if prior and prior["state"] == "imported":
                    continue
                db.execute("""
                    INSERT INTO jobs(instance,download_id,name,storage,completed,state,issue,
                                     snapshot,first_seen,last_seen,seen_history,reused)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(instance,download_id) DO UPDATE SET
                      storage=CASE WHEN jobs.storage='' THEN excluded.storage ELSE jobs.storage END,
                      completed=COALESCE(jobs.completed,excluded.completed),state=excluded.state,
                      issue=excluded.issue,snapshot=excluded.snapshot,last_seen=excluded.last_seen,
                      seen_history=MAX(jobs.seen_history,excluded.seen_history),reused=excluded.reused
                    """, (instance, row.id, row.name, row.storage if in_history else "",
                          row.completed if in_history else None, state, issue, encode(row.snapshot),
                          timestamp, timestamp, in_history, reused))
                job_id = db.execute("SELECT id FROM jobs WHERE instance=? AND download_id=?",
                                    (instance, row.id)).fetchone()[0]
                if files is not None:
                    db.execute("DELETE FROM files WHERE job_id=?", (job_id,))
                    db.executemany("INSERT INTO files VALUES(?,?,?)",
                                   [(job_id, file.relative, encode(asdict(file))) for file in files])
                if prior is None or (prior["state"], prior["issue"]) != (state, issue):
                    self.store.log(db, "system", state, {"job": job_id, "reason": issue})
            for key in existing.keys() - observations.keys():
                prior = existing[key]
                issue = "Missing from the latest complete queue and history scan"
                if prior["state"] in {"imported", "failed_download"} or prior["issue"] == issue or prior["reused"]:
                    continue
                db.execute("UPDATE jobs SET state='blocked', issue=? WHERE id=?", (issue, prior["id"]))
                self.store.log(db, "system", "blocked", {"job": prior["id"], "reason": issue})
            self.store.check_approved_sources(db, instance)

    def classify(self, row, histories, prior, reused):
        if reused:
            return "blocked", "Download ID reused with conflicting metadata", None
        if len({item.status for item in histories}) > 1:
            return "blocked", "History contains inconsistent statuses", None
        if row.status in FAILURES:
            return "failed_download", "Downloader reported a failed or expired job", None
        if histories and row.status == "Completed":
            files, issue = self.inspect(row.storage, self.settings)
            if issue or any(file.issue for file in files):
                return "blocked", issue or "One or more source entries failed pointer validation", files
            return "ready", "", files
        if not histories and row.status in QUEUE_PROGRESS:
            if prior and prior["seen_history"]:
                return "blocked", "A historical job reappeared in queue without a history record", None
            return "downloading", "", None
        return "blocked", "Unrecognized downloader status", None
