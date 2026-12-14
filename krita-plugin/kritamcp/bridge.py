"""Qt-independent, bounded handoff from HTTP workers to the GUI thread."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from enum import Enum
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
from socketserver import ThreadingMixIn
from sys import getsizeof
from threading import BoundedSemaphore, Condition, Event, RLock
from time import monotonic
from typing import Callable, Final, Protocol, TypeAlias
from urllib.parse import urlsplit
from uuid import uuid4

Json: TypeAlias = str | int | float | bool | None | list["Json"] | dict[str, "Json"]
Result: TypeAlias = dict[str, Json]
VERSION: Final = "0.9.0"
MAX_PENDING: Final = 32
MAX_FINISHED: Final = 128
MAX_RESULT_BYTES: Final = 64 * 1024 * 1024
JOB_TTL: Final = 900
_CONTROLS = frozenset(("async", "request_id", "dry_run"))


class BatchWork(Protocol):
    def step(self, checkpoint: Callable[[], None]) -> Result | None: ...
    def stop(self) -> Result: ...


class CommandError(Exception):
    def __init__(self, message: str):
        self.message = message
        super().__init__(message)

    def __str__(self) -> str:
        return self.message


class _HTTPError(CommandError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _result_bytes(value: Json) -> int:
    """Conservative retained size, without serializing or copying inline PNGs."""
    size = getsizeof(value)
    if isinstance(value, dict):
        size += sum(getsizeof(k) + _result_bytes(v) for k, v in value.items())
    elif isinstance(value, (tuple, list)):
        size += sum(map(_result_bytes, value))
    return size


def _plan(action, params, command) -> Result:
    steps, paths = 1, int(action in ("draw", "stroke"))
    if getattr(command, "is_batch", False):
        steps = len(command.children)
        paths = sum(child.action.value in ("stroke", "fill_polygon", "gradient_polygon")
                    for child in command.children)
    return {"action": action, "context": params.get("context", "default"),
            "command_count": len(params["commands"]) if action == "batch" else 1,
            "step_count": steps, "path_count": paths}


class State(Enum):
    QUEUED = 1
    RUNNING = 2
    COMPLETE = 3
    CANCELLED = 4


class Request:
    """One execution, optionally shared by multiple HTTP callers."""

    def __init__(self, command, timeout: float, *, lock=None, plan=None, digest=None, retain=None):
        self.command = command
        self.created = monotonic()
        self.deadline = None if plan or getattr(command, "is_batch", False) else self.created + timeout
        self.condition = Condition(lock)
        self.plan = plan
        self.digest = digest
        self.retain = retain
        self.finished = None
        self.completed = 0
        self.failed = False
        self.result_bytes = 0
        self.cancel_requested = False
        self.state = State.QUEUED
        self.result: Result = {}
        self.stopping = Event()
        self.batch: BatchWork | None = None

    def start(self) -> bool:
        with self.condition:
            if self.state is not State.QUEUED:
                return False
            if self.deadline is not None and monotonic() >= self.deadline:
                self.cancel()
                return False
            self.state = State.RUNNING
            return True

    def cancel(self, *, shutdown: bool = False) -> None:
        with self.condition:
            if self.state is State.QUEUED:
                self.finish({"error": "Queued command cancelled before execution", "execution_state": "cancelled",
                             "outcome_uncertain": False, "retry_safe": True}, cancelled=True)
            elif self.state is State.RUNNING:
                if shutdown:
                    self.stopping.set()
                else:
                    # A user cancellation never interrupts a native child or its cleanup.
                    self.cancel_requested = True

    def checkpoint(self) -> None:
        if self.stopping.is_set():
            raise CommandError("Bridge is shutting down; execution stopped before next mutation")
        if self.deadline is not None and monotonic() >= self.deadline:
            raise CommandError("Request deadline exceeded; execution stopped at checkpoint. Earlier mutations may remain; do not retry automatically")

    def finish(self, result: Result, *, cancelled: bool = False) -> None:
        if self.plan:
            completed = result.get("completed_count", self.completed if "error" in result else self.plan["step_count"])
            if hasattr(self.command, "response"):
                result = self.command.response(result)
            self.result_bytes = _result_bytes(result)
        with self.condition:
            self.command = None
            self.result = result
            self.state = State.CANCELLED if cancelled else State.COMPLETE
            self.finished = monotonic()
            if self.plan:
                self.completed = completed
                self.failed = "error" in result
                self.retain(self)
                self.retain = None
            self.condition.notify_all()

    def snapshot(self, *, include_result=False, timeout=0) -> Result:
        with self.condition:
            if timeout != 0:
                self.condition.wait_for(lambda: self.finished is not None, timeout)
            state = self.state.name.lower()
            if self.state is State.COMPLETE:
                state = "failed" if self.failed else "completed"
            end = self.finished if self.finished is not None else monotonic()
            summary = {**self.plan, "state": state, "completed_count": self.completed,
                       "elapsed_ms": int((end - self.created) * 1000)}
            if self.cancel_requested and self.state is State.RUNNING:
                summary["cancel_requested"] = True
            if include_result and self.finished is not None:
                return {**self.result, **summary}
            return summary

    def stop_batch(self) -> None:
        result = self.batch.stop()
        if self.cancel_requested:
            message = "Batch cancelled before next command; completed changes were not rolled back"
            result.update(error=message, execution_state="cancelled", retry_safe=False, atomic=False)
            if "failing_result" in result:
                result["failing_result"]["error"] = message
        self.finish(result, cancelled=self.cancel_requested)

    def wait(self) -> Result:
        with self.condition:
            self.condition.wait_for(
                lambda: self.state in (State.COMPLETE, State.CANCELLED),
                None if self.deadline is None else max(0, self.deadline - monotonic()),
            )
            if self.state is State.QUEUED:
                self.cancel()
            if self.state is State.RUNNING:
                return {"error": "Command already executing; outcome unknown. Do not retry automatically",
                        "execution_state": "running", "outcome_uncertain": True, "retry_safe": False}
            return self.result


class CommandQueue:
    """Bounded FIFO with a single queued GUI wakeup for pending work."""

    def __init__(self, capacity: int = MAX_PENDING, *, notify: Callable[[], None] | None = None):
        self.notify = notify
        self.scheduled = False
        self.capacity = capacity
        self.queue: deque[Request] = deque()
        # Conditions share this lock so admission, cancellation and publication
        # are atomic. Native calls and HTTP waits never hold it.
        self.lock = RLock()
        self.jobs: dict[str, Request] = {}
        self.finished: deque[Request] = deque()
        self.retained_bytes = 0
        self.closed = False
        self.processing = False
        self.active: Request | None = None

    def _retain_locked(self, request: Request) -> None:
        self.finished.append(request)
        self.retained_bytes += request.result_bytes
        self._prune_locked()

    def _prune_locked(self) -> None:
        cutoff = monotonic() - JOB_TTL
        while self.finished and (len(self.finished) > MAX_FINISHED or self.finished[0].finished <= cutoff):
            old = self.finished.popleft()
            del self.jobs[old.plan["job_id"]]
            self.retained_bytes -= old.result_bytes
        if self.retained_bytes > MAX_RESULT_BYTES:
            # Keep identity and progress even if a large preview must be discarded.
            for old in self.finished:
                if old.result_bytes:
                    self.retained_bytes -= old.result_bytes
                    old.result_bytes = 0
                    old.result = {"error": "Job result evicted; do not resubmit", "retry_safe": False}
                    if self.retained_bytes <= MAX_RESULT_BYTES:
                        break

    def _lookup_locked(self, key, value):
        self._prune_locked()
        if key == "job_id":
            return self.jobs.get(value)
        return next((item for item in self.jobs.values() if item.plan.get("request_id") == value), None)

    def existing(self, request_id, digest):
        with self.lock:
            previous = self._lookup_locked("request_id", request_id)
            if previous and previous.digest != digest:
                raise _HTTPError(409, "request_id conflict: different command payload")
            return previous

    def submit(self, command, timeout: float = 120, *, plan=None, digest=None) -> Request:
        with self.lock:
            if plan and "request_id" in plan:
                previous = self.existing(plan["request_id"], digest)
                if previous:
                    return previous
            self.queue = deque(item for item in self.queue if item.state is State.QUEUED)
            if self.closed:
                raise _HTTPError(503, "Bridge is shutting down")
            if len(self.queue) >= self.capacity:
                raise _HTTPError(503, "Command queue full; retry after pending work finishes")
            request = Request(command, timeout, lock=self.lock, plan=plan, digest=digest,
                              retain=self._retain_locked if plan else None)
            if plan:
                plan["job_id"] = uuid4().hex
                self.jobs[plan["job_id"]] = request
            self.queue.append(request)
            wake = self._schedule_locked()
        if wake:
            wake()
        return request

    def _schedule_locked(self) -> Callable[[], None] | None:
        if self.closed or self.processing or self.scheduled or self.notify is None:
            return None
        if self.active is None and not self.queue:
            return None
        self.scheduled = True
        return self.notify

    def process_one(self, execute: Callable[..., Result | BatchWork]) -> bool:
        with self.lock:
            self.scheduled = False
            if self.processing or (self.active is None and not self.queue):
                return False
            request = self.active if self.active is not None else self.queue.popleft()
            self.active = request
            self.processing = True
        try:
            if request.state is State.RUNNING or request.start():
                try:
                    if request.batch is None:
                        started = execute(request.command, request.checkpoint)
                        if isinstance(started, dict):
                            request.finish(started)
                            return True
                        request.batch = started
                    with self.lock:
                        cancel = request.cancel_requested
                    if cancel:
                        request.stop_batch()
                        return True
                    result = request.batch.step(request.checkpoint)
                    if result is None:
                        with self.lock:
                            request.completed += 1
                            cancel = request.cancel_requested
                        if cancel:
                            request.stop_batch()
                except Exception as error:
                    import traceback
                    traceback.print_exc()
                    result = {"error": str(error), "outcome_uncertain": True, "retry_safe": False}
                if result is not None:
                    request.finish(result)
        finally:
            with self.lock:
                if self.closed and request.state is State.RUNNING and request.batch is not None:
                    request.stop_batch()
                if request.state in (State.COMPLETE, State.CANCELLED):
                    self.active = None
                    request.batch = None
                self.processing = False
                # Submissions during native calls rely on this turn to wake the GUI.
                wake = self._schedule_locked()
            if wake:
                wake()
        return True

    def close(self) -> None:
        with self.lock:
            self.closed = True
            for request in self.queue:
                request.cancel()
            self.queue.clear()
            if self.active is not None:
                self.active.cancel(shutdown=True)
                if not self.processing and self.active.batch is not None:
                    self.active.stop_batch()
                    self.active.batch = None
                    self.active = None


class BridgeServer(ThreadingMixIn, HTTPServer):
    """Loopback HTTP with a hard connection cap, not a request-rate throttle."""

    daemon_threads = True
    request_queue_size = MAX_PENDING
    allow_reuse_address = True

    def __init__(self, port: int, queue: CommandQueue, prepare: Callable, info: Result):
        self.queue = queue
        self.prepare = prepare
        self.info = info
        self.slots = BoundedSemaphore(MAX_PENDING)
        # Leave workers free for status, cancellation and health during long paints.
        self.wait_slots = BoundedSemaphore(MAX_PENDING - 4)
        self.serving = Event()
        super().__init__(("127.0.0.1", port), PaintRequestHandler)

    def service_actions(self):
        self.serving.set()
        with self.queue.lock:
            self.queue._prune_locked()

    @contextmanager
    def _waiting(self):
        if not self.wait_slots.acquire(blocking=False):
            raise _HTTPError(503, "Wait capacity full; poll status or retry later")
        try:
            yield
        finally:
            self.wait_slots.release()

    def _job(self, params) -> Result:
        operation = params.get("operation")
        if operation == "list":
            context = params.get("context")
            if set(params) - {"operation", "context"} or ("context" in params and (
                    not isinstance(context, str) or not context.strip() or len(context) > 64 or "\0" in context)):
                raise CommandError("list accepts only an optional context name")
            with self.queue.lock:
                self.queue._prune_locked()
                return {"jobs": [job.snapshot() for job in reversed(self.queue.jobs.values())
                                 if context is None or job.plan["context"] == context]}
        if operation not in ("status", "result", "wait", "cancel"):
            raise CommandError("Expected job operation status, list, result, wait or cancel")
        lookup = "job_id" if "job_id" in params else "request_id"
        allowed = {"operation", lookup}
        timeout = 0
        if operation == "wait":
            allowed.add("timeout_ms")
            timeout = params.get("timeout_ms", 20000)
            if type(timeout) is not int or not 0 <= timeout <= 20000:
                raise CommandError("timeout_ms must be an integer in 0..20000")
        value = params.get(lookup)
        if set(params) - allowed or not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise CommandError("Expected exactly one job_id or request_id and no extra parameters")
        with self.queue.lock:
            request = self.queue._lookup_locked(lookup, value)
            if request is None:
                raise _HTTPError(404, "Unknown or expired job")
            if operation == "cancel":
                request.cancel()
            if not timeout or request.finished is not None:
                return request.snapshot(include_result=operation in ("result", "wait"))
        with self._waiting():
            return request.snapshot(include_result=True, timeout=timeout / 1000)

    def dispatch(self, raw) -> Result:
        if not isinstance(raw, dict) or set(raw) - {"action", "params"} or not isinstance(raw.get("params", {}), dict):
            raise CommandError("Expected action/params object")
        action = raw.get("action")
        params = raw.get("params", {})
        if action == "job":
            return self._job(params)
        if action == "batch" and isinstance(params.get("commands"), list):
            for child in params["commands"]:
                if isinstance(child, dict) and (not _CONTROLS.isdisjoint(child) or (
                        isinstance(child.get("params"), dict) and not _CONTROLS.isdisjoint(child["params"]))):
                    raise CommandError("Job controls are only allowed on the outer command")
        if not _CONTROLS.isdisjoint(params):
            if action not in ("draw", "batch", "stroke"):
                raise CommandError("Job controls require draw, batch or stroke")
            params = params.copy()
            raw = {"action": action, "params": params}
        asynchronous = params.pop("async", False)
        dry = params.pop("dry_run", False)
        if type(asynchronous) is not bool or type(dry) is not bool:
            raise CommandError("async and dry_run must be booleans")
        request_id = params.get("request_id")
        if "request_id" in params:
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
                raise CommandError("request_id must be a string of 1..128 characters")
            del params["request_id"]
        if dry:
            return {"ok": True, "dry_run": True, **_plan(action, params, self.prepare(raw))}
        if not asynchronous and not request_id:
            command = self.prepare(raw)
            with self._waiting():
                result = self.queue.submit(command).wait()
                return command.response(result) if hasattr(command, "response") else result
        if asynchronous:
            return self._submit_job(raw, request_id).snapshot()
        with self._waiting():
            request = self._submit_job(raw, request_id)
            return request.snapshot(include_result=True, timeout=None)

    def _submit_job(self, raw, request_id) -> Request:
        digest = None
        if request_id:
            canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), allow_nan=False)
            digest = sha256(canonical.encode()).digest()
            del canonical
            # Fast replay before potentially expensive path compilation. submit()
            # checks again under the admission lock for competing first callers.
            previous = self.queue.existing(request_id, digest)
            if previous:
                return previous
        command = self.prepare(raw)
        plan = _plan(raw["action"], raw["params"], command)
        if request_id:
            plan["request_id"] = request_id
        return self.queue.submit(command, plan=plan, digest=digest)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                body = b'{"error":"HTTP capacity full"}'
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except (RuntimeError, OSError):
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class PaintRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json_response(self, data: Result, status: int = 200):
        body = json.dumps(data, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        match urlsplit(self.path).path:
            case "/health":
                self.send_json_response({"status": "ok", "plugin": "kritamcp", "version": VERSION})
            case "/info":
                self.send_json_response({"status": "ok", "version": VERSION, **self.server.info})
            case _:
                self.send_json_response({"error": "Unknown endpoint"}, 404)

    def do_POST(self):
        if "Origin" in self.headers:
            self.send_json_response({"error": "Origin headers are forbidden; use an originless native client"}, 403)
            return
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or content_types[0].partition(";")[0].strip().lower() != "application/json":
            self.send_json_response({"error": "Content-Type must be application/json"}, 415)
            return
        if urlsplit(self.path).path not in ("/", "/command"):
            self.send_json_response({"error": "Unknown endpoint"}, 404)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            self.send_json_response({"error": "A single positive Content-Length is required"}, 400)
            return
        try:
            length = int(lengths[0])
        except ValueError:
            self.send_json_response({"error": "Invalid Content-Length"}, 400)
            return
        if length < 1:
            self.send_json_response({"error": "A positive Content-Length is required"}, 400)
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise CommandError("Incomplete payload")
            raw = json.loads(body)
            del body
            result = self.server.dispatch(raw)
        except _HTTPError as error:
            self.send_json_response({"error": str(error)}, error.status)
            return
        except (CommandError, ValueError, TypeError, UnicodeError, RecursionError, OverflowError, socket.timeout) as error:
            self.send_json_response({"error": str(error)}, 400)
            return
        self.send_json_response(result, 500 if "error" in result else 200)
