"""Offline regression fixtures for native dispatch and exact usage accounting."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       "codex-ebook-translation-skill" / "scripts"))

from desktop import DesktopQueue
from runtime import (JobError, NATIVE, append, collect_native, credits, file_digest, find_native_thread,
                     import_receipts, report, write)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = 100
        self.queue = DesktopQueue(self.root / "state", clock=lambda: self.now)
        self.edition = self.root / "edition.txt"
        self.edition.write_text("Synthetic edition", encoding="utf-8")

    @staticmethod
    def ref(path):
        return {"path": str(path), "sha256": file_digest(path)}

    def artifact(self, content):
        path = self.root / f"{uuid4().hex}.json"
        write(path, content)
        return self.ref(path)

    def chapter(self, label="ch", pairs=("a", "b")):
        units = [{"id": uid, "text": "Synthetic source", "section": label} for uid in pairs]
        return {"id": label, "unit_ids": list(pairs), "units": units,
                "approval": {"source": True, "notes": True, "terminology": True}}

    def initialize(self, chapters):
        self.queue.initialize({"edition": self.ref(self.edition), "chapters": chapters})

    def receipt(self, claim, content, **overrides):
        hashes = {key: claim["input"][key] for key in ("source_sha256", "candidate_sha256") if key in claim["input"]}
        fields = {key: claim[key] for key in ("job", "lease", "thread", "worker", "input_sha256")}
        return {**hashes, **fields, "outcome": "complete", "artifact": self.artifact(content), **overrides}

    def test_review_partial_acceptance_independent_targeted_repair_and_volume(self):
        self.initialize([self.chapter()])
        draft = self.queue.claim("translator", "A", "thread-a")
        candidate = {"units": [{"id": "a", "zh": "甲"}, {"id": "b", "zh": "工作稿"}]}
        draft_receipt = self.receipt(draft, candidate)
        self.queue.submit(draft_receipt)
        self.assertTrue(self.queue.submit(draft_receipt)["replayed"])
        # Worker paths can be reused after submission because the exact bytes are frozen.
        Path(draft_receipt["artifact"]["path"]).write_text("changed file", encoding="utf-8")
        self.assertIsNone(self.queue.claim("reviewer", "A", "new-thread")["job"])
        self.assertIsNone(self.queue.claim("reviewer", "B", "thread-a")["job"])
        review = self.queue.claim("reviewer", "B", "thread-b")
        data = {"passed_ids": ["a"], "issues": [{"id": "b", "status": "material_issue",
                                               "anchor_side": "candidate", "anchor": "工作稿", "finding": "替换"}]}
        with self.assertRaisesRegex(JobError, "wrong_candidate_version"):
            self.queue.submit(self.receipt(review, data, candidate_sha256={"a": "bad", "b": "bad"}))
        with self.assertRaisesRegex(JobError, "invalid_review_coverage"):
            self.queue.submit(self.receipt(review, {"passed_ids": ["a"], "issues": []}))
        cursor = self.queue.compact()["cursor"]
        self.queue.submit(self.receipt(review, data))
        self.assertEqual([row["id"] for row in self.queue.accepted()["accepted"]], ["a"])
        delta = self.queue.compact(cursor)
        self.assertEqual(delta["accepted_units"], 1)
        self.assertTrue(any(row["kind"] == "accepted" and row["unit_ids"] == ["a"] for row in delta["events"]))
        self.assertEqual(self.queue.compact(delta["cursor"])["events"], [])
        self.assertIsNone(self.queue.claim("translator", "B", "new-thread")["job"])
        repair = self.queue.claim("translator", "A", "thread-a")
        self.assertEqual(repair["stage"], "repair")
        self.assertEqual(repair["input"]["unit_ids"], ["b"])
        self.queue.submit(self.receipt(repair, {"units": [{"id": "b", "zh": "乙"}]}))
        review = self.queue.claim("reviewer", "B", "thread-b")
        self.queue.submit(self.receipt(review, {"passed_ids": ["b"], "issues": []}))
        self.assertEqual([row["zh"] for row in self.queue.accepted()["accepted"]], ["甲", "乙"])
        self.assertEqual(self.queue.compact()["volume_review"], "ready")
        self.assertIsNone(self.queue.claim("volume_reviewer", "B", "new-thread")["job"])
        volume = self.queue.claim("volume_reviewer", "C", "thread-c")
        evidence_sha = volume["input"]["accepted"]["sha256"]
        with self.assertRaisesRegex(JobError, "invalid_volume_review"):
            self.queue.submit(self.receipt(volume, {"accepted_sha256": evidence_sha, "passed_ids": ["a"], "issues": []}))
        self.queue.submit(self.receipt(volume, {"accepted_sha256": evidence_sha, "passed_ids": ["a", "b"], "issues": []}))
        self.assertEqual(self.queue.compact()["volume_review"], "complete")

    def test_capacity_atomic_concurrent_claims_recovery_and_pause(self):
        self.initialize([self.chapter(f"chapter-{i}", (f"unit-{i}",)) for i in range(5)])
        with ThreadPoolExecutor(max_workers=5) as workers:
            claims = list(workers.map(lambda n: self.queue.claim("translator", f"w{n}", f"t{n}", 2), range(5)))
        leased = [item for item in claims if item["job"]]
        self.assertEqual(len({item["job"] for item in leased}), 3)
        extended = leased[0]
        self.queue.renew(extended["job"], extended["lease"], 10)
        self.now += 3
        self.assertEqual(self.queue.recover()["recovered"], 2)
        self.assertEqual(self.queue.recover()["recovered"], 0)
        stale = leased[1]
        with self.assertRaisesRegex(JobError, "lease_lost"):
            self.queue.submit(self.receipt(stale, {"units": []}))
        (self.queue.state / "PAUSED").touch()
        self.assertEqual(self.queue.claim("translator", "new", "thread")["reason"], "paused")
        cursor = 0
        events = []
        while True:
            page = self.queue.compact(cursor, limit=2)
            events.extend(page["events"])
            cursor = page["cursor"]
            if not page["more"]:
                break
        self.assertEqual(sum(evt["kind"] == "recovered" for evt in events), 2)
        self.assertEqual(len({evt["cursor"] for evt in events}), len(events))

    def test_source_approval_wrong_version_and_independent_chapter_release(self):
        held = self.chapter("held", ("h",))
        approval_path = self.root / "approval.json"
        pending = {"id": "held", "unit_ids": ["h"], "approval_file": str(approval_path)}
        self.initialize([pending, self.chapter("ready", ("r",))])
        draft = self.queue.claim("translator", "A", "thread-a")
        self.assertEqual(draft["chapter"], "ready")
        source = self.queue.claim("source", "S", "thread-s")
        self.assertEqual(source["chapter"], "held")
        with self.assertRaisesRegex(JobError, "approval_changed_source_roster"):
            self.queue.submit(self.receipt(source, {**held, "units": self.chapter()["units"]}))
        self.queue.submit(self.receipt(source, held))
        new = self.queue.claim("translator", "B", "thread-b")
        self.assertEqual(new["chapter"], "held")
        receipt = self.receipt(new, {"units": [{"id": "h", "zh": "可用"}]})
        with self.assertRaisesRegex(JobError, "wrong_input_version"):
            self.queue.submit({**receipt, "input_sha256": "bad"})
        self.edition.write_text("Mismatched source", encoding="utf-8")
        with self.assertRaisesRegex(JobError, "pinned_file_changed"):
            self.queue.submit(receipt)

    def test_initial_invalid_chapter_approval_does_not_delay_other_chapters(self):
        invalid = self.chapter("held", ("h",))
        original = invalid["units"]
        invalid["units"] = [{**original[0], "text": ""}]
        self.initialize([invalid, self.chapter("ready", ("r",))])
        ready = self.queue.claim("translator", "A", "thread-a")
        self.assertEqual(ready["chapter"], "ready")
        [block] = [event for event in self.queue.compact()["events"] if event["kind"] == "blocked"]
        self.assertEqual(block["chapter"], "held")
        corrected = self.artifact({**invalid, "units": original})
        self.queue.approve("held", corrected["path"])
        ready = self.queue.claim("translator", "B", "thread-b")
        self.assertEqual(ready["chapter"], "held")

    def test_inconclusive_block_and_requeue_keeps_already_accepted_units(self):
        self.initialize([self.chapter()])
        draft = self.queue.claim("translator", "A", "thread-a")
        self.queue.submit(self.receipt(draft, {"units": [{"id": "a", "zh": "甲"}, {"id": "b", "zh": "乙"}]}))
        review = self.queue.claim("reviewer", "B", "thread-b")
        cursor = self.queue.compact()["cursor"]
        self.queue.submit(self.receipt(review, {"passed_ids": ["a"], "issues": [{"id": "b", "status": "inconclusive"}]}))
        [blocked] = [row for row in self.queue.compact(cursor)["events"] if row["kind"] == "blocked"]
        self.assertEqual(blocked["reason"], "inconclusive")
        self.queue.requeue(blocked["job"])
        resumed = self.queue.claim("reviewer", "B", "thread-b")
        self.assertEqual(resumed["input"]["unit_ids"], ["b"])
        self.queue.submit(self.receipt(resumed, {"passed_ids": ["b"], "issues": []}))
        self.assertEqual(self.queue.compact()["accepted_units"], 2)

    def test_repeated_material_findings_go_to_independent_adjudicator_then_fresh_reviewer(self):
        self.initialize([self.chapter(pairs=("a",))])
        first_note = {"passed_ids": [], "issues": [{"id": "a", "status": "material_issue",
                      "anchor_side": "candidate", "anchor": "待修", "finding": "查原文"}]}
        current = {"units": [{"id": "a", "zh": "待修"}]}
        for stage, reviewer in (("draft", "B"), ("repair", "C")):
            draft = self.queue.claim("translator", "A", "translation")
            self.assertEqual(draft["stage"], stage)
            self.queue.submit(self.receipt(draft, current))
            review = self.queue.claim("reviewer", reviewer, "review-" + reviewer)
            self.queue.submit(self.receipt(review, first_note))
        self.assertIsNone(self.queue.claim("translator", "A", "translation")["job"])
        for actor in ("A", "B", "C"):
            self.assertIsNone(self.queue.claim("adjudicator", actor, "different")["job"])
        adjudication = self.queue.claim("adjudicator", "D", "adjudication")
        self.assertEqual(adjudication["stage"], "adjudication")
        self.assertEqual(len(adjudication["input"]["findings_history"]), 2)
        self.queue.submit(self.receipt(adjudication, {"units": [{"id": "a", "zh": "已修"}]}))
        for actor in ("A", "B", "C", "D"):
            self.assertIsNone(self.queue.claim("reviewer", actor, "different")["job"])
        review = self.queue.claim("reviewer", "E", "fresh-review")
        self.queue.submit(self.receipt(review, {"passed_ids": ["a"], "issues": []}))
        self.assertEqual(self.queue.compact()["accepted_units"], 1)


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "usage.jsonl"

    def test_resolve_native_thread_from_unique_root_scoped_header(self):
        root, other, first, second, unrelated, fake = (str(uuid4()) for _ in range(6))
        agent = "/root/reviewer"

        def header(session, thread):
            return {"type": "session_meta", "payload": {"id": thread, "session_id": session,
                    "agent_path": agent, "parent_thread_id": session, "source": {"subagent": {"thread_spawn": {
                        "parent_thread_id": session, "depth": 1, "agent_path": agent}}}}}

        append(self.root / f"rollout-fixture-{first}.jsonl", header(root, first))
        append(self.root / f"rollout-fixture-{unrelated}.jsonl", header(other, unrelated))
        append(self.root / f"rollout-fixture-{fake}.jsonl", {"type": "message"})
        append(self.root / f"rollout-fixture-{fake}.jsonl", header(root, fake))
        self.assertEqual(find_native_thread(root, agent, self.root), first)
        with self.assertRaisesRegex(JobError, "native_thread_not_found"):
            find_native_thread(root, "/root/unknown", self.root)
        append(self.root / f"rollout-fixture-{second}.jsonl", header(root, second))
        with self.assertRaisesRegex(JobError, "native_thread_ambiguous"):
            find_native_thread(root, agent, self.root)

    def test_same_thread_different_cli_attempts(self):
        common = {"phase": "draft", "transport": "codex-cli", "thread": "t", "model": "gpt-6.2-sol"}
        append(self.ledger, {**common, "event": "started", "attempt_id": "a"})
        finished = {**common, "event": "finished", "usage": {"input_tokens": 10, "output_tokens": 2,
                                                             "cached_input_tokens": 2, "reasoning_output_tokens": 1}}
        for attempt in ("a", "a", "b"):
            append(self.ledger, {**finished, "attempt_id": attempt})
        legacy = self.root / "legacy.json"
        write(legacy, {"actor": {"thread": "t", "usage": finished["usage"]}})
        import_receipts(self.ledger, [{"path": str(legacy), "transport": "codex-cli", "phase": "draft",
                                      "scope": "packet", "model": "gpt-6.2-sol"}])
        [row] = report(self.ledger).values()
        self.assertEqual(row["calls"], 2)
        self.assertEqual(row["legacy_unattributed"], 1)
        self.assertEqual(row["input_tokens"], 20)
        self.assertAlmostEqual(row["credits_known_only"], 2 * (8 * 50 + 2 * 2.5 + 2 * 250) / 1_000_000)

    def test_exact_desktop_model_usage_and_explicit_filters(self):
        session, thread, outsider = (str(uuid4()) for _ in range(3))
        sessions = self.root / "sessions"
        sessions.mkdir()
        log = sessions / f"rollout-fixture-{thread}.jsonl"
        baseline = {"type": "token_usage_record", "timestamp": "2026-12-06T01:00:00Z"}
        common = {"thread_id": thread, "session_id": session, "model": "gpt-6-luna", "root_turn_id": "root",
                  "usage": {"input_tokens": 10, "output_tokens": 3}, "turn_token_usage": {"input_tokens": 999},
                  "message": "PRIVATE_BOOK_TEXT"}
        for suffix in ("one", "two", "one"):
            append(log, {**baseline, "payload": {**common, "response_id": "resp_" + suffix, "turn_id": suffix}})
        append(log, {**baseline, "payload": {**common, "response_id": "resp_other", "session_id": outsider}})
        append(log, {**baseline, "payload": {**common, "response_id": "resp_other", "root_turn_id": "wrong"}})
        append(log, {**baseline, "timestamp": "2026-12-06T00:00:00Z",
                     "payload": {**common, "response_id": "resp_before"}})
        append(log, {"type": "user_message", "payload": {"message": "PRIVATE_BOOK_TEXT"}})
        legacy = self.root / "legacy.json"
        write(legacy, {"actor": {"thread": thread, "requested_model": "gpt-6-luna", "usage": common["usage"]}})
        selected = [{"path": str(legacy), "transport": "desktop-native", "phase": "draft", "scope": "micro"}]
        self.assertEqual(import_receipts(self.ledger, selected), 1)
        self.assertEqual(import_receipts(self.ledger, selected), 0)
        [row] = report(self.ledger).values()
        self.assertEqual(row["calls"], 1)
        config = {"root_session_id": session, "root_turn_id": "root", "sessions_directory": str(sessions),
                  "from": "2026-12-06T01:00:00Z", "until": "2026-12-06T02:00:00Z",
                  "threads": {thread: {"phase": "draft", "scope": "micro", "turns": {
                      "two": {"phase": "review", "scope": "micro"}}}}}
        self.assertEqual(collect_native(self.ledger, config)["responses"], 2)
        self.assertEqual(collect_native(self.ledger, config)["new_ledger_events"], 0)
        totals = report(self.ledger)
        draft, review = (totals[f"{phase} / {NATIVE} / gpt-6-luna"] for phase in ("draft", "review"))
        self.assertEqual((draft["calls"], review["calls"]), (1, 1))
        self.assertEqual((draft["input_tokens"], review["input_tokens"]), (10, 10))
        self.assertEqual(draft["legacy_unattributed"], 1)
        self.assertEqual(review["known_tokens"]["cached_input_tokens"], 0)
        self.assertNotIn("PRIVATE_BOOK_TEXT", self.ledger.read_text(encoding="utf-8"))

    def test_external_and_account_snapshot_do_not_share_totals(self):
        source = self.root / "source.json"
        write(source, {"snapshot": {"primary": {"used_percent": 20, "credential": "secret"}}})
        manifest = [
            {"path": str(source), "phase": "source", "scope": "s", "transport": "paddleocr",
             "provider_job_id": "external-one", "billed_pages": 7},
            {"path": str(source), "phase": "cover", "scope": "s", "transport": "imagegen",
             "provider_job_id": "external-one"},
            {"path": str(source), "phase": "account", "scope": "s", "transport": "codex-desktop",
             "provider_job_id": "external-one", "record_type": "account_snapshot"},
        ]
        self.assertEqual(import_receipts(self.ledger, manifest), 3)
        self.assertEqual(import_receipts(self.ledger, manifest), 0)
        out = report(self.ledger)
        self.assertEqual(out["source / paddleocr / unknown"]["billed_pages"], 7)
        self.assertEqual(out["cover / imagegen / unknown"]["unknown_usage"], 1)
        self.assertEqual(out[f"account / {NATIVE} / unknown"]["calls"], 0)
        self.assertEqual(out[f"account / {NATIVE} / unknown"]["account_snapshots"], [{"primary": {"used_percent": 20}}])
        self.assertNotIn("secret", self.ledger.read_text(encoding="utf-8"))
        self.assertIsNone(credits("gpt-6.2-sol", {"input_tokens": 10, "output_tokens": 1}))


if __name__ == "__main__":
    unittest.main()
