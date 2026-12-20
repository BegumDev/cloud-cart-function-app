import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class FakeHttpResponse:
    def __init__(self, body, status_code=200, mimetype=None):
        self.body = body
        self.status_code = status_code
        self.mimetype = mimetype


class FakeFunctionApp:
    def __init__(self, http_auth_level=None):
        self.http_auth_level = http_auth_level

    def route(self, *args, **kwargs):
        return lambda fn: fn

    def timer_trigger(self, *args, **kwargs):
        return lambda fn: fn


fake_azure = types.ModuleType("azure")
fake_func = types.ModuleType("azure.functions")
fake_func.AuthLevel = types.SimpleNamespace(FUNCTION="FUNCTION")
fake_func.HttpRequest = object
fake_func.TimerRequest = object
fake_func.HttpResponse = FakeHttpResponse
fake_func.FunctionApp = FakeFunctionApp
fake_azure.functions = fake_func

fake_pyodbc = types.ModuleType("pyodbc")
fake_pyodbc.connect = lambda *a, **kw: None

sys.modules.setdefault("azure", fake_azure)
sys.modules.setdefault("azure.functions", fake_func)
sys.modules.setdefault("pyodbc", fake_pyodbc)

import function_app  # noqa: E402


class FakeRequest:
    def __init__(self, body=None, raises=False):
        self._body = body
        self._raises = raises

    def get_json(self):
        if self._raises:
            raise ValueError("bad json")
        return self._body


class FakeCursor:
    def __init__(self, fetchone_results=None, fetchall_result=None, rowcount=1):
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_result = list(fetchall_result or [])
        self.rowcount = rowcount
        self.executed = []

    def execute(self, sql, params=()):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._fetchone_results.pop(0) if self._fetchone_results else None

    def fetchall(self):
        return self._fetchall_result


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class FunctionAppTests(unittest.TestCase):
    def test_tracking_number_format(self):
        for _ in range(100):
            tn = function_app.generate_tracking_number()
            self.assertRegex(tn, r"^RM-[1-9]\d{8}-GB$")

    def test_invalid_json_and_body_type_return_400(self):
        resp = function_app.process_order(FakeRequest(raises=True))
        self.assertEqual(resp.status_code, 400)
        resp = function_app.process_order(FakeRequest(["not", "a", "dict"]))
        self.assertEqual(resp.status_code, 400)

    def test_invalid_order_ref_and_action_return_400(self):
        for bad_ref in ("", None, "CC; DROP TABLE Orders", "ab"):
            resp = function_app.process_order(FakeRequest({"order_ref": bad_ref, "action": "init"}))
            self.assertEqual(resp.status_code, 400)
        for bad_action in ("delete", None, 123):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": bad_action}))
            self.assertEqual(resp.status_code, 400)

    def test_init_missing_order_returns_404_and_closes(self):
        conn = FakeConnection(FakeCursor(fetchone_results=[None]))
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "init"}))
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(conn.closed)

    def test_init_sets_tracking_number_for_new_order(self):
        conn = FakeConnection(FakeCursor(fetchone_results=[(None, 1, "Order Confirmed")], rowcount=1))
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "init"}))
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["stage"], 2)
        self.assertRegex(data["tracking_number"], r"^RM-[1-9]\d{8}-GB$")
        self.assertTrue(conn.committed)
        self.assertTrue(conn.closed)

    def test_init_is_idempotent_when_already_initialized(self):
        cur = FakeCursor(fetchone_results=[("RM-123456789-GB", 4, "Out for Delivery with Courier")])
        conn = FakeConnection(cur)
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "init"}))
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["tracking_number"], "RM-123456789-GB")
        self.assertEqual(data["stage"], 4)
        self.assertTrue(data["already_initialized"])
        self.assertFalse(any("UPDATE Orders" in sql for sql, _ in cur.executed))
        self.assertTrue(conn.closed)

    def test_init_race_condition_returns_existing(self):
        cur = FakeCursor(
            fetchone_results=[
                (None, 1, "Order Confirmed"),
                ("RM-999999999-GB", 2, "Picked & Packed at UK Warehouse"),
            ],
            rowcount=0,
        )
        conn = FakeConnection(cur)
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "init"}))
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["tracking_number"], "RM-999999999-GB")
        self.assertTrue(data["already_initialized"])
        self.assertTrue(conn.rolled_back)
        self.assertTrue(conn.closed)

    def test_advance_progresses_stage(self):
        cur = FakeCursor(fetchone_results=[(2, "Picked & Packed at UK Warehouse", "Cardiff")])
        conn = FakeConnection(cur)
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "advance"}))
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["stage"], 3)
        self.assertTrue(data["ok"])
        self.assertTrue(conn.committed)
        self.assertTrue(conn.closed)

    def test_advance_at_stage_5_does_not_rewrite_db(self):
        cur = FakeCursor(fetchone_results=[(5, "Delivered - Signed by Recipient", "Cardiff")])
        conn = FakeConnection(cur)
        with patch.object(function_app, "get_db_connection", return_value=conn):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "advance"}))
        data = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["stage"], 5)
        self.assertFalse(any("UPDATE Orders" in sql for sql, _ in cur.executed))
        self.assertTrue(conn.closed)

    def test_db_error_returns_generic_500_without_leak(self):
        with (
            patch.object(function_app, "get_db_connection", side_effect=RuntimeError("PWD=supersecret")),
            patch.object(function_app.logging, "exception") as mock_log,
        ):
            resp = function_app.process_order(FakeRequest({"order_ref": "CC-A1B2C3-26", "action": "advance"}))
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(json.loads(resp.body), {"error": "Internal server error"})
        self.assertNotIn("supersecret", resp.body)
        mock_log.assert_called_once()

    def test_auto_progress_updates_active_and_closes(self):
        cur = FakeCursor(fetchall_result=[("CC-111111-26", None), ("CC-222222-26", 3)])
        conn = FakeConnection(cur)
        with patch.object(function_app, "get_db_connection", return_value=conn):
            function_app.auto_progress_deliveries(None)
        updates = [(sql, p) for sql, p in cur.executed if "UPDATE Orders" in sql]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0][1][0], 2)
        self.assertEqual(updates[1][1][0], 4)
        self.assertTrue(conn.committed)
        self.assertTrue(conn.closed)

    def test_security_invariants_in_source(self):
        src = (ROOT / "function_app.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r"\bimport\s+random\b")
        self.assertNotIn("random.randint", src)
        self.assertIn("secrets.randbelow", src)
        self.assertIn("AuthLevel.FUNCTION", src)
        self.assertIn("Encrypt=yes;TrustServerCertificate=no", src)
        self.assertNotIn("str(exc)", src)


if __name__ == "__main__":
    unittest.main()
