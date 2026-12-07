import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime

from app.domain import Episode, Inventory, Rule, Series, SourceFile
from app.services.paths import digest


SCHEMA = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY, instance TEXT NOT NULL, download_id TEXT NOT NULL,
    name TEXT NOT NULL, storage TEXT NOT NULL, completed INTEGER,
    state TEXT NOT NULL, issue TEXT NOT NULL, snapshot TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, seen_history INTEGER NOT NULL,
    reused INTEGER NOT NULL DEFAULT 0, dismissed INTEGER NOT NULL DEFAULT 0,
    UNIQUE(instance, download_id)
);
CREATE TABLE files (
    job_id INTEGER NOT NULL REFERENCES jobs(id), relative TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(job_id, relative)
);
CREATE TABLE inventory (
    instance TEXT PRIMARY KEY, payload TEXT NOT NULL, refreshed TEXT NOT NULL
);
CREATE TABLE rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT, instance TEXT NOT NULL, revision INTEGER NOT NULL,
    payload TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, provenance TEXT NOT NULL
);
CREATE TABLE plans (
    id INTEGER PRIMARY KEY, instance TEXT NOT NULL, hash TEXT NOT NULL,
    payload TEXT NOT NULL, created TEXT NOT NULL, approved TEXT, stale TEXT
);
CREATE TABLE audit (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True)


