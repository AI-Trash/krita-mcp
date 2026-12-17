from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib.util
import json
from pathlib import Path
import sys
from threading import Barrier, BoundedSemaphore, Event, Thread, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "krita-plugin" / "kritamcp" / "bridge.py"
SPEC = importlib.util.spec_from_file_location("bridge_under_test", SOURCE)
bridge = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bridge
SPEC.loader.exec_module(bridge)


class QueueTests(unittest.TestCase):
    def test_expired_queued_request_never_executes(self):
        queue = bridge.CommandQueue()
        request = queue.submit({"action": "undo"}, timeout=0)
        called = []

        queue.process_one(lambda *args: called.append(args))

        self.assertEqual(called, [])
        self.assertEqual(request.state, bridge.State.CANCELLED)
        self.assertIn("error", request.wait())

    def test_wait_cancels_queued_work_before_mutation(self):
        request = bridge.Request({}, timeout=0)

        result = request.wait()

        self.assertIn("error", result)
        self.assertFalse(request.start())

    def test_running_deadline_reports_unknown_outcome(self):
        with patch.object(bridge, "monotonic", return_value=0) as clock:
            request = bridge.Request({}, timeout=10)
            self.assertTrue(request.start())
            clock.return_value = 11

            result = request.wait()

        self.assertEqual(result["execution_state"], "running")
        self.assertIn("error", result)

    def test_checkpoint_stops_between_mutations(self):
        with patch.object(bridge, "monotonic", return_value=0) as clock:
            request = bridge.Request({}, timeout=10)
            request.start()
            request.checkpoint()
            clock.return_value = 11

            with self.assertRaises(bridge.CommandError):
                request.checkpoint()

    def test_batch_checkpoint_and_wait_survive_elapsed_deadline(self):
        with patch.object(bridge, "monotonic", return_value=0) as clock:
            request = bridge.Request(SimpleNamespace(is_batch=True), timeout=120)
            request.start()
            clock.return_value = 121
            request.checkpoint()
            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = Event()
                def wait():
                    waiting.set()
                    return request.wait()
                future = pool.submit(wait)
                self.assertTrue(waiting.wait(2))
                premature = future.done()
                request.finish({"completed_count": 2})
                result = future.result(2)

        self.assertFalse(premature)
        self.assertEqual(result, {"completed_count": 2})

    def test_queue_capacity_and_reclamation(self):
        queue = bridge.CommandQueue(capacity=1)
        first = queue.submit({})
        with self.assertRaises(bridge.CommandError):
            queue.submit({})
        first.cancel()

        second = queue.submit({})

        self.assertEqual(len(queue.queue), 1)
        self.assertIs(queue.queue[0], second)

    def test_each_request_has_its_own_result(self):
        queue = bridge.CommandQueue()
        first, second = queue.submit({"value": 1}), queue.submit({"value": 2})

        queue.process_one(lambda command, checkpoint: {"value": command["value"]})
        queue.process_one(lambda command, checkpoint: {"value": command["value"]})

        self.assertEqual(first.wait(), {"value": 1})
        self.assertEqual(second.wait(), {"value": 2})

    def test_close_cancels_pending_and_rejects_submission(self):
        queue = bridge.CommandQueue()
        request = queue.submit({})

        queue.close()

        self.assertEqual(request.state, bridge.State.CANCELLED)
        with self.assertRaises(bridge.CommandError):
            queue.submit({})

    def test_reentrant_gui_drain_cannot_interleave_commands(self):
        queue = bridge.CommandQueue()
        first, second = queue.submit({"value": 1}), queue.submit({"value": 2})
        nested = []
        def execute(command, checkpoint):
            nested.append(queue.process_one(lambda *args: {"status": "unexpected"}))
            return {"value": command["value"]}

        queue.process_one(execute)

        self.assertEqual(nested, [False])
        self.assertEqual(first.wait(), {"value": 1})
        self.assertEqual(second.state, bridge.State.QUEUED)
        queue.process_one(lambda command, checkpoint: {"value": command["value"]})
        self.assertEqual(second.wait(), {"value": 2})


