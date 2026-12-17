"""Local chapter dispatch and acceptance for manually attached Codex Desktop agents."""
import argparse
import efficiency as ef
import native_reuse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from runtime import JobError, digest, encode, file_digest, find_native_thread, read, write
from translate import exact_candidates, packets, review_decisions, structure_check, term_rows

ROLES = {"source": "source", "draft": "translator", "repair": "translator",
         "adjudication": "adjudicator", "review": "reviewer", "volume_review": "volume_reviewer"}
CHECKS = ("source", "notes", "terminology")
CAPACITY = 3
REPAIR_LIMIT = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chapters (id TEXT PRIMARY KEY, roster TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, chapter TEXT, stage TEXT NOT NULL, role TEXT NOT NULL,
    state TEXT NOT NULL, input TEXT NOT NULL, lease TEXT, until REAL, worker TEXT, thread TEXT,
    receipt_sha TEXT, reason TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs (state, stage);
CREATE TABLE IF NOT EXISTS assignments (
    chapter TEXT, role TEXT NOT NULL, worker TEXT NOT NULL, thread TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actor_history ON assignments (thread, worker);
CREATE TABLE IF NOT EXISTS acceptances (id TEXT PRIMARY KEY, proof TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def pin(ref):
    path = Path(ref["path"]).resolve()
    sha = ref["sha256"]
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha) or not path.is_file() or file_digest(path) != sha:
        raise JobError("pinned_file_changed")
    return {"path": str(path), "sha256": sha}


def read_pin(ref):
    data = Path(ref["path"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise JobError("pinned_file_changed")
    return json.loads(data)


def valid_roster(roster):
    return isinstance(roster, list) and roster and all(isinstance(uid, str) and uid for uid in roster) and len(
        set(roster)) == len(roster)


class DesktopQueue:
    def __init__(self, state, clock=time.time):
        self.state = Path(state).resolve()
        self.database = self.state / "desktop.sqlite3"
        self.clock = clock

    def freeze_artifact(self, ref):
        data = Path(ref["path"]).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if sha != ref["sha256"]:
            raise JobError("pinned_file_changed")
        parsed = json.loads(data)
        path = self.state / "desktop-artifacts" / (sha + ".json")
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.{uuid4().hex}")
            try:
                temporary.write_bytes(data)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        frozen = {"path": str(path), "sha256": sha}
        pin(frozen)
        return frozen, parsed

    def freeze_input(self, data):
        sha = hashlib.sha256((encode(data) + "\n").encode()).hexdigest()
        path = self.state / "desktop-inputs" / (sha + ".json")
        if not path.is_file():
            write(path, data)
        return pin({"path": str(path), "sha256": sha})

    @contextmanager
    def transaction(self, *, create=False, readonly=False):
        if create:
            self.state.mkdir(parents=True, exist_ok=True)
        else:
            if not self.database.is_file():
                raise JobError("desktop_state_uninitialized")
        uri = self.database.as_uri() + "?mode=" + ("rwc" if create else "ro" if readonly else "rw")
        db = sqlite3.connect(uri, uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            if create:
                db.executescript(SCHEMA)
            db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def initialize(self, manifest, budget=7200):
        if type(budget) is not int or budget < 1:
            raise ValueError("The packet budget must be a positive integer")
        edition = pin(manifest["edition"])
        refs = [edition]
        if manifest.get("source_map"):
            from source_map import check_source_map
            mapping = pin(manifest["source_map"])
            check_source_map(edition, mapping)
            refs.append(mapping)
        refs.extend(pin(ref) for ref in manifest.get("witnesses", []))
        prepared = list(manifest["chapters"])
        if not prepared or len({chapter["id"] for chapter in prepared}) != len(prepared):
            raise ValueError("The manifest needs distinct, ordered chapter IDs")
        total = sum(len(chapter.get("unit_ids", chapter.get("units", []))) for chapter in prepared)
        config = {"manifest_sha256": digest(manifest), "pins": refs, "budget": budget, "total_units": total}
        native_reuse.configure(manifest,config)
        with self.transaction(create=True) as db:
            if existing := db.execute("SELECT config FROM settings").fetchone():
                if json.loads(existing["config"]) != config:
                    raise JobError("desktop_manifest_changed")
                return
            db.execute("INSERT INTO settings VALUES (?)", (encode(config),))
            all_ids = set()
            for chapter in prepared:
                roster = chapter.get("unit_ids", [unit["id"] for unit in chapter.get("units", [])])
                if not valid_roster(roster) or all_ids.intersection(roster):
                    raise ValueError("Duplicate, absent or invalid chapter unit IDs")
                all_ids.update(roster)
                descriptor = {**chapter, "unit_ids": roster}
                db.execute("INSERT INTO chapters VALUES (?, ?)", (chapter["id"], encode(roster)))
                descriptor_ref = self.freeze_input(descriptor)
                witnesses = [{**item, "path": str(Path(item["path"]).resolve())}
                             for item in chapter.get("witnesses", [])]
                payload = {"unit_ids": roster, "descriptor": descriptor_ref,
                           "pins": [*refs, descriptor_ref, *witnesses]}
                source = self.add_job(db, chapter["id"], "source", payload)
                self.preapprove(db, source, chapter)
            self.event(db, "initialized", {"chapters": len(prepared), "total_units": len(all_ids)})

    def preapprove(self, db, source, chapter):
        db.execute("SAVEPOINT chapter_approval")
        try:
            marker = chapter.get("approval_file")
            if marker and Path(marker).is_file():
                path = Path(marker).resolve()
                approval_ref = {"path": str(path), "sha256": file_digest(path)}
                approval = read_pin(approval_ref)
                if self.is_approved(approval):
                    approval_ref, approval = self.freeze_artifact(approval_ref)
                    self.release_chapter(db, source, approval, approval_ref)
            elif not marker and self.is_approved(chapter):
                self.release_chapter(db, source, chapter)
        except (JobError, OSError, ValueError, KeyError, TypeError) as error:
            db.execute("ROLLBACK TO chapter_approval")
            reason = error.outcome if isinstance(error, JobError) else "invalid_chapter_approval"
            self.block(db, source, reason)
        finally:
            db.execute("RELEASE chapter_approval")

    @staticmethod
    def is_approved(approval):
        return not approval.get("source_holds") and all(approval.get("approval", {}).get(key) is True for key in CHECKS)

    @staticmethod
    def event(db, kind, detail):
        db.execute("INSERT INTO events (kind, detail) VALUES (?, ?)", (kind, encode(detail)))

    def add_job(self, db, chapter, stage, payload, reason=None):
        identity = digest([chapter, stage, payload])
        state = "blocked" if reason else "ready"
        db.execute("INSERT INTO jobs (id, chapter, stage, role, state, input, reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (identity, chapter, stage, ROLES[stage], state, encode(payload), reason))
        self.event(db, state, {"job": identity, "chapter": chapter, "stage": stage,
                               "units": len(payload.get("unit_ids", [])), **({"reason": reason,
                                   "unit_ids": payload["unit_ids"], "findings": payload["findings"]} if reason else {})})
        return db.execute("SELECT * FROM jobs WHERE id = ?", (identity,)).fetchone()

    def release_chapter(self, db, source, approval, approval_ref=None):
        chapter = source["chapter"]
        payload = json.loads(source["input"])
        base = read_pin(payload["descriptor"])
        roster = payload["unit_ids"]
        if approval["id"] != chapter:
            raise JobError("approval_for_wrong_chapter")
        if not self.is_approved(approval):
            raise JobError("source_or_terms_hold")
        merged = {**base, **approval}
        units, terms = merged["units"], merged.get("terms", [])
        if [unit["id"] for unit in units] != roster:
            raise JobError("approval_changed_source_roster")
        witnesses = [*payload["pins"], *merged.get("witnesses", []), *merged.get("desktop", {}).get("inputs", [])]
        if merged.get("positioned_witnesses"):
            from visual import current_decisions, identify
            path = Path(merged["positioned_witnesses"]).resolve()
            positioned_ref = {"path": str(path), "sha256": file_digest(path)}
            positioned = read_pin(positioned_ref)
            if positioned.get("edition_sha256") != payload["pins"][0]["sha256"]:
                raise JobError("visual_witness_for_wrong_edition")
            cases = identify(positioned)
            reviews = current_decisions(self.state, cases)
            expected = merged.get("approved_visual_receipts") or {}
            if any(reviews.get(case["id"], {}).get("status") != "verified" or
                   reviews[case["id"]]["receipt_key"] != expected.get(case["id"]) for case in cases):
                raise JobError("awaiting_visual_source_approval")
            witnesses.append(positioned_ref)
            for key in {reviews[case["id"]]["receipt_key"] for case in cases}:
                path = (self.state / "jobs" / key / "receipt.json").resolve()
                witnesses.append({"path": str(path), "sha256": file_digest(path)})
        pins = list({ref["path"]: ref for ref in [pin(item) for item in witnesses]}.values())
        if approval_ref:
            read_pin(approval_ref)
            pins.append(approval_ref)
        config = json.loads(db.execute("SELECT config FROM settings").fetchone()["config"])
        version={}
        reused=set()
        if config.get("native_root"):
            version=native_reuse.fingerprints(config,chapter,units,terms,merged)
            reused=native_reuse.reuse(self,db,config,chapter,units,version)
        for batch in packets(units, terms, config["budget"]):
            batch=[u for u in batch if u["id"] not in reused]
            if not batch: continue
            scoped_terms = term_rows(batch, terms, False)
            data = {"units": batch, "terms": scoped_terms}
            packet_ref = self.freeze_input(data)
            ids = [unit["id"] for unit in batch]
            self.add_job(db, chapter, "draft", {"unit_ids": ids, "source_sha256": {
                unit["id"]: digest(unit) for unit in batch}, "terms_sha256": digest(scoped_terms),
                "packet": packet_ref, "pins": pins, "round": 0,
                **({"reuse_keys":{i:version[i] for i in ids},"native_root":config["native_root"]} if version else {})})
        db.execute("UPDATE jobs SET state = 'complete', reason = NULL WHERE id = ?", (source["id"],))
        self.event(db, "chapter_approved", {"chapter": chapter, "units": len(roster)})
        if reused: self.maybe_volume(db)

    def approve(self, chapter, path):
        path = Path(path).resolve()
        ref = {"path": str(path), "sha256": file_digest(path)}
        with self.transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE chapter = ? AND stage = 'source'", (chapter,)).fetchone()
            if not job or job["state"] not in {"ready", "blocked"}:
                raise JobError("source_job_unavailable")
            ref, approval = self.freeze_artifact(ref)
            self.release_chapter(db, job, approval, ref)
        return {"chapter": chapter, "approved": True}

    def expire(self, db):
        expired = db.execute("SELECT * FROM jobs WHERE state = 'leased' AND until <= ?", (self.clock(),)).fetchall()
        for row in expired:
            db.execute("UPDATE jobs SET state = 'ready', lease = NULL, until = NULL, worker = NULL, thread = NULL "
                       "WHERE id = ?", (row["id"],))
            self.event(db, "recovered", {"job": row["id"], "chapter": row["chapter"], "stage": row["stage"]})
        return len(expired)

    def recover(self):
        with self.transaction() as db:
            return {"recovered": self.expire(db)}

    @staticmethod
    def independent(db, job, worker, thread):
        for actor in db.execute("SELECT * FROM assignments WHERE worker = ? OR thread = ?", (worker, thread)):
            if actor["role"] == job["role"]:
                continue
            if actor["thread"] == thread or actor["chapter"] == job["chapter"] or (
                    actor["chapter"] is None or job["chapter"] is None):
                return False
        return True

    @staticmethod
    def lease_seconds(seconds):
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValueError("Lease length must be between 1 and 86400 seconds")
        return seconds

    def claim(self, role, worker, thread, seconds=1800):
        if role not in ROLES.values() or not worker.strip() or not thread.strip():
            raise ValueError("Provide a valid role, worker and native thread")
        self.lease_seconds(seconds)
        with self.transaction() as db:
            self.expire(db)
            if (self.state / "PAUSED").exists():
                return {"job": None, "reason": "paused"}
            active = db.execute("SELECT worker, thread FROM jobs WHERE state = 'leased'").fetchall()
            root=json.loads(db.execute("select config from settings").fetchone()[0]).get("native_root")
            limit=CAPACITY
            if root:
                ef.identity(root,thread)
                limit=ef.guard(self.state,root)
                if not limit: return {"job":None,"reason":"budget_or_meter_pause"}
            if len(active) >= limit:
                return {"job": None, "reason": "capacity"}
            if any(row["thread"] == thread or row["worker"] == worker for row in active):
                return {"job": None, "reason": "actor_already_active"}
            ready = db.execute("SELECT * FROM jobs WHERE state = 'ready' AND role = ? "
                               "ORDER BY CASE stage WHEN 'adjudication' THEN 0 WHEN 'repair' THEN 1 ELSE 2 END, rowid", (role,)).fetchall()
            for row in ready:
                if not self.independent(db, row, worker, thread):
                    continue
                payload = json.loads(row["input"])
                if row["stage"] == "review" and payload["round"] >= REPAIR_LIMIT and any(
                    actor["worker"] == worker or actor["thread"] == thread for actor in payload["review_actors"]
                ):
                    continue
                try:
                    self.check_payload(payload)
                except (JobError, OSError, ValueError):
                    self.block(db, row, "pinned_input_invalid")
                    continue
                lease = uuid4().hex
                until = self.clock() + seconds
                db.execute("UPDATE jobs SET state = 'leased', lease = ?, until = ?, worker = ?, thread = ? "
                           "WHERE id = ?", (lease, until, worker, thread, row["id"]))
                db.execute("INSERT INTO assignments VALUES (?, ?, ?, ?)", (row["chapter"], role, worker, thread))
                if root:
                    self.event(db,"meter",dict(job=row["id"],stage=row["stage"],actor=thread,event="claim",at=self.clock()))
                response = {"job": row["id"], "chapter": row["chapter"], "stage": row["stage"], "role": role,
                            "lease": lease, "until": until, "worker": worker, "thread": thread,
                            "input_sha256": digest(payload), "input": payload}
                return response
        return {"job": None, "reason": "no_eligible_work"}

    def renew(self, job, lease, seconds=1800):
        self.lease_seconds(seconds)
        with self.transaction() as db:
            until = self.clock() + seconds
            cursor = db.execute("UPDATE jobs SET until = ? WHERE id = ? AND lease = ? AND state = 'leased' AND until > ?",
                                (until, job, lease, self.clock()))
            if cursor.rowcount != 1:
                raise JobError("lease_lost")
        return {"job": job, "until": until}

    def block(self, db, job, reason, evidence=None):
        db.execute("UPDATE jobs SET state = 'blocked', reason = ? WHERE id = ?", (reason, job["id"]))
        self.event(db, "blocked", {"job": job["id"], "chapter": job["chapter"], "stage": job["stage"],
                                   "reason": reason, "input_sha256": digest(json.loads(job["input"])),
                                   "evidence": evidence})

    def requeue(self, job):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id = ? AND state = 'blocked'", (job,)).fetchone()
            if not row:
                raise JobError("blocked_job_unavailable")
            self.check_payload(json.loads(row["input"]))
            db.execute("UPDATE jobs SET state = 'ready', reason = NULL, receipt_sha = NULL, lease = NULL, "
                       "until = NULL, worker = NULL, thread = NULL WHERE id = ?", (job,))
            self.event(db, "requeued", {"job": job, "chapter": row["chapter"], "stage": row["stage"]})
        return {"job": job, "requeued": True}

    @staticmethod
    def check_payload(payload):
        for item in payload.get("pins", []):
            pin(item)
        for key in ("packet", "candidate", "findings", "accepted"):
            if key in payload:
                pin(payload[key])
        for ref in payload.get("findings_history", []):
            pin(ref)

    def submit(self, receipt):
        receipt_sha = digest(receipt)
        with self.transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE id = ?", (receipt["job"],)).fetchone()
            if job is None or any(job[key] != receipt[key] for key in ("lease", "worker", "thread")):
                raise JobError("lease_lost")
            if job["state"] in {"complete", "blocked"} and job["receipt_sha"] == receipt_sha:
                return {"job": job["id"], "state": job["state"], "replayed": True}
            if job["state"] != "leased" or job["until"] <= self.clock():
                raise JobError("lease_lost")
            payload = json.loads(job["input"])
            root=json.loads(db.execute("select config from settings").fetchone()[0]).get("native_root")
            if root: ef.identity(root,job["thread"])
            if receipt["input_sha256"] != digest(payload):
                raise JobError("wrong_input_version")
            self.check_payload(payload)
            if root and "reuse_keys" in payload:
                # Recheck the actual source and candidate proof references before acceptance.
                if payload.get("draft_receipt"): pin(payload["draft_receipt"])
            if receipt["outcome"] == "blocked":
                reason = receipt["reason"]
                if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
                    raise ValueError("Blocked receipts need a short reason code")
                evidence = self.freeze_artifact(receipt["artifact"])[0] if receipt.get("artifact") else None
                self.block(db, job, reason, evidence)
            elif receipt["outcome"] == "complete":
                artifact, result = self.freeze_artifact(receipt["artifact"])
                self.finish(db, job, payload, receipt, artifact, result)
                db.execute("UPDATE jobs SET state = 'complete' WHERE id = ?", (job["id"],))
                self.event(db, "completed", {"job": job["id"], "chapter": job["chapter"], "stage": job["stage"]})
            else:
                raise ValueError("Outcome must be complete or blocked")
            if root:
                self.event(db,"meter",dict(job=job["id"],stage=job["stage"],actor=job["thread"],
                    event="done" if receipt["outcome"]=="complete" else "blocked",at=self.clock()))
            db.execute("UPDATE jobs SET receipt_sha = ? WHERE id = ?", (receipt_sha, job["id"]))
        return {"job": job["id"], "state": receipt["outcome"], "replayed": False}

    def finish(self, db, job, payload, receipt, artifact, result):
        stage = job["stage"]
        chapter = job["chapter"]
        if stage == "source":
            self.release_chapter(db, job, result, artifact)
            return
        if stage == "volume_review":
            passed = result["passed_ids"]
            if (result.get("accepted_sha256") != payload["accepted"]["sha256"] or result["issues"]
                    or not valid_roster(passed) or set(passed) != set(payload["unit_ids"])):
                raise JobError("invalid_volume_review")
            self.event(db, "volume_reviewed", {"job": job["id"], "units": len(passed), "artifact_sha256": artifact["sha256"]})
            return
        ids = payload["unit_ids"]
        packet = read_pin(payload["packet"])
        sources = {unit["id"]: unit for unit in packet["units"] if unit["id"] in ids}
        source_shas = {uid: digest(sources[uid]) for uid in ids}
        if receipt.get("source_sha256") != source_shas or source_shas != payload["source_sha256"]:
            raise JobError("wrong_source_version")
        if stage in {"draft", "repair", "adjudication"}:
            candidates = exact_candidates(result, sources)
            if (set(candidates) != set(sources) or any(not isinstance(zh, str) or structure_check(sources[uid], zh)
                                                     for uid, zh in candidates.items())):
                raise JobError("invalid_candidate_coverage_or_structure")
            review = {**payload, "candidate": artifact, "candidate_sha256": {
                uid: digest(candidates[uid]) for uid in ids}, "draft_thread": job["thread"], "draft_worker": job["worker"]}
            if "reuse_keys" in payload: review["draft_receipt"]=self.freeze_input(receipt)
            self.add_job(db, chapter, "review", review)
            return
        # A held or repaired work item can share the parent artifact with already accepted units.
        candidate_rows = [row for row in read_pin(payload["candidate"])["units"] if row["id"] in sources]
        candidates = exact_candidates({"units": candidate_rows}, sources)
        if set(candidates) != set(sources):
            raise JobError("invalid_candidate_coverage_or_structure")
        candidate_shas = {uid: digest(candidates[uid]) for uid in ids}
        if receipt.get("candidate_sha256") != candidate_shas or candidate_shas != payload["candidate_sha256"]:
            raise JobError("wrong_candidate_version")
        if job["thread"] == payload["draft_thread"] or job["worker"] == payload["draft_worker"]:
            raise JobError("nonindependent_review")
        for issue in result["issues"]:
            if issue["status"] not in {"source_uncertain", "inconclusive", "material_issue"}:
                raise JobError("invalid_review_status")
            if issue["status"] == "material_issue" and issue["anchor_side"] not in {"source", "candidate"}:
                raise JobError("invalid_review_anchor")
        decisions = review_decisions(result, sources, candidates)
        accepted = []
        repair = []
        holds = {}
        for uid in ids:
            status = decisions[uid]["status"]
            if status == "pass":
                accepted.append(uid)
                proof = {"id": uid, "chapter": chapter, "source_sha256": source_shas[uid],
                         "candidate_sha256": candidate_shas[uid], "candidate": payload["candidate"],
                         "review": artifact, "review_job": job["id"], "review_thread": job["thread"],
                         "draft_thread": payload["draft_thread"]}
                if "reuse_keys" in payload:
                    proof.update(reuse_key=payload["reuse_keys"][uid],native_root=payload["native_root"],
                                 draft_receipt=payload["draft_receipt"],review_receipt=self.freeze_input(receipt))
                db.execute("INSERT INTO acceptances (id, proof) VALUES (?, ?)", (uid, encode(proof)))
            elif status == "material_issue" and payload["round"] < REPAIR_LIMIT:
                repair.append(uid)
            else:
                holds.setdefault(status, []).append(uid)
        if accepted:
            self.event(db, "accepted", {"job": job["id"], "chapter": chapter, "unit_ids": accepted,
                                        "review_sha256": artifact["sha256"]})
        subsets = [(repair, None)] if repair else []
        subsets.extend((units, status) for status, units in holds.items())
        for units, reason in subsets:
            round_number = payload["round"] + (reason is None)
            pending = {**payload, "unit_ids": units, "source_sha256": {uid: source_shas[uid] for uid in units},
                       "candidate_sha256": {uid: candidate_shas[uid] for uid in units}, "findings": artifact,
                       "findings_history": [*payload.get("findings_history", []), artifact],
                       "review_actors": [*payload.get("review_actors", []), {"worker": job["worker"],
                                          "thread": job["thread"]}], "round": round_number}
            next_stage = "review" if reason else "adjudication" if round_number == REPAIR_LIMIT else "repair"
            self.add_job(db, chapter, next_stage, pending, reason)
        self.maybe_volume(db)

    @staticmethod
    def ordered_proofs(db):
        proofs = {row["id"]: json.loads(row["proof"]) for row in db.execute("SELECT id, proof FROM acceptances")}
        ordered = []
        roster = []
        for chapter in db.execute("SELECT roster FROM chapters ORDER BY rowid"):
            roster.extend(json.loads(chapter["roster"]))
        for uid in roster:
            if uid in proofs:
                ordered.append(proofs[uid])
        return roster, ordered

    def maybe_volume(self, db):
        config = json.loads(db.execute("SELECT config FROM settings").fetchone()["config"])
        if db.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0] != config["total_units"]:
            return
        roster, proofs = self.ordered_proofs(db)
        accepted = self.freeze_input({"accepted": proofs})
        pins = {item["path"]: item for item in config["pins"]}
        for job in db.execute("SELECT input FROM jobs WHERE stage IN ('draft', 'repair', 'adjudication', 'review')"):
            payload = json.loads(job["input"])
            pins.update({item["path"]: item for item in payload["pins"]})
            pins[payload["packet"]["path"]] = payload["packet"]
        for job in db.execute("select input from jobs where stage='source'"):
            pins.update({r["path"]: r for r in json.loads(job[0])["pins"]})
        for proof in proofs:
            for key in ("candidate","review","draft_receipt","review_receipt"):
                if key not in proof: continue
                pins[proof[key]["path"]] = proof[key]
        self.add_job(db, None, "volume_review", {"unit_ids": roster, "accepted": accepted, "pins": list(pins.values())})

    def accepted(self):
        with self.transaction(readonly=True) as db:
            roster, proofs = self.ordered_proofs(db)
            cache = {}
            translated = []
            for proof in proofs:
                for key in ("candidate", "review"):
                    ref = proof[key]
                    if ref["sha256"] not in cache:
                        cache[ref["sha256"]] = read_pin(ref)
                uid = proof["id"]
                candidate = next(row["zh"] for row in cache[proof["candidate"]["sha256"]]["units"] if row["id"] == uid)
                if (digest(candidate) != proof["candidate_sha256"] or
                        uid not in cache[proof["review"]["sha256"]]["passed_ids"]):
                    raise JobError("accepted_proof_changed")
                translated.append({**proof, "zh": candidate})
            return {"total": len(roster), "accepted": translated}

    def compact(self, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("Use a nonnegative cursor and an event limit between 1 and 1000")
        with self.transaction(readonly=True) as db:
            rows = db.execute("SELECT * FROM events WHERE cursor > ? ORDER BY cursor LIMIT ?",
                              (after, limit + 1)).fetchall()
            events = [{"cursor": row["cursor"], "kind": row["kind"], **json.loads(row["detail"])} for row in rows[:limit]]
            counts = {row["state"]: row["count"] for row in db.execute(
                "SELECT state, COUNT(*) AS count FROM jobs GROUP BY state")}
            ready = {row["role"]: row["count"] for row in db.execute(
                "SELECT role, COUNT(*) AS count FROM jobs WHERE state = 'ready' GROUP BY role")}
            config = json.loads(db.execute("SELECT config FROM settings").fetchone()["config"])
            volume = db.execute("SELECT state FROM jobs WHERE stage = 'volume_review'").fetchone()
            return {"cursor": events[-1]["cursor"] if events else after, "events": events, "more": len(rows) > limit,
                    "jobs": counts, "ready_by_role": ready, "total_units": config["total_units"],
                    "accepted_units": db.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0],
                    "volume_review": volume["state"] if volume else "awaiting_chapters",
                    "paused": (self.state / "PAUSED").exists()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    options = {name: commands.add_parser(name) for name in
               ("init", "approve", "claim", "renew", "submit", "recover", "requeue", "compact", "accepted")}
    for command in options.values():
        command.add_argument("state", type=Path)
    options["init"].add_argument("manifest", type=Path)
    options["init"].add_argument("--native-root")
    options["init"].add_argument("--policy")
    options["init"].add_argument("--legacy-offline",action="store_true")
    options["init"].add_argument("--budget", type=int, default=7200)
    options["approve"].add_argument("chapter")
    options["approve"].add_argument("approval", type=Path)
    options["claim"].add_argument("role", choices=sorted(set(ROLES.values())))
    options["claim"].add_argument("worker")
    options["claim"].add_argument("--thread", required=True)
    options["claim"].add_argument("--seconds", type=int, default=1800)
    options["renew"].add_argument("job")
    options["renew"].add_argument("lease")
    options["renew"].add_argument("--seconds", type=int, default=1800)
    options["submit"].add_argument("receipt", type=Path)
    options["requeue"].add_argument("job")
    options["compact"].add_argument("--after", type=int, default=0)
    options["compact"].add_argument("--limit", type=int, default=100)
    resolve = commands.add_parser("native-thread", help="Resolve a canonical agent path from local session headers")
    resolve.add_argument("root_session_id")
    resolve.add_argument("agent_path")
    resolve.add_argument("--sessions-directory", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "native-thread":
            thread = find_native_thread(args.root_session_id, args.agent_path, args.sessions_directory)
            print(encode({"thread": thread}))
            return
        queue = DesktopQueue(args.state)
        if args.command == "init":
            manifest=read(args.manifest)
            if args.native_root: manifest["native_root"]=args.native_root
            if args.policy: manifest["policy"]=args.policy
            if not queue.database.exists() and not args.legacy_offline and not manifest.get("native_root"):
                raise JobError("native_root_required_for_new_queue")
            queue.initialize(manifest, args.budget)
            result = queue.compact()
        elif args.command == "approve":
            result = queue.approve(args.chapter, args.approval)
        elif args.command == "claim":
            result = queue.claim(args.role, args.worker, args.thread, args.seconds)
        elif args.command == "renew":
            result = queue.renew(args.job, args.lease, args.seconds)
        elif args.command == "submit":
            result = queue.submit(read(args.receipt))
        elif args.command == "requeue":
            result = queue.requeue(args.job)
        elif args.command == "compact":
            result = queue.compact(args.after, args.limit)
        else:
            result = getattr(queue, args.command)()
    except JobError as error:
        parser.exit(1, encode({"error": error.outcome}) + "\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Raw book data may occur in a failed schema or JSON object.
        parser.exit(1, encode({"error": "invalid_desktop_data", "type": type(error).__name__}) + "\n")
    if args.command in ("compact","init") and len(encode(result).encode())>980:
        path=queue.state/"deltas"/(digest(result)+".json")
        ef.write(path,result,True)
        result={**{k:v for k,v in result.items() if k!="events"},"detail":str(path)}
    print(encode(result))


if __name__ == "__main__":
    main()
