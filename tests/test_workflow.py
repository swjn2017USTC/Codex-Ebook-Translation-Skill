"""Offline regression tests using invented chapters and raster pages."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       "codex-ebook-translation-skill" / "scripts"))

from build_editions import ensure_epub_returns
from pipeline import pin_neighborhood, plan_chapter, run_pipeline
from runtime import AccountQueue, JobError, Runtime, file_digest, object_schema, read, write
from translate import DRAFT_SCHEMA, RepairJoin, translate_packet
from tune_account import permitted
from visual import visual_groups


def done(model_rows, job, target, env, stop):
    payload = json.loads(job["prompt"].splitlines()[-1])
    ids = [row["id"] for row in payload["units"]]
    result = ({"units": [{"id": uid, "zh": model_rows[uid]} for uid in ids]}
              if job["schema"] == DRAFT_SCHEMA else {"passed_ids": ids, "issues":[]})
    actor = {"thread": uuid4().hex, "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}}
    return result, actor, "ok"


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_account_shared_cooldown_and_throughput_gate(self):
        lock = threading.Lock()
        count = maximum = 0
        def fake(job, *_):
            nonlocal count, maximum
            with lock:
                count += 1
                maximum = max(maximum, count)
            time.sleep(.035)
            with lock:
                count -= 1
            return {"ok":True}, {"thread":uuid4().hex,"usage":{}}, "ok"
        gate = self.root / "gate"
        a, b = Runtime(self.root/"one", fake, AccountQueue(gate)), Runtime(self.root/"two", fake, AccountQueue(gate))
        schema = object_schema({"ok":{"type":"boolean"}})
        jobs = [{"scope":n,"phase":"review","prompt":"x","schema":schema} for n in range(10)]
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda item:(a if item["scope"] % 2 else b).run(item), jobs))
        self.assertEqual(maximum, 3)
        ta = AccountQueue(gate, clock=lambda: 10000)
        ta.observe_failure("rate_limited", 30)
        ta.observe_failure("rate_limited", 15)
        with ta.state() as data:
            self.assertEqual(data["capacity"], 2)
            self.assertEqual(data["cooldown_until"], 10030)
            self.assertFalse(data["active"])
        with self.assertRaises(JobError):
            ta.configure(3)
        ta.observe_failure("rate_limited", 365 * 86400)
        with self.assertRaisesRegex(JobError, "account_cooling_down"):
            with ta.slot({"phase":"draft"},lambda:False):
                raise AssertionError("an early retry would violate the provider deadline")
        baseline = {"full_refills": 2, "limited":0,"credits_per_completed":2,"jobs_per_minute":10}
        trial = {**baseline,"completed":12,"scheduled":12,"fresh":True,"jobs_per_minute":12}
        self.assertTrue(permitted(baseline,trial))
        self.assertFalse(permitted(baseline,{**trial,"credits_per_completed":2.1}))

    def test_chapter_hold_does_not_block_and_pause_reuses_old_receipts(self):
        edition = self.root/"original.txt"; edition.write_text("texte")
        good = {"id":"u1","text":"Un problème","section":"I","kind":"body"}
        bad = {**good,"id":"u2","section":"II"}
        later = {**good,"id":"u3","section":"III"}
        book = {"edition":{"path":str(edition),"sha256":file_digest(edition)}, "chapters":[
            {"id":"unresolved","units":[bad],"source_holds":["reading"],"approval":{"source":False}},
            {"id":"ready","units":[good],"approval":{"source":True,"notes":True,"terminology":True}},
            {"id":"later","units":[later],"approval":{"source":True,"notes":True,"terminology":True}}]}
        started = threading.Event()
        end = threading.Event()
        calls = []
        def prep(chapter,*args):
            if chapter["id"] == "later":
                started.set()
                if not end.wait(3):
                    raise AssertionError("ready chapters did not run during preparation")
            return plan_chapter(chapter,*args)
        def model(job,*args):
            calls.append(job["phase"])
            self.assertTrue(started.is_set())
            end.set()
            return done({"u1":"一个问题","u3":"另一个问题"},job,*args)
        p = self.root/"state"
        result = run_pipeline(book,Runtime(p,model),prepare=prep)
        self.assertEqual(result["accepted"],2)
        self.assertEqual(result["chapters"]["unresolved"],"held")
        self.assertFalse(result["ready_for_volume_review"])
        attempts = len(calls)
        (p/"PAUSED").touch()
        paused = run_pipeline(book,Runtime(p,model))
        self.assertFalse(paused["ready_for_volume_review"])
        self.assertEqual(paused["accepted"],2)
        self.assertEqual([x["id"] for x in read(p/"accepted-units.json")],["u1","u3"])
        self.assertEqual(len(calls),attempts)
        (p/"PAUSED").unlink()
        reopened = run_pipeline(book,Runtime(p,model))
        self.assertEqual(reopened["accepted"],2)
        self.assertEqual(len(calls),attempts)
        self.assertEqual([x["id"] for x in read(p/"accepted-units.json")],["u1","u3"])

    def test_approval_arriving_in_flight_is_dispatched(self):
        source = self.root/"original.txt"; source.write_text("texte")
        approvals = {"source":True,"notes":True,"terminology":True}
        unit = {"id":"u1","text":"Un problème","section":"I","kind":"body"}
        later = {**unit,"id":"u2","section":"II"}
        marker = self.root/"later-approved.json"
        book = {"edition":{"path":str(source),"sha256":file_digest(source)},"chapters":[
            {"id":"first","units":[unit],"approval":approvals},
            {"id":"later","unit_ids":["u2"],"approval_file":str(marker)}]}
        def publisher(job,*args):
            if job["phase"]=="draft" and '"u1"' in job["prompt"]:
                time.sleep(.08)
                write(marker,{"id":"later","units":[later],"approval":approvals})
            return done({"u1":"一个问题","u2":"另一个问题"},job,*args)
        report = run_pipeline(book,Runtime(self.root/"state",publisher))
        self.assertTrue(report["ready_for_volume_review"])
        self.assertEqual(report["accepted"],2)

    def test_exact_unit_proof_reuse_and_invalidation(self):
        calls = []
        def model(job,*args):
            calls.append(job["phase"])
            return done({"a":"甲","b":"乙"},job,*args)
        r = Runtime(self.root/"state", model)
        a = {"id":"a","text":"a","section":"I","kind":"body","context":"x"}
        b = {**a,"id":"b","text":"b"}
        glossary = [{"term":"a","chinese":"甲","scope":"scope"}]
        accepted = translate_packet(r, "edition", [a,b],glossary,stable=True)
        self.assertEqual(len(accepted["accepted"]),2)
        self.assertEqual(len(calls),2)
        repack = translate_packet(r,"edition",[a],glossary,stable=True)
        self.assertEqual(repack["reused"],1)
        self.assertEqual(len(calls),2)
        changed = translate_packet(r,"edition",[{**a,"context":"new neighboring text"}],glossary,stable=True)
        self.assertEqual(changed["reused"],0)
        self.assertEqual(len(calls),4)
        self.assertNotEqual(pin_neighborhood([a,b])[0]["neighbor_evidence_sha256"],
                            pin_neighborhood([a,{**b,"text":"changed"}])[0]["neighbor_evidence_sha256"])

    def test_targeted_repair_coalescing_preserves_ids(self):
        calls = []
        def model(job,*args):
            calls.append(job["phase"])
            return done({"a":"甲","b":"乙"}, job, *args)
        join = RepairJoin(Runtime(self.root/"state",model), window=.15)
        def submit(uid):
            return join.submit(uid,{"units":[{"id":uid,"text":uid}],"terminology":[],
                                    "candidate":{uid:"错误"},"findings":{uid:["准确修订"]}},{"version":uid})
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(submit,["a","b"]))
        self.assertEqual(calls,["targeted_repair"])
        self.assertEqual([a["result"]["units"][0]["id"] for a in rows],["a","b"])
        self.assertEqual(rows[0]["meter"]["thread"],rows[1]["meter"]["thread"])

    def test_whole_page_grouping_preserves_both_ends_of_a_join(self):
        images = {}
        for page in (1, 2, 3):
            image = self.root / f"page-{page}.png"
            Image.new("L", (20, 20), page).save(image)
            images[page] = str(image)

        def case(uid, *pages):
            return {"id": uid, "regions": [
                {"page": n, "image": images[n], "bbox": [0, 0, 20, 20]} for n in pages
            ]}

        cases = [case("a", 1), case("b", 1), case("c", 1, 2), case("d", 2), case("e", 3), case("f", 3)]
        old = visual_groups(cases, 2)
        new = visual_groups(cases, 2, True)
        self.assertCountEqual([row for group in new for row in group], cases)
        self.assertTrue(all(len(group) <= 2 for group in new))

        def attachments(groups):
            return sum(len({r["image"] for row in group for r in row["regions"]})
                       for group in groups)

        self.assertLessEqual(attachments(new), attachments(old))

    def test_epub_note_returns_to_each_explicit_callout(self):
        path = self.root / "reader.epub"
        with ZipFile(path, "w") as book:
            book.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
            book.writestr("META-INF/container.xml",
                          '<container><rootfiles><rootfile full-path="package.opf"/></rootfiles></container>')
            book.writestr("package.opf", '<package><manifest><item id="body" href="text.xhtml" '
                          'media-type="application/xhtml+xml"/></manifest></package>')
            book.writestr("text.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml" '
                          'xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                          '<p><a id="call" epub:type="noteref" href="#note">1</a></p>'
                          '<aside id="note" epub:type="footnote"><p>Example</p></aside></body></html>')
        ensure_epub_returns(path)
        ensure_epub_returns(path)
        with ZipFile(path) as book:
            self.assertEqual(book.namelist()[0], "mimetype")
            self.assertIsNone(book.testzip())
            note = book.read("text.xhtml")
        self.assertEqual(note.count(b'href="#call"'), 1)
        self.assertIn(b'role="doc-backlink"', note)


if __name__ == "__main__":
    unittest.main()