class SignalledQueue(bridge.CommandQueue):
    def __init__(self):
        super().__init__()
        self.arrived = Event()

    def submit(self, *args, **kwargs):
        request = super().submit(*args, **kwargs)
        self.arrived.set()
        return request


class Steps:
    def __init__(self, count, *, fail=None, paint=None):
        self.count = count
        self.fail = fail
        self.paint = paint
        self.results = []

    def step(self, checkpoint, advance):
        if len(self.results) == self.fail:
            return {"error": "paint failed", "failing_index": self.fail,
                    "completed_count": self.fail, "results": self.results, "atomic": False}
        if self.paint:
            self.paint()
        checkpoint()
        self.results.append({"painted": True})
        if len(self.results) == self.count:
            return {"completed_count": self.count, "results": self.results, "_png": "cG5n"}

    def stop(self):
        return {"error": "shutting down", "completed_count": len(self.results),
                "failing_result": {"error": "shutting down"}, "results": self.results}


def drawing(raw):
    def plan(request):
        params = request["params"]
        stroke = request["action"] == "stroke"
        return {"action": request["action"], "context": params.get("context", "default"),
                "command_count": len(params.get("commands", [None])),
                "step_count": 1 if stroke else 3, "path_count": 1 if stroke else 2}
    return SimpleNamespace(plan=plan, is_batch=raw["action"] != "stroke")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.queue = SignalledQueue()

        def prepare(raw):
            if not isinstance(raw, dict) or raw.get("action") != "undo" or not isinstance(raw.get("params", {}), dict):
                raise bridge.CommandError("Invalid action/params")
            return raw

        self.server = bridge.BridgeServer(0, self.queue, prepare, {"commands": ["undo"]},
                                          job_actions={"stroke", "batch", "draw"})
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.queue.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            request_headers = ({"Content-Type": "application/json"} if method == "POST" else {}) | (headers or {})
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def post(self, action, **params):
        return self.request("POST", "/", json.dumps({"action": action, "params": params}))

    def job(self, operation, **params):
        return self.post("job", operation=operation, **params)

    def test_dry_run_validates_without_submitting_or_reserving_id(self):
        commands = [{"action": "create_layer"}, {"action": "draw", "params": {"code": "lines"}}]
        with patch.object(self.server, "prepare", side_effect=drawing) as prepare:
            status, plan = self.post("batch", commands=commands, dry_run=True, request_id="proof", **{"async": True})
            prepare.assert_called_once_with({"action": "batch", "params": {"commands": commands}})
            self.assertEqual(status, 200)
            self.assertTrue(plan["dry_run"])
            self.assertEqual((plan["command_count"], plan["step_count"], plan["path_count"]), (2, 3, 2))
            self.assertEqual(self.job("list"), (200, {"jobs": []}))
            self.assertFalse(self.queue.arrived.is_set())
            prepare.side_effect = bridge.CommandError("Bad path")
            self.assertEqual(self.post("draw", dry_run=True)[0], 400)

    def test_invalid_controls_and_queries_never_reach_prepare(self):
        invalid = [{"async": 0}, {"dry_run": "false"}, {"request_id": None},
                   {"request_id": ""}, {"request_id": "x" * 129}, {"request_id": 1}]
        with patch.object(self.server, "prepare") as prepare:
            for params in invalid:
                self.assertEqual(self.post("draw", **params)[0], 400)
            for key, value in (("async", False), ("dry_run", True), ("request_id", "id")):
                child = {"action": "stroke", "params": {key: value}}
                self.assertEqual(self.post("batch", commands=[child])[0], 400)
                self.assertEqual(self.post("undo", **{key: value})[0], 400)
            for value in (-1, 20001, 1.5, True):
                self.assertEqual(self.job("wait", job_id="a", timeout_ms=value)[0], 400)
            self.assertEqual(self.job("status", request_id="id", job_id="a")[0], 400)
            self.assertEqual(self.job("cancel")[0], 400)
            self.assertEqual(self.job("list", job_id="a")[0], 400)
            self.assertEqual(self.job("result", request_id="missing")[0], 404)
            prepare.assert_not_called()
        self.assertFalse(self.queue.arrived.is_set())

    def test_sync_reconnect_and_canonical_replay_share_terminal_image(self):
        self.server.prepare = drawing
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.post, "stroke", request_id="proof", color="blue", size=2)
            self.assertTrue(self.queue.arrived.wait(2))
            status, pending = self.post("stroke", size=2, color="blue", request_id="proof", **{"async": True})
            self.assertEqual((status, pending["state"]), (200, "queued"))
            self.assertEqual(self.post("stroke", request_id="proof", size=3, color="blue")[0], 409)
            self.queue.process_one(lambda *_: {"status": "ok", "_png": "cG5n"})
            status, result = future.result(2)
        self.assertEqual((status, result["state"], result["_png"]), (200, "completed", "cG5n"))
        self.assertEqual(result["job_id"], pending["job_id"])
        self.assertEqual(self.job("result", job_id=pending["job_id"]), (200, result))
        self.assertEqual(self.job("wait", request_id="proof", timeout_ms=0), (200, result))
        self.assertEqual(self.post("stroke", request_id="proof", size=2, color="blue"), (200, result))
        self.assertNotIn("_png", self.job("status", request_id="proof")[1])
        self.assertFalse(self.queue.queue)

    def test_competing_submissions_with_same_id_enqueue_once(self):
        barrier = Barrier(2)

        def prepare(raw):
            barrier.wait(2)
            return drawing(raw)

        self.server.prepare = prepare
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post("draw", request_id="same", **{"async": True}), range(2)))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1]["job_id"], results[1][1]["job_id"])
        self.assertEqual(len(self.queue.queue), 1)

    def test_queued_cancellation_is_terminal_and_context_scoped(self):
        self.server.prepare = drawing
        params = {"async": True, "request_id": "a", "context": "left"}
        self.post("draw", **params)
        self.assertEqual(self.job("list", context="right")[1]["jobs"], [])
        status, cancelled = self.job("cancel", request_id="a")
        self.assertEqual((status, cancelled["state"]), (200, "cancelled"))
        self.assertEqual(self.job("list", context="left")[1]["jobs"], [cancelled])
        self.assertEqual(self.post("draw", **params), (200, cancelled))
        calls = []
        self.queue.process_one(lambda *_: calls.append("ran"))
        self.assertFalse(calls)
        self.assertEqual(self.job("result", request_id="a")[1]["completed_count"], 0)

    def test_running_cancel_waits_for_child_boundary_without_rollback(self):
        self.server.prepare = drawing
        self.post("draw", request_id="a", **{"async": True})
        during = []

        def paint():
            during.append(self.job("cancel", request_id="a")[1])

        steps = Steps(3, paint=paint)
        self.queue.process_one(lambda *_: steps)
        self.assertEqual(during[0]["state"], "running")
        self.assertTrue(during[0]["cancel_requested"])
        result = self.job("result", request_id="a")[1]
        self.assertEqual((result["state"], result["completed_count"]), ("cancelled", 1))
        self.assertFalse(result["retry_safe"])
        self.assertEqual(result["results"], [{"painted": True}])
        self.assertIn("cancelled", result["failing_result"]["error"])
        self.assertFalse(self.queue.process_one(lambda *_: steps))

    def test_cancel_between_ticks_never_starts_next_child(self):
        self.server.prepare = drawing
        _, job = self.post("draw", **{"async": True})
        steps = Steps(3)
        self.queue.process_one(lambda *_: steps)
        self.job("cancel", job_id=job["job_id"])
        self.queue.process_one(lambda *_: steps)
        result = self.job("result", job_id=job["job_id"])[1]
        self.assertEqual((result["state"], result["completed_count"]), ("cancelled", 1))
        self.assertEqual(steps.results, [{"painted": True}])

    def test_wait_does_not_block_progress_queries_or_hide_failure(self):
        self.server.prepare = drawing
        self.post("draw", request_id="a", **{"async": True})
        steps = Steps(3, fail=1)
        self.queue.process_one(lambda *_: steps)
        status, partial = self.job("wait", request_id="a", timeout_ms=0)
        self.assertEqual((status, partial["state"], partial["completed_count"]), (200, "running", 1))
        self.server.wait_slots = BoundedSemaphore(1)
        entered = Event()
        request = self.queue.active
        original = request.snapshot

        def snapshot(**kwargs):
            if kwargs.get("timeout"):
                entered.set()
            return original(**kwargs)

        with patch.object(request, "snapshot", side_effect=snapshot), ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(self.job, "wait", request_id="a", timeout_ms=1500)
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.job("wait", request_id="a", timeout_ms=10)[0], 503)
            self.assertEqual(self.job("status", request_id="a")[1]["completed_count"], 1)
            self.queue.process_one(lambda *_: steps)
            status, result = waiting.result(2)
        self.assertEqual((status, result["state"], result["error"]), (500, "failed", "paint failed"))
        self.assertEqual((result["completed_count"], result["failing_index"]), (1, 1))
        self.assertIsNone(request.command)
        self.assertIsNone(request.batch)

    def test_results_expire_by_budget_count_and_age_not_active_work(self):
        self.server.prepare = drawing
        with patch.object(bridge, "MAX_RESULT_BYTES", 256), patch.object(bridge, "MAX_FINISHED", 1):
            params = {"async": True, "request_id": "old"}
            _, old = self.post("stroke", **params)
            self.queue.process_one(lambda *_: {"_png": "a" * 1024})
            self.assertIn("evicted", self.job("result", request_id="old")[1]["error"])
            self.assertEqual(self.post("stroke", **params)[1]["job_id"], old["job_id"])
            self.assertFalse(self.queue.queue)
            self.post("stroke", request_id="new", **{"async": True})
            self.queue.process_one(lambda *_: {})
            self.assertEqual(self.job("status", request_id="old")[0], 404)
            self.post("stroke", request_id="active", **{"async": True})
            with patch.object(bridge, "JOB_TTL", 0):
                self.assertEqual(self.job("status", request_id="new")[0], 404)
                self.assertEqual(self.job("status", request_id="active")[1]["state"], "queued")

    def test_health_and_info_are_real_http_and_loopback_only(self):
        status, health = self.request("GET", "/health")
        info_status, info = self.request("GET", "/info")

        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual((status, info_status), (200, 200))
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["plugin_dir"], str(SOURCE.parent))
        self.assertEqual(info["plugin_dir"], health["plugin_dir"])
        self.assertEqual(info["version"], health["version"])
        self.assertEqual(info["commands"], ["undo"])

    def test_post_runs_only_when_main_thread_drains_queue(self):
        caller_thread = get_ident()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, "POST", "/", b'{"action":"undo"}')
            self.assertTrue(self.queue.arrived.wait(2))
            self.assertFalse(future.done())

            self.queue.process_one(lambda command, checkpoint: {"status": "ok", "thread": get_ident()})
            status, result = future.result(2)

        self.assertEqual(status, 200)
        self.assertEqual(result["thread"], caller_thread)

    def test_any_origin_is_rejected_before_read_prepare_or_queue(self):
        with patch.object(self.server, "prepare") as prepare:
            for origin in ("https://hostile.example", "null", ""):
                with self.subTest(origin=origin):
                    status, result = self.request("POST", "/", b"", {"Origin": origin, "Content-Length": "100"})

                    self.assertEqual(status, 403)
                    self.assertIn("error", result)
            prepare.assert_not_called()
        self.assertFalse(self.queue.arrived.is_set())

    def test_text_plain_is_rejected_before_read_prepare_or_queue(self):
        with patch.object(self.server, "prepare") as prepare:
            status, result = self.request("POST", "/", b"", {"Content-Type": "text/plain", "Content-Length": "100"})

            self.assertEqual(status, 415)
            self.assertIn("error", result)
            prepare.assert_not_called()
        self.assertFalse(self.queue.arrived.is_set())

    def test_json_with_charset_is_accepted_without_origin(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, "POST", "/", b'{"action":"undo"}', {"Content-Type": "application/json; charset=utf-8"})
            self.assertTrue(self.queue.arrived.wait(2))

            self.queue.process_one(lambda command, checkpoint: {"status": "ok"})
            status, result = future.result(2)

        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "ok")

    def test_invalid_payload_is_rejected_before_queueing(self):
        for body in (b"[]", b"null", b"not json", b'{"action":"exec"}', b'{"action":"undo","params":[]}'):
            with self.subTest(body=body):
                status, result = self.request("POST", "/", body)

                self.assertEqual(status, 400)
                self.assertIn("error", result)
        self.assertFalse(self.queue.arrived.is_set())

    def test_invalid_lengths_and_transfer_encoding(self):
        for length in ("-1", "abc", "0", "9" * 5000, str(2 ** 100)):
            with self.subTest(length=length):
                status, result = self.request("POST", "/", b"", {"Content-Length": length})

                self.assertIn(status, (400, 413))
                self.assertIn("error", result)
        status, _ = self.request("POST", "/", b"", {"Transfer-Encoding": "chunked"})
        self.assertEqual(status, 400)
        self.assertFalse(self.queue.arrived.is_set())

    def test_missing_duplicate_or_nonnative_headers_are_rejected(self):
        cases = (([("Content-Type", "application/json")], 400),
                 ([("Content-Type", "application/json"), ("Content-Length", "1"), ("Content-Length", "1")], 400),
                 ([("Content-Type", "application/json"), ("Content-Type", "text/plain"), ("Content-Length", "1")], 415),
                 ([("Content-Length", "1")], 415))
        for headers, expected in cases:
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
                try:
                    connection.putrequest("POST", "/")
                    for name, value in headers:
                        connection.putheader(name, value)
                    connection.endheaders()
                    response = connection.getresponse()
                    result = json.loads(response.read())

                    self.assertEqual(response.status, expected)
                    self.assertIn("error", result)
                finally:
                    connection.close()
        self.assertFalse(self.queue.arrived.is_set())

    def test_valid_http_body_larger_than_two_mib_is_accepted(self):
        body = b'{"action":"undo"}' + b" " * (2 * 1024 * 1024)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.request, "POST", "/", body)
            arrived = self.queue.arrived.wait(1)
            if arrived:
                self.queue.process_one(lambda command, checkpoint: {"status": "ok"})
            status, result = future.result(2)

        self.assertTrue(arrived)
        self.assertEqual((status, result), (200, {"status": "ok"}))

    def test_closed_queue_returns_service_unavailable(self):
        self.queue.close()

        status, result = self.request("POST", "/", b'{"action":"undo"}')

        self.assertEqual(status, 503)
        self.assertIn("error", result)

    def test_more_than_sixty_requests_are_not_rate_limited(self):
        statuses = [self.request("GET", "/health")[0] for _ in range(65)]

        self.assertEqual(statuses, [200] * 65)

    def test_connection_cap_rejects_without_starting_worker(self):
        for _ in range(bridge.MAX_PENDING):
            self.server.slots.acquire()
        try:
            status, result = self.request("GET", "/health")

            self.assertEqual(status, 503)
            self.assertIn("error", result)
        finally:
            for _ in range(bridge.MAX_PENDING):
                self.server.slots.release()


if __name__ == "__main__":
    unittest.main()
