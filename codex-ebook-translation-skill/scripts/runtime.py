"""Resumable Codex jobs and a book-local usage ledger."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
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
              "output_tokens", "reasoning_output_tokens", "total_tokens")
RATES = {"gpt-6-luna": (2.5, 0.25, 12.5), "gpt-5.6-luna": (5, 0.5, 30),
         "gpt-6.2-sol": (50, 2.5, 250)}
NATIVE = "codex-desktop"
NATIVE_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
NATIVE_LOG_SUFFIX = re.compile(r"(" + NATIVE_ID.pattern + r")\.jsonl$", re.I)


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


def invoke(job, directory, environment, stop, *, disable_plugins=True):
    schema = directory / "schema.json"
    write(schema, job["schema"])
    command = [
        "codex", "exec", "--ephemeral", "--json", "--skip-git-repo-check", "--ignore-user-config",
        "-s", "read-only", "-C", str(directory), "-m", job.get("model", MODEL),
        "-c", f'model_reasoning_effort="{job.get("effort", EFFORT)}"',
        "-c", "features.apps=false", "-c", "features.shell_tool=false",
        "-c", "features.multi_agent=false", "--output-schema", str(schema),
    ]
    if disable_plugins:
        command.extend(["--disable", "plugins"])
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
                    self.finish(finished, fresh=True)
                    return receipt
                self.finish(finished, fresh=True)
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

    def finish(self, meter, *, fresh=False):
        with self.ledger_guard:
            if meter["attempt_id"] not in self.finished:
                if fresh:
                    append(self.ledger, meter)
                else:
                    record_meters(self.ledger, [meter])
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


def meter_identity(row):
    transport = native_transport(row["transport"])
    thread = row.get("thread")
    native = transport == NATIVE or row.get("record_type") == "model_usage"
    if row.get("record_type") == "account_snapshot":
        key = ["account_snapshot", row.get("provider_job_id") or row["attempt_id"]]
    elif transport == "codex-cli":
        legacy = row.get("record_type") == "legacy_cli" or (
            thread and row["attempt_id"] == digest([transport, thread]))
        key = ["legacy_cli" if legacy else "attempt", row["attempt_id"]]
    elif native and thread and row.get("response_id"):
        key = ["response", thread, row["response_id"]]
    elif native:
        key = ["legacy", thread or row["attempt_id"]]
    else:
        key = [row.get("record_type", "external"), row.get("provider_job_id") or thread or row["attempt_id"]]
    return transport, *key


def more_complete(old, row):
    if old["event"] != row["event"]:
        return row if row["event"] == "finished" else old
    merged = {**old, **{k: v for k, v in row.items() if v is not None and old.get(k) is None}}
    left, right = usage_row(old.get("usage")), usage_row(row.get("usage"))
    for key in TOKEN_KEYS:
        if left[key] is None:
            left[key] = right[key]
        elif right[key] is not None and left[key] != right[key]:
            raise ValueError(f"Conflicting token counts for {meter_identity(row)!r}")
    merged["usage"] = left
    return merged


def effective_meters(path):
    unique = {}
    for row in records(path):
        key = meter_identity(row)
        unique[key] = more_complete(unique[key], row) if key in unique else row
    return unique


def record_meters(ledger, meters):
    """Persist finished observations by their immutable identity across processes."""
    updates = {}
    with lock(ledger.with_suffix(".import.lock")):
        unique = effective_meters(ledger)
        for row in meters:
            key = meter_identity(row)
            previous = unique.get(key)
            combined = more_complete(previous, row) if previous is not None else row
            if combined != previous:
                unique[key] = combined
                updates[key] = combined
        for combined in updates.values():
            append(ledger, combined)
    return len(updates)


def native_transport(transport):
    return NATIVE if transport in {NATIVE, "desktop-native", "native", "codex-native"} else transport


def account_snapshot(source):
    allowed = {"used_percent", "window_minutes", "window_duration_mins", "resets_at", "remaining", "limit",
               "balance", "has_credits", "unlimited", "timestamp", "primary", "secondary", "credits"}
    if not isinstance(source, dict):
        return None
    values = {}
    for key, value in source.items():
        if key not in allowed:
            continue
        if isinstance(value, dict):
            values[key] = account_snapshot(value)
        elif type(value) in {int, bool} or (type(value) is float and math.isfinite(value)):
            values[key] = value
        elif key == "timestamp" and isinstance(value, str):
            values[key] = datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    return values


def import_receipts(ledger, manifest):
    """Import only explicitly selected meter fields, never the receipt's result."""
    rows = []
    for item in manifest:
        source = read(Path(item["path"]))
        actor = source.get("meter") or source.get("actor") or source.get("model_run") or source.get("worker") or source
        if not isinstance(actor, dict):
            actor = source
        transport = native_transport(item["transport"])
        response_id = actor.get("response_id") or item.get("response_id")
        thread = actor.get("thread") or actor.get("thread_id") or item.get("thread")
        provider_id = item.get("provider_job_id") or actor.get("provider_job_id")
        record_type = item.get("record_type") or (
            "model_usage" if transport in {NATIVE, "codex-cli"} else "external")
        snapshot = account_snapshot(source.get("snapshot", source)) if record_type == "account_snapshot" else None
        if record_type == "account_snapshot" and not snapshot:
            raise ValueError("An account snapshot must contain a measured account field")
        attempt = actor.get("attempt_id") or item.get("attempt_id")
        if transport == "codex-cli" and not attempt:
            # Preserve the old single-receipt identity when no attempt number was recorded.
            attempt = digest([transport, thread or digest(source)])
            record_type = "legacy_cli"
        row = {"event": "finished", "attempt_id": attempt or digest([transport, thread, response_id,
               provider_id, snapshot if snapshot is not None else digest(source)]),
               "phase": item["phase"], "scope": item["scope"], "transport": transport, "record_type": record_type,
               "model": actor.get("model") or actor.get("requested_model") or item.get("model"),
               "effort": actor.get("effort") or actor.get("requested_reasoning"),
               "thread": thread, "response_id": response_id, "provider_job_id": provider_id,
               "usage": usage_row(actor.get("usage")) if snapshot is None else usage_row(None),
               "elapsed_seconds": actor.get("elapsed_seconds"),
               "outcome": item.get("outcome", actor.get("outcome", "imported"))}
        for measure in ("billed_pages", "billed_images"):
            value = item.get(measure, actor.get(measure))
            row[measure] = value if type(value) is int and value >= 0 else None
        if snapshot is not None:
            row["snapshot"] = snapshot
        rows.append(row)
    return record_meters(ledger, rows)