def inventory_identity(inventory):
    snapshot = asdict(inventory)
    for rows in snapshot.values():
        for row in rows:
            del row["raw"]
    return digest(snapshot)


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def session(self, *, write=False):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    def migrate(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.session() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=1")
            elif version != 1:
                raise RuntimeError("Unsupported Guardarr database version")

    @staticmethod
    def log(db, actor, action, detail):
        db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                   (now(), actor, action, encode(detail)))

    def jobs(self, instance):
        with self.session() as db:
            return list(db.execute("SELECT * FROM jobs WHERE instance=? ORDER BY id DESC", (instance,)))

    def job(self, instance, job_id):
        with self.session() as db:
            job = db.execute("SELECT * FROM jobs WHERE instance=? AND id=?", (instance, job_id)).fetchone()
            if job is None:
                return None, ()
            files = db.execute("SELECT data FROM files WHERE job_id=? ORDER BY relative", (job_id,))
            return job, tuple(SourceFile(**json.loads(row["data"])) for row in files)

    def dismiss(self, instance, job_id, dismissed):
        with self.session(write=True) as db:
            updated = db.execute("UPDATE jobs SET dismissed=? WHERE id=? AND instance=?",
                                 (dismissed, job_id, instance))
            if updated.rowcount:
                self.log(db, "local user", "dismissed" if dismissed else "reopened", {"job": job_id})
                if dismissed:
                    self.check_approved_sources(db, instance)
            return bool(updated.rowcount)

    def save_inventory(self, instance, inventory):
        with self.session(write=True) as db:
            db.execute("INSERT OR REPLACE INTO inventory VALUES(?,?,?)",
                       (instance, encode(asdict(inventory)), now()))
            fingerprint = inventory_identity(inventory)
            rows = db.execute("SELECT * FROM plans WHERE instance=? AND stale IS NULL AND approved IS NOT NULL",
                              (instance,)).fetchall()
            for row in rows:
                if json.loads(row["payload"])["inventory_identity"] != fingerprint:
                    self.invalidate(db, row["id"], "Sonarr catalog changed since mapping approval")

    def inventory(self, instance):
        with self.session() as db:
            row = db.execute("SELECT * FROM inventory WHERE instance=?", (instance,)).fetchone()
        if row is None:
            return Inventory((), ()), None
        data = json.loads(row["payload"])
        return Inventory(tuple(Series(**item) for item in data["series"]),
                         tuple(Episode(**item) for item in data["episodes"])), row["refreshed"]

    def rules(self, instance):
        with self.session() as db:
            rows = db.execute("SELECT * FROM rules WHERE instance=? ORDER BY id", (instance,))
            return [(Rule(id=row["id"], revision=row["revision"], **json.loads(row["payload"])),
                     row["created"], json.loads(row["provenance"])) for row in rows]

    def save_rule(self, rule, evidence=None):
        payload = asdict(rule)
        del payload["id"], payload["revision"]
        timestamp = now()
        with self.session(write=True) as db:
            if rule.id is None:
                existing = db.execute("SELECT payload FROM rules WHERE instance=?", (rule.instance,))
                for row in existing:
                    previous = json.loads(row["payload"])
                    scope = ("series_id", "tvdb_id", "season", "fingerprint")
                    if all(previous[key] == payload[key] for key in scope):
                        raise ValueError("A rule already exists for this convention and series season")
                rule_id = db.execute("INSERT INTO rules VALUES(NULL,?,?,?,?,?,?)",
                                     (rule.instance, 1, encode(payload), timestamp, timestamp,
                                      encode(evidence))).lastrowid
            else:
                result = db.execute(
                    "UPDATE rules SET payload=?, revision=revision+1, updated=? "
                    "WHERE id=? AND revision=? AND instance=?",
                    (encode(payload), timestamp, rule.id, rule.revision, rule.instance),
                )
                if not result.rowcount:
                    raise ValueError("Rule revision changed")
                rule_id = rule.id
            self.log(db, "local user", "saved rule", {"rule": rule_id, "previous_revision": rule.revision
                                                     if rule.id is not None else None})
            return rule_id

    def delete_rule(self, instance, rule_id, revision):
        with self.session(write=True) as db:
            result = db.execute("DELETE FROM rules WHERE id=? AND instance=? AND revision=?",
                                (rule_id, instance, revision))
            if not result.rowcount:
                raise ValueError("Rule revision changed")
            self.log(db, "local user", "deleted rule", {"rule": rule_id, "revision": revision})

    def save_plan(self, instance, fingerprint, payload):
        with self.session(write=True) as db:
            plan_id = db.execute("INSERT INTO plans VALUES(NULL,?,?,?,?,NULL,NULL)",
                                 (instance, fingerprint, encode(payload), now())).lastrowid
            self.log(db, "local user", "dry run", {"plan": plan_id, "hash": fingerprint})
            return plan_id

    def plan(self, instance, plan_id):
        with self.session() as db:
            return db.execute("SELECT * FROM plans WHERE instance=? AND id=?", (instance, plan_id)).fetchone()

    def plans(self, instance, job_ids):
        with self.session() as db:
            rows = db.execute("SELECT * FROM plans WHERE instance=? ORDER BY id DESC", (instance,))
            return [row for row in rows if set(job_ids).intersection(json.loads(row["payload"])["jobs"])]

    def approve(self, instance, plan_id, fingerprint, reason=""):
        with self.session(write=True) as db:
            row = db.execute("SELECT * FROM plans WHERE id=? AND instance=?", (plan_id, instance)).fetchone()
            if row is None or row["stale"] or row["hash"] != fingerprint:
                raise ValueError("Plan revision or hash changed")
            if reason:
                self.invalidate(db, plan_id, reason)
            elif not row["approved"]:
                db.execute("UPDATE plans SET approved=? WHERE id=?", (now(), plan_id))
                self.log(db, "local user", "approved mappings", {"plan": plan_id, "hash": fingerprint})

    def invalidate(self, db, plan_id, reason):
        db.execute("UPDATE plans SET stale=?, approved=NULL WHERE id=?", (reason, plan_id))
        self.log(db, "system", "stale plan", {"plan": plan_id, "reason": reason})

    def check_approved_sources(self, db, instance):
        rows = db.execute("SELECT * FROM plans WHERE stale IS NULL AND approved IS NOT NULL").fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload["download_instance"] != instance:
                continue
            for operation in payload["operations"]:
                job = db.execute("SELECT * FROM jobs WHERE id=? AND instance=?",
                                 (operation["job_id"], instance)).fetchone()
                file = db.execute("SELECT data FROM files WHERE job_id=? AND relative=?",
                                  (operation["job_id"], operation["source"]["relative"])).fetchone()
                if (not job or job["dismissed"] or job["storage"] != operation["job_storage"]
                        or job["completed"] != operation["completed"]
                        or job["state"] not in {"ready", "blocked"} or (
                            job["state"] == "blocked"
                            and job["issue"] != "One or more source entries failed pointer validation"
                        ) or not file or json.loads(file["data"]) != operation["source"]):
                    self.invalidate(db, row["id"], "A selected download or source pointer changed")
                    break

    def audit(self):
        with self.session() as db:
            return list(db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 200"))
