"""Resumable Codex jobs and a book-local usage ledger."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from uuid import uuid4


MODEL = "gpt-6-luna"
EFFORT = "high"
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens")
RATES = {"gpt-6-luna": (2.5, 0.25, 12.5), "gpt-5.6-luna": (5, 0.5, 30)}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def file_digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        temporary.write_text(encode(value) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lock(path, nonblocking=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield


def records(path):
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            for line in handle:
                if line.strip():
                    if not line.endswith("\n"):
                        raise ValueError(f"Incomplete ledger event at the end of {path}")
                    yield json.loads(line)


def append(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(encode(row) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def usage_row(raw):
    raw = raw if isinstance(raw, dict) else {}
    return {key: raw.get(key) if type(raw.get(key)) is int and raw[key] >= 0 else None for key in TOKEN_KEYS}


def credits(model, usage):
    rates = RATES.get(model)
    inbound, cached, outbound = (usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if not rates or None in (inbound, cached, outbound) or inbound < cached:
        return None
    return ((inbound - cached) * rates[0] + cached * rates[1] + outbound * rates[2]) / 1_000_000


def event_outcome(errors, code):
    if re.search(r"usage limit|usage_limit|quota|out of credits|upgrade your plan", errors, re.I):
        return "quota"
    if re.search(r"\b429\b|\brate.limit", errors, re.I):
        return "rate_limited"
    if re.search(r"\b50[0234]\b|timed? out|connection (reset|closed)|stream disconnected|overloaded", errors, re.I):
        return "transient"
    return "failed" if code else "invalid_response"


class JobError(RuntimeError):
    def __init__(self, outcome):
        self.outcome = outcome
        super().__init__(outcome)


def chatgpt_environment():
    prefixes = ("PADDLEOCR_", "OPENAI_", "AZURE_OPENAI_", "ANTHROPIC_", "CODEX_API_KEY")
    env = {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}
    result = subprocess.run(["codex", "login", "status"], env=env, capture_output=True, text=True, timeout=30)
    if result.returncode or "Logged in using ChatGPT" not in result.stdout + result.stderr:
        raise JobError("chatgpt_login_required")
    return env


class AccountQueue:
    """Share in-flight calls and provider cooldown across local book processes."""
    def __init__(self, directory, maximum=6, clock=time.time):
        if not 1 <= maximum <= 6:
            raise ValueError("the account limit must be between 1 and 6")
        self.directory = directory
        self.maximum = maximum
        self.clock = clock

    @contextmanager
    def state(self):
        with lock(self.directory / "account.lock"):
            path = self.directory / "account.json"
            data = read(path) if path.is_file() else {
                "capacity": min(3, self.maximum), "cooldown_until": 0, "quota": False, "active": {}, "waiting": {}}
            before = encode(data)
            now = self.clock()
            for pool in (data["active"], data["waiting"]):
                for key in [key for key, entry in pool.items() if entry["expires"] <= now]:
                    del pool[key]
            yield data
            if not path.exists() or before != encode(data):
                write(path, data)

    @contextmanager
    def slot(self, job, stop):
        ticket = uuid4().hex
        started = self.clock()
        phase = job["phase"]
        priority = 0 if ("review" in phase or "adjudication" in phase) else 1
        try:
            while not stop():
                with self.state() as data:
                    now = self.clock()
                    if data["quota"]:
                        raise JobError("quota")
                    if data["cooldown_until"] - now > 120:
                        # Preserve the provider deadline while returning a
                        # resumable hold instead of pinning every waiter.
                        raise JobError("account_cooling_down")
                    data["waiting"][ticket] = {"since": started, "priority": priority, "expires": now + 15}
                    # Aging gives the oldest draft or source review an execution
                    # place even when many short semantic reviews are ready.
                    def order(token):
                        entry = data["waiting"][token]
                        return (0 if now - entry["since"] >= 20 else 1 + entry["priority"], entry["since"], token)
                    capacity = min(data["capacity"], self.maximum)
                    if (now >= data["cooldown_until"] and len(data["active"]) < capacity
                            and min(data["waiting"], key=order) == ticket):
                        del data["waiting"][ticket]
                        data["active"][ticket] = {"expires": now + job.get("timeout_seconds", 540) + 30}
                        break
                time.sleep(.2)
            else:
                raise JobError("paused")
            yield self.clock() - started
        finally:
            with self.state() as data:
                data["active"].pop(ticket, None)
                data["waiting"].pop(ticket, None)

    def observe_failure(self, outcome, delay):
        if outcome not in {"rate_limited", "quota"}:
            return
        with self.state() as data:
            now = self.clock()
            if outcome == "quota":
                data["quota"] = True
            else:
                if now >= data["cooldown_until"]:
                    data["capacity"] = max(1, data["capacity"] - 1)
                data["cooldown_until"] = max(data["cooldown_until"], now + delay)

    def configure(self, capacity, resume_quota=False):
        # A matched trial sets the cap only between runs; a live book never
        # resets its own cooldown or increases a shared cap.
        if not 1 <= capacity <= 6:
            raise ValueError("the account limit must be between 1 and 6")
        with self.state() as data:
            if data["active"] or data["waiting"] or self.clock() < data["cooldown_until"]:
                raise JobError("account_busy_or_cooling_down")
            if data["quota"] and not resume_quota:
                raise JobError("quota")
            data["capacity"] = capacity
            if resume_quota:
                data["quota"] = False


def account_directory():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "ebook-translation-account"


@contextmanager
def local_slot():
    yield 0.0


def invoke(job, directory, environment, stop):
    schema = directory / "schema.json"
    write(schema, job["schema"])
    command = [
        "codex", "exec", "--ephemeral", "--json", "--skip-git-repo-check", "--ignore-user-config",
        "-s", "read-only", "-C", str(directory), "-m", job.get("model", MODEL),
        "-c", f'model_reasoning_effort="{job.get("effort", EFFORT)}"',
        "-c", "features.apps=false", "-c", "features.shell_tool=false",
        "-c", "features.multi_agent=false", "--output-schema", str(schema),
    ]
    for path in job.get("images", []):
        command.extend(["--image", str(Path(path).resolve())])
    command.extend(["--", "-"])
    deadline = time.monotonic() + job.get("timeout_seconds", 540)
    with subprocess.Popen(command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as process:
        prompt = job["prompt"]
        interrupted = None
        while True:
            try:
                stdout, stderr = process.communicate(prompt, timeout=2)
                break
            except subprocess.TimeoutExpired:
                prompt = None
                if stop() or time.monotonic() >= deadline:
                    interrupted = "interrupted" if stop() else "transient"
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        stdout, stderr = process.communicate(timeout=6)
                    except ProcessLookupError:
                        stdout, stderr = process.communicate()
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        stdout, stderr = process.communicate()
                    break
    thread, usage, answer, errors = None, None, None, [stderr]
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "thread.started":
            thread = event.get("thread_id")
        elif kind == "turn.completed":
            usage = event.get("usage")
        elif kind == "item.completed" and event.get("item", {}).get("type") == "agent_message":
            answer = event["item"]["text"]
        elif kind in {"error", "turn.failed"}:
            errors.append(str(event.get("message") or event.get("error", {})))
    meta = {"thread": thread, "usage": usage_row(usage)}
    if interrupted or process.returncode or not thread or not answer:
        details = " ".join(errors)
        if delay := re.search(r'retry[_ -]after(?:[_ -]seconds)?["\']?\s*[:=]\s*(\d+(?:\.\d+)?)', details, re.I):
            duration = float(delay[1])
            if math.isfinite(duration):
                meta["retry_after_seconds"] = duration
        return None, meta, interrupted or event_outcome(details, process.returncode)
    try:
        return json.loads(answer), meta, "ok"
    except ValueError:
        return None, meta, "invalid_response"


class Runtime:
    def __init__(self, directory, worker=None, account=None):
        self.directory = directory.resolve()
        self.ledger = self.directory / "usage.jsonl"
        self.stop_event = threading.Event()
        self.quota_event = threading.Event()
        self.ledger_guard = threading.Lock()
        self.finished = {row["attempt_id"] for row in records(self.ledger) if row["event"] == "finished"}
        self.env = None if worker is not None else chatgpt_environment()
        self.worker = worker or invoke
        self.account = account if account is not None else (AccountQueue(account_directory()) if worker is None else None)

    def stop(self):
        return self.stop_event.is_set() or (self.directory / "PAUSED").exists()

    def run(self, job):
        hashes = [file_digest(Path(path)) for path in job.get("images", [])]
        metadata = {key: job[key] for key in ("phase", "scope")}
        metadata.update(model=job.get("model", MODEL), effort=job.get("effort", EFFORT),
                        input_sha256=digest(job["prompt"]), schema_sha256=digest(job["schema"]),
                        evidence_sha256=digest(job.get("evidence")), images_sha256=hashes,
                        image_count=len(hashes), regions=job.get("regions", []), transport="codex-cli")
        key = digest(metadata)
        target = self.directory / "jobs" / key
        receipt_path = target / "receipt.json"
        with lock(target / ".lock"):
            if receipt_path.is_file():
                receipt = read(receipt_path)
                self.reconcile(receipt)
                return receipt
            for retry in range(3):
                if self.stop():
                    raise JobError("paused")
                if self.quota_event.is_set():
                    raise JobError("quota")
                slot = self.account.slot(job, self.stop) if self.account else local_slot()
                with slot as wait:
                    if self.stop():
                        raise JobError("paused")
                    attempt = {"key": key, "attempt_id": uuid4().hex, "retry": retry,
                               "timestamp": time.time(), "prompt_utf8_bytes": len(job["prompt"].encode()),
                               "queue_wait_seconds": round(wait, 3), **metadata}
                    append(self.ledger, {**attempt, "event": "started"})
                    started = time.monotonic()
                    try:
                        result, actor, outcome = self.worker(job, target, self.env, self.stop)
                    except (OSError, ValueError):
                        result, actor, outcome = None, {"thread": None, "usage": usage_row(None)}, "local_error"
                    finished = {**attempt, **actor, "event": "finished", "outcome": outcome,
                                "elapsed_seconds": round(time.monotonic() - started, 3)}
                    delay = max((5 if outcome == "transient" else 15) * 2**retry,
                                actor.get("retry_after_seconds") or 0)
                    if self.account:
                        self.account.observe_failure(outcome, delay)
                if outcome == "ok":
                    receipt = {"result": result, "meter": finished}
                    write(receipt_path, receipt)
                    self.finish(finished)
                    return receipt
                self.finish(finished)
                if outcome == "quota":
                    self.quota_event.set()
                if outcome not in {"rate_limited", "transient"} or retry == 2:
                    raise JobError(outcome)
                if outcome != "rate_limited" or not self.account:
                    until = time.monotonic() + delay
                    while not self.stop() and time.monotonic() < until:
                        self.stop_event.wait(min(.5, max(0, until - time.monotonic())))
            raise AssertionError("exhausted retry loop")

    def reconcile(self, receipt):
        # Recovery if the previous process installed the receipt before appending
        # its finish event.
        self.finish(receipt["meter"])

    def finish(self, meter):
        with self.ledger_guard:
            if meter["attempt_id"] not in self.finished:
                append(self.ledger, meter)
                self.finished.add(meter["attempt_id"])

    def map(self, items, run, workers=3, update=None):
        if workers < 1:
            raise ValueError("workers must be positive")
        results = []
        with lock(self.directory / ".queue.lock", nonblocking=True):
            if update:
                update(results)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                tasks = {pool.submit(run, item): item for item in items}
                try:
                    for task in as_completed(tasks):
                        try:
                            results.append((tasks[task], task.result(), None))
                        except JobError as error:
                            results.append((tasks[task], None, error.outcome))
                        if update:
                            update(results)
                except BaseException:
                    self.stop_event.set()
                    for task in tasks:
                        task.cancel()
                    raise
        return results


def import_receipts(ledger, manifest):
    """Import old actor receipts or external meters from explicitly named paths."""
    for item in manifest:
        source = read(Path(item["path"]))
        actor = source.get("actor") or source.get("model_run") or source.get("worker") or source
        if not isinstance(actor, dict):
            actor = source
        thread = actor.get("thread") or item.get("provider_job_id")
        row = {"event": "finished", "attempt_id": digest([item["transport"], thread or digest(source)]),
               "phase": item["phase"], "scope": item["scope"], "transport": item["transport"],
               "model": actor.get("requested_model") or item.get("model"),
               "effort": actor.get("requested_reasoning"), "thread": thread,
               "usage": usage_row(actor.get("usage")), "elapsed_seconds": actor.get("elapsed_seconds"),
               "outcome": item.get("outcome", "imported"), "billed_pages": item.get("billed_pages")}
        append(ledger, row)


def report(path):
    unique = {}
    finalized = set()
    for row in records(path):
        if row["event"] == "finished":
            finalized.add(row["attempt_id"])
        actor = (row["transport"], row.get("thread") or row["attempt_id"])
        old = unique.get(actor)
        if old is None or (
            row["event"] == "finished" and
            (old["event"] == "started" or
             sum(v is not None for v in row.get("usage", {}).values()) >
             sum(v is not None for v in old.get("usage", {}).values()))
        ):
            unique[actor] = row
    totals = {}
    for row in unique.values():
        if row["event"] == "started" and row["attempt_id"] in finalized:
            continue
        label = f"{row['phase']} / {row['transport']} / {row.get('model') or 'unknown'}"
        total = totals.setdefault(label, {"calls": 0, "unknown_usage": 0, "billed_pages": 0,
                                         "credits_known_only": 0.0, "worker_seconds": 0.0,
                                         "queue_wait_seconds": 0.0, "retry_attempts": 0, "limited": 0,
                                         **{k: 0 for k in TOKEN_KEYS}})
        total["calls"] += 1
        total["billed_pages"] += row.get("billed_pages") or 0
        total["worker_seconds"] += row.get("elapsed_seconds") or 0
        total["queue_wait_seconds"] += row.get("queue_wait_seconds") or 0
        total["retry_attempts"] += (row.get("retry") or 0) > 0
        total["limited"] += row.get("outcome") in {"rate_limited", "quota"}
        usage = row.get("usage", {})
        cost = credits(row.get("model"), usage)
        total["credits_known_only"] += cost or 0
        total["unknown_usage"] += any(usage.get(key) is None for key in
                                      ("input_tokens", "cached_input_tokens", "output_tokens"))
        for key in TOKEN_KEYS:
            total[key] += usage.get(key) or 0
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["queue", "status", "report", "import", "pause", "resume", "account-status",
                                            "resume-account"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    state = args.directory
    if args.command in {"account-status", "resume-account"}:
        account = AccountQueue(account_directory())
        if args.command == "resume-account":
            account.configure(3, resume_quota=True)
        with account.state() as data:
            print(encode({"capacity": data["capacity"], "active": len(data["active"]),
                          "waiting": len(data["waiting"]), "quota": data["quota"],
                          "cooldown_until": data["cooldown_until"]}))
        return
    if args.command == "pause":
        state.mkdir(parents=True, exist_ok=True)
        (state / "PAUSED").touch()
        return
    if args.command == "resume":
        (state / "PAUSED").unlink(missing_ok=True)
        return
    if args.command == "report":
        print(encode(report(state / "usage.jsonl")))
        return
    if args.command == "status":
        summaries = [read(path) for name in ("progress.json", "queue-progress.json")
                     if (path := state / name).is_file()]
        print(encode({"paused": (state / "PAUSED").exists(), "progress": summaries}))
        return
    if not args.manifest:
        parser.error("this command requires a manifest")
    jobs = read(args.manifest)
    if args.command == "import":
        import_receipts(state / "usage.jsonl", jobs)
        return
    runtime = Runtime(state)
    def update(results):
        counts = Counter(error or "ok" for _, _, error in results)
        summary = {"total_jobs": len(jobs), "returned_jobs": len(results), "outcomes": counts}
        write(state / "queue-progress.json", summary)
        return summary

    results = runtime.map(jobs, runtime.run, args.workers, update=update)
    write(state / "queue-results.json",
          [{"scope": job["scope"], "key": receipt["meter"]["key"] if receipt else None,
            "outcome": error or "ok"} for job, receipt, error in results])
    print(encode(update(results)))
    if any(error for _, _, error in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