def time_bound(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("Native usage timestamps must include a time zone")
    return moment.timestamp()


def native_session_logs(directory=None):
    base = Path(directory or (Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions")).resolve()
    if not base.is_dir():
        raise ValueError("Native session directory does not exist")
    for path in base.rglob("rollout-*.jsonl"):
        match = NATIVE_LOG_SUFFIX.search(path.name)
        if match and not path.is_symlink() and path.resolve().is_relative_to(base):
            yield match[1], path


def find_native_thread(root_session, agent_path, sessions_directory=None):
    """Resolve an exact canonical agent path using only native session headers."""
    if not NATIVE_ID.fullmatch(root_session) or not re.fullmatch(r"/root(?:/[a-zA-Z0-9_-]+)+", agent_path):
        raise ValueError("Provide the root session UUID and a canonical subagent path")
    depth = agent_path.count("/") - 1
    matches = set()
    for thread, path in native_session_logs(sessions_directory):
        try:
            with path.open("rb") as stream:
                line = stream.readline(4 * 1024 * 1024)
            if not line.endswith(b"\n"):
                continue
            header = json.loads(line)
            data = header.get("payload", {})
            if (header.get("type") != "session_meta" or data.get("session_id") != root_session
                    or data.get("id") != thread or data.get("agent_path") != agent_path):
                continue
            spawn = data["source"]["subagent"]["thread_spawn"]
            if (spawn["agent_path"] == agent_path and spawn["depth"] == depth
                    and spawn["parent_thread_id"] == data.get("parent_thread_id")
                    and NATIVE_ID.fullmatch(spawn["parent_thread_id"])
                    and (depth > 1 or spawn["parent_thread_id"] == root_session)):
                matches.add(thread)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    if len(matches) != 1:
        raise JobError("native_thread_ambiguous" if matches else "native_thread_not_found")
    return matches.pop()


def collect_native(ledger, manifest):
    """Read only exact per-response counters for explicitly scoped desktop threads."""
    session = manifest["root_session_id"]
    start, end = (time_bound(manifest[key]) for key in ("from", "until"))
    threads = manifest["threads"]
    if not NATIVE_ID.fullmatch(session) or start >= end or not threads or any(
        not NATIVE_ID.fullmatch(thread) for thread in threads
    ):
        raise ValueError("A root session, explicit thread IDs and a nonempty time window are required")
    meters, matched, warnings = [], set(), Counter()
    for thread, path in sorted(native_session_logs(manifest.get("sessions_directory"))):
        if thread not in threads:
            continue
        matched.add(thread)
        with path.open("rb") as stream:
            for line in stream:
                if b'"token_usage_record"' not in line:
                    continue
                if not line.endswith(b"\n"):
                    warnings["partial_token_records"] += 1
                    continue
                try:
                    event = json.loads(line)
                    if event.get("type") != "token_usage_record":
                        continue
                    data = event["payload"]
                    moment = time_bound(event["timestamp"])
                    if (data.get("thread_id") != thread or data.get("session_id") != session
                            or not start <= moment < end):
                        continue
                    if manifest.get("root_turn_id") and data.get("root_turn_id") != manifest["root_turn_id"]:
                        continue
                    response_id = data.get("response_id")
                    if not isinstance(response_id, str) or not response_id.startswith("resp_"):
                        warnings["missing_response_ids"] += 1
                        continue
                    assignment = threads[thread]
                    scope = assignment.get("turns", {}).get(data.get("turn_id"), assignment)
                    meters.append({"event": "finished", "attempt_id": digest([NATIVE, thread, response_id]),
                                   "record_type": "model_usage", "transport": NATIVE, "thread": thread,
                                   "response_id": response_id, "turn_id": data.get("turn_id"),
                                   "timestamp": moment, "phase": scope["phase"], "scope": scope["scope"],
                                   "model": data.get("model"), "usage": usage_row(data.get("usage")),
                                   "outcome": "recorded"})
                except (KeyError, TypeError, ValueError, AttributeError):
                    warnings["invalid_token_records"] += 1
    added = record_meters(ledger, meters)
    return {"matched_threads": sorted(matched), "missing_threads": sorted(set(threads) - matched),
            "threads_without_usage": sorted(matched - {meter["thread"] for meter in meters}),
            "responses": len({meter_identity(meter) for meter in meters}), "new_ledger_events": added,
            **warnings}


def report(path):
    unique = effective_meters(path)
    detailed = {(key[0], key[2]) for key in unique if key[1] == "response"}
    cli_threads = {}
    for key, row in unique.items():
        if key[:2] == ("codex-cli", "attempt") and row.get("thread"):
            cli_threads.setdefault(row["thread"], []).append(row)
    totals = {}
    for key, row in unique.items():
        label = f"{row['phase']} / {row['transport']} / {row.get('model') or 'unknown'}"
        total = totals.setdefault(label, {"calls": 0, "unknown_usage": 0, "billed_pages": 0, "billed_images": 0,
                                         "credits_known_only": 0.0, "worker_seconds": 0.0,
                                         "queue_wait_seconds": 0.0, "retry_attempts": 0, "limited": 0,
                                         "unknown_credits": 0, "unknown_billed_pages": 0, "unknown_billed_images": 0,
                                         "legacy_unattributed": 0, "account_snapshots": [],
                                         "known_tokens": {key: 0 for key in TOKEN_KEYS},
                                         **{k: 0 for k in TOKEN_KEYS}})
        if row.get("record_type") == "account_snapshot":
            total["account_snapshots"].append(row["snapshot"])
            continue
        if key[1] == "legacy" and (key[0], key[2]) in detailed:
            total["legacy_unattributed"] += 1
            continue
        if key[1] == "legacy_cli" and (attempts := cli_threads.get(row.get("thread"))):
            usage = usage_row(row.get("usage"))
            if len(attempts) == 1 and all(attempts[0].get(name) == row.get(name) for name in
                    ("phase", "scope", "model")) and all(
                    usage[name] is not None and usage[name] == attempts[0].get("usage", {}).get(name)
                    for name in ("input_tokens", "cached_input_tokens", "output_tokens")):
                continue
            total["legacy_unattributed"] += 1
            continue
        total["calls"] += 1
        if "ocr" in row["transport"].lower():
            total["unknown_billed_pages"] += row.get("billed_pages") is None
        if "image" in row["transport"].lower():
            total["unknown_billed_images"] += row.get("billed_images") is None
        total["billed_pages"] += row.get("billed_pages") or 0
        total["billed_images"] += row.get("billed_images") or 0
        total["worker_seconds"] += row.get("elapsed_seconds") or 0
        total["queue_wait_seconds"] += row.get("queue_wait_seconds") or 0
        total["retry_attempts"] += (row.get("retry") or 0) > 0
        total["limited"] += row.get("outcome") in {"rate_limited", "quota"}
        usage = row.get("usage", {})
        cost = credits(row.get("model"), usage)
        total["credits_known_only"] += cost or 0
        total["unknown_credits"] += cost is None
        total["unknown_usage"] += any(usage.get(key) is None for key in
                                      ("input_tokens", "cached_input_tokens", "output_tokens"))
        for key in TOKEN_KEYS:
            total[key] += usage.get(key) or 0
            total["known_tokens"][key] += usage.get(key) is not None
    for total in totals.values():
        total["token_totals_known_only"] = {key: total[key] if total["known_tokens"][key] else None
                                            for key in TOKEN_KEYS}
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["queue", "status", "report", "import", "pause", "resume", "account-status",
                                            "resume-account", "collect-native"])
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
    if args.command == "collect-native":
        print(encode(collect_native(state / "usage.jsonl", jobs)))
        return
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
