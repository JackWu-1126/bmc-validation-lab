"""IPMI、Redfish、Journal 用戶端的單元測試。不開 QEMU、不連外網（只用 127.0.0.1 假伺服器或注入的假物件）。"""
import base64
import http.client
import http.server
import io
import json
import os
import socket
import ssl
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone

from bmclab import clients
from bmclab.clients import (
    CommandRecorder, IpmiClient, RedfishClient, RedfishJournalReader, build_opener, parse_cursor,
)
from bmclab.redact import Redactor
from bmclab.types import (
    Ipmi, JournalMark, JournalReader, JournalRotated, ReadError, Redfish, State, TransportError,
)
from tests.fakes import make_journal_id

PW = 'pw&<"Qq7-ZzSecret'
SAMPLE_HEX = "ff ff 03 00 02 de 7e b2 6a 00 20 04 12 01 6f 02 00 00 00 00"


def make_recorder():
    records = []
    return CommandRecorder(Redactor(), records.append), records


# ---------------------------------------------------------------- IPMI

class FakeRunner:
    """假的 subprocess runner。handler(argv, env) 回傳 (rc, out, err) 或丟例外。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, cmd, env, timeout):
        self.calls.append((cmd, env, timeout))
        return self.handler(cmd, env)


def raw_id(cmd):
    i = cmd.index("raw")
    return int(cmd[i + 5], 16) | (int(cmd[i + 6], 16) << 8)


def sel_bytes(next_id, rec_id, ts=1790082782, sensor=(0x12, 1, 0x6f), data=(2, 0, 0), extra=()):
    b = [next_id & 0xff, next_id >> 8, rec_id & 0xff, rec_id >> 8, 2]
    b += list(ts.to_bytes(4, "little")) + [0, 0x20, 4, *sensor, *data, *extra]
    return b


def fmt_hex(b, wrap=16):
    toks = [f"{x:02x}" for x in b]
    return " " + "\n ".join(" ".join(toks[i:i + wrap]) for i in range(0, len(toks), wrap)) + "\n"


CB = (1, "", "Unable to send RAW command (channel=0x0 netfn=0xa lun=0x0 cmd=0x43 rsp=0xcb): "
              "Requested sensor, data, or record not found\n")
CONNECT_FAIL = (1, "", "Error: Unable to establish IPMI v2 / RMCP+ session\n")


class IpmiBase(unittest.TestCase):
    def client(self, handler, password=PW):
        rec, records = make_recorder()
        runner = FakeRunner(handler)
        c = IpmiClient("admin", password, rec, runner=runner)
        return c, runner, records, rec


class IpmiBasicTest(IpmiBase):
    def test_implements_protocol(self):
        c, *_ = self.client(lambda cmd, env: (0, "", ""))
        self.assertIsInstance(c, Ipmi)

    def test_command_line_and_password_only_in_env(self):
        c, runner, records, rec = self.client(lambda cmd, env: (0, "Chassis Power is on\n", ""))
        rec.set_test("t1")
        self.assertEqual(c.power_status(3.0), State.On)
        cmd, env, timeout = runner.calls[0]
        self.assertEqual(cmd[:14], ["ipmitool", "-I", "lanplus", "-H", "127.0.0.1", "-p", "2623", "-U", "admin",
                                    "-E", "-C", "17", "-N", "2"])
        self.assertEqual(cmd[cmd.index("-R") + 1], "1")
        self.assertEqual(timeout, 3.0)
        self.assertEqual(env["IPMI_PASSWORD"], PW)
        self.assertFalse([a for a in cmd if PW in a])
        self.assertNotIn("-v", cmd)
        self.assertEqual(records[0].channel, "ipmi")
        self.assertEqual(records[0].test, "t1")
        self.assertNotIn("IPMI_PASSWORD", records[0].request)

    def test_ambient_ipmi_password_env_is_overridden(self):
        os.environ["IPMI_PASSWORD"] = "ambient-secret"
        try:
            c, runner, *_ = self.client(lambda cmd, env: (0, "Chassis Power is off\n", ""))
            self.assertEqual(c.power_status(1), State.Off)
            self.assertEqual(runner.calls[0][1]["IPMI_PASSWORD"], PW)
        finally:
            del os.environ["IPMI_PASSWORD"]

    def test_records_are_redacted_at_creation(self):
        c, runner, records, rec = self.client(lambda cmd, env: (0, f"echo {PW}\nChassis Power is on", ""))
        c.power_status(1)
        for r in records:
            self.assertNotIn(PW, r.request + r.response)
            self.assertIn("***", r.response)

    def test_host_is_localhost_only(self):
        c, runner, *_ = self.client(lambda cmd, env: (0, "Chassis Power is on", ""))
        c.power_status(1)
        cmd = runner.calls[0][0]
        self.assertEqual(cmd[cmd.index("-H") + 1], "127.0.0.1")

    def test_power_status_errors(self):
        c, *_ = self.client(lambda cmd, env: (0, "garbage", ""))
        with self.assertRaises(ReadError):
            c.power_status(1)
        c, *_ = self.client(lambda cmd, env: CONNECT_FAIL)
        with self.assertRaises(TransportError):
            c.power_status(1)

    def test_timeout_is_transport_error_and_recorded(self):
        def boom(cmd, env):
            raise TransportError("ipmitool 逾時")
        c, runner, records, _ = self.client(boom)
        with self.assertRaises(TransportError):
            c.power_status(1)
        self.assertEqual(len(records), 1)
        self.assertIn("逾時", records[0].response)

    def test_default_runner_missing_binary(self):
        with self.assertRaises(TransportError):
            clients._default_runner(["/nonexistent/ipmitool-xyz"], dict(os.environ), 1)

    def test_power_ops_not_retried(self):
        for op in ("on", "off", "soft", "reset", "cycle"):
            def boom(cmd, env):
                raise TransportError("逾時")
            c, runner, *_ = self.client(boom)
            with self.assertRaises(TransportError):
                c.chassis(op)
            self.assertEqual(len(runner.calls), 1, op)
            self.assertEqual(runner.calls[0][0][-3:], ["chassis", "power", op])
        c, runner, *_ = self.client(lambda cmd, env: CONNECT_FAIL)
        with self.assertRaises(TransportError):
            c.chassis("reset")
        self.assertEqual(len(runner.calls), 1)

    def test_power_ops_sent_once_on_success_and_on_rejection(self):
        for reply in ((0, "Chassis Power Control: Up/On
", ""),
                      (1, "", "Unable to send RAW command (rsp=0xd5): not supported
")):
            c, runner, *_ = self.client(lambda cmd, env, reply=reply: reply)
            c.chassis("cycle")
            self.assertEqual(len(runner.calls), 1)

    def test_chassis_rejected_by_bmc_returns_text_not_transport_error(self):
        msg = "Unable to send RAW command (rsp=0xd5): Command not supported in present state\n"
        c, *_ = self.client(lambda cmd, env: (1, "", msg))
        self.assertIn("rsp=0xd5", c.chassis("on"))
        c, *_ = self.client(lambda cmd, env: (1, "", "Insufficient privilege level\n"))
        self.assertIn("Insufficient privilege", c.chassis("off"))

    def test_chassis_bad_op(self):
        c, *_ = self.client(lambda cmd, env: (0, "", ""))
        with self.assertRaises(ValueError):
            c.chassis("rm -rf")

    def test_mc_info_and_cold_reset(self):
        c, runner, *_ = self.client(lambda cmd, env: (0, "Device ID : 32\n", ""))
        self.assertIn("Device ID", c.mc_info())
        c.cold_reset()
        self.assertEqual(runner.calls[1][0][-3:], ["mc", "reset", "cold"])
        c, *_ = self.client(lambda cmd, env: CONNECT_FAIL)
        with self.assertRaises(TransportError):
            c.cold_reset()


class TryPasswordTest(IpmiBase):
    def test_rakp_invalid_is_rejected_false(self):
        wrong = 'wrong&<"pw'
        c, runner, records, _ = self.client(
            lambda cmd, env: (1, "", "RAKP 2 HMAC is invalid\nError: Unable to establish IPMI v2 / RMCP+ session\n"))
        self.assertIs(c.try_password(wrong), False)
        cmd, env, _ = runner.calls[0]
        self.assertIn("-v", cmd)
        self.assertEqual(env["IPMI_PASSWORD"], wrong)
        self.assertFalse([a for a in cmd if wrong in a])
        self.assertEqual(len(runner.calls), 1)  # 錯誤密碼只試 1 次
        self.assertNotIn(wrong, records[0].response + records[0].request)

    def test_accepted_true(self):
        c, *_ = self.client(lambda cmd, env: (0, "Chassis Power is on\n", ""))
        self.assertIs(c.try_password("good"), True)

    def test_cannot_connect_is_not_rejection(self):
        c, runner, *_ = self.client(lambda cmd, env: CONNECT_FAIL)
        with self.assertRaises(TransportError):
            c.try_password("whatever")
        self.assertEqual(len(runner.calls), 1)

    def test_timeout_is_transport_error(self):
        def boom(cmd, env):
            raise TransportError("逾時")
        c, *_ = self.client(boom)
        with self.assertRaises(TransportError):
            c.try_password("x")


class SelTest(IpmiBase):
    def sel_handler(self, table, calls=None):
        """table: {請求編號: 位元組 list 或 CB}"""
        def h(cmd, env):
            rid = raw_id(cmd)
            if calls is not None:
                calls.append(rid)
            v = table[rid]
            if v is CB:
                return CB
            return 0, fmt_hex(v), ""
        return h

    def test_known_bytes_parse(self):
        raw = [int(x, 16) for x in SAMPLE_HEX.split()]
        c, runner, *_ = self.client(self.sel_handler({0: raw}))
        entries = c.sel_entries()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e.record_id, e.timestamp, e.sensor_type, e.sensor_num, e.event_type, e.data),
                         (3, 1790082782, 0x12, 0x01, 0x6f, bytes([2, 0, 0])))
        cmd = runner.calls[0][0]
        self.assertEqual(cmd[cmd.index("raw"):], ["raw", "0x0a", "0x43", "0", "0", "0x00", "0x00", "0", "0xff"])

    def test_known_bytes_wrapped_lines_and_18_bytes(self):
        raw = [int(x, 16) for x in SAMPLE_HEX.split()]
        c, *_ = self.client(lambda cmd, env: (0, fmt_hex(raw, wrap=16), ""))  # 16 + 4 兩行
        self.assertEqual(c.sel_entries()[0].record_id, 3)
        c, *_ = self.client(lambda cmd, env: (0, fmt_hex(raw[:18], wrap=7), ""))  # 剛好 18 位元組
        self.assertEqual(c.sel_entries()[0].timestamp, 1790082782)

    def test_walks_next_ids_in_order(self):
        calls = []
        table = {0: sel_bytes(0x0102, 1), 0x0102: sel_bytes(0x0007, 0x0102), 7: sel_bytes(0xffff, 7)}
        c, *_ = self.client(self.sel_handler(table, calls))
        self.assertEqual([e.record_id for e in c.sel_entries()], [1, 0x0102, 7])
        self.assertEqual(calls, [0, 0x0102, 7])

    def test_empty_list_cb_on_first(self):
        c, runner, *_ = self.client(lambda cmd, env: CB)
        self.assertEqual(c.sel_entries(), [])
        self.assertEqual(len(runner.calls), 1)

    def test_cb_midway_reread_then_ok(self):
        state = {"n": 0}

        def h(cmd, env):
            rid = raw_id(cmd)
            if rid == 0:
                state["n"] += 1
                return 0, fmt_hex(sel_bytes(2, 1)), ""
            if state["n"] == 1:
                return CB
            return 0, fmt_hex(sel_bytes(0xffff, 2)), ""
        c, *_ = self.client(h)
        self.assertEqual([e.record_id for e in c.sel_entries()], [1, 2])
        self.assertEqual(state["n"], 2)

    def test_cb_midway_three_times_is_read_error(self):
        state = {"n": 0}

        def h(cmd, env):
            if raw_id(cmd) == 0:
                state["n"] += 1
                return 0, fmt_hex(sel_bytes(2, 1)), ""
            return CB
        c, *_ = self.client(h)
        with self.assertRaises(ReadError):
            c.sel_entries()
        self.assertEqual(state["n"], 3)

    def test_duplicate_id_is_read_error(self):
        table = {0: sel_bytes(2, 1), 2: sel_bytes(3, 2), 3: sel_bytes(2, 2)}
        c, runner, *_ = self.client(self.sel_handler(table))
        with self.assertRaises(ReadError):
            c.sel_entries()
        self.assertLess(len(runner.calls), 10)

    def test_more_than_1000_is_read_error(self):
        def h(cmd, env):
            rid = raw_id(cmd)
            return 0, fmt_hex(sel_bytes(rid + 1, rid + 1 if rid else 1)), ""
        c, runner, *_ = self.client(h)
        with self.assertRaises(ReadError):
            c.sel_entries()
        self.assertEqual(len(runner.calls), 1001)

    def test_exactly_1000_ok(self):
        def h(cmd, env):
            rid = raw_id(cmd)
            rec = rid if rid else 1
            nxt = 0xffff if rec == 1000 else rec + 1
            return 0, fmt_hex(sel_bytes(nxt, rec)), ""
        c, *_ = self.client(h)
        self.assertEqual(len(c.sel_entries()), 1000)

    def test_short_response(self):
        c, *_ = self.client(lambda cmd, env: (0, fmt_hex(sel_bytes(0xffff, 1)[:17]), ""))
        with self.assertRaises(ReadError):
            c.sel_entries()

    def test_non_hex_response(self):
        c, *_ = self.client(lambda cmd, env: (0, "hello world", ""))
        with self.assertRaises(ReadError):
            c.sel_entries()

    def test_other_rsp_code_is_read_error(self):
        c, *_ = self.client(lambda cmd, env: (1, "", "Unable to send RAW command (rsp=0xc1): Invalid command\n"))
        with self.assertRaises(ReadError):
            c.sel_entries()

    def test_connect_failure_is_transport_error(self):
        c, *_ = self.client(lambda cmd, env: CONNECT_FAIL)
        with self.assertRaises(TransportError):
            c.sel_entries()

    def test_sel_last_id(self):
        c, runner, *_ = self.client(self.sel_handler({0xffff: sel_bytes(0xffff, 0x0abc)}))
        self.assertEqual(c.sel_last_id(), 0x0abc)
        cmd = runner.calls[0][0]
        self.assertEqual(cmd[cmd.index("raw"):], ["raw", "0x0a", "0x43", "0", "0", "0xff", "0xff", "0", "0xff"])

    def test_sel_last_id_empty_is_none(self):
        c, *_ = self.client(lambda cmd, env: CB)
        self.assertIsNone(c.sel_last_id())

    def test_sel_last_id_short_response(self):
        c, *_ = self.client(lambda cmd, env: (0, "ff ff 01", ""))
        with self.assertRaises(ReadError):
            c.sel_last_id()


# ---------------------------------------------------------------- Redfish

class FakeResp:
    def __init__(self, status, body=b"", read_exc=None):
        self.status = status
        self._body = body
        self._exc = read_exc

    def read(self):
        if self._exc:
            raise self._exc
        return self._body

    def close(self):
        pass


class FakeHttpError(urllib.error.HTTPError):
    def __init__(self, code, body=b"", read_exc=None):
        super().__init__("https://127.0.0.1:2443/x", code, "err", {}, io.BytesIO(b""))
        self._body, self._exc = body, read_exc

    def read(self, *a):
        if self._exc:
            raise self._exc
        return self._body


class FakeOpener:
    def __init__(self, action):
        self.action = action
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        if isinstance(self.action, BaseException):
            raise self.action
        return self.action


class RedfishTest(unittest.TestCase):
    def client(self, action, password=PW):
        rec, records = make_recorder()
        op = FakeOpener(action)
        return RedfishClient(2443, "admin", password, rec, opener=op), op, records, rec

    def test_implements_protocol(self):
        c, *_ = self.client(FakeResp(200, b"{}"))
        self.assertIsInstance(c, Redfish)

    def test_url_fixed_to_localhost_and_json_returned(self):
        c, op, records, rec = self.client(FakeResp(200, b'{"a": 1}'))
        rec.set_test("tt")
        self.assertEqual(c.get("/redfish/v1/", 8), (200, {"a": 1}))
        req, timeout = op.requests[0]
        self.assertEqual(req.full_url, "https://127.0.0.1:2443/redfish/v1/")
        self.assertEqual(timeout, 8)
        self.assertEqual(records[0].request, "GET /redfish/v1/")
        self.assertEqual(records[0].channel, "redfish")
        self.assertEqual(records[0].test, "tt")

    def test_authorization_sent_but_never_recorded(self):
        c, op, records, _ = self.client(FakeResp(200, b"{}"))
        c.get("/redfish/v1/", 8)
        req = op.requests[0][0]
        token = base64.b64encode(f"admin:{PW}".encode()).decode()
        self.assertEqual(req.get_header("Authorization"), f"Basic {token}")
        for r in records:
            blob = f"{r.request}{r.response}"
            self.assertNotIn(token, blob)
            self.assertNotIn("Authorization", blob)
            self.assertNotIn(PW, blob)

    def test_explicit_auth_overrides_and_is_redacted(self):
        c, op, records, _ = self.client(FakeResp(401, b'{"error": "bad"}'))
        wrong = 'wr&<"ong'
        self.assertEqual(c.get("/redfish/v1/", 8, auth=("u", wrong))[0], 401)
        token = base64.b64encode(f"u:{wrong}".encode()).decode()
        self.assertEqual(op.requests[0][0].get_header("Authorization"), f"Basic {token}")
        self.assertNotIn(token, records[0].request + records[0].response)

    def test_post_body_password_masked_in_record(self):
        c, op, records, _ = self.client(FakeResp(201, b'{"Password": "x"}'))
        body = {"UserName": "ro", "Password": PW, "RoleId": "ReadOnly"}
        c.post("/redfish/v1/AccountService/Accounts", body, 20)
        req = op.requests[0][0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), body)
        self.assertNotIn(PW, records[0].request + records[0].response)
        self.assertIn('"Password": "***"', records[0].request)

    def test_http_errors_return_code_and_json(self):
        for code in (400, 401, 403, 404, 500, 503):
            c, *_ = self.client(FakeHttpError(code, b'{"error": {"code": "x"}}'))
            self.assertEqual(c.get("/x", 8), (code, {"error": {"code": "x"}}))

    def test_error_status_with_non_json_or_empty_body(self):
        c, *_ = self.client(FakeHttpError(502, b"<html>bad gateway</html>"))
        self.assertEqual(c.get("/x", 8), (502, None))
        c, *_ = self.client(FakeHttpError(401, b""))
        self.assertEqual(c.get("/x", 8), (401, None))

    def test_2xx_non_json_is_read_error_empty_is_none(self):
        c, *_ = self.client(FakeResp(200, b"<html>not json</html>"))
        with self.assertRaises(ReadError):
            c.get("/x", 8)
        c, *_ = self.client(FakeResp(204, b""))
        self.assertEqual(c.post("/x", {}, 8), (204, None))

    def test_truncated_midway(self):
        exc = http.client.IncompleteRead(b'{"a"', 100)
        c, *_ = self.client(FakeResp(200, read_exc=exc))
        with self.assertRaises(ReadError):
            c.get("/x", 8)
        c, *_ = self.client(FakeResp(200, read_exc=ConnectionResetError("reset")))
        with self.assertRaises(ReadError):
            c.get("/x", 8)
        c, *_ = self.client(FakeHttpError(500, read_exc=exc))
        self.assertEqual(c.get("/x", 8), (500, None))

    def test_connection_failures_are_transport_errors(self):
        for exc in (urllib.error.URLError("refused"), TimeoutError("t"), socket.timeout("t"),
                    ConnectionRefusedError(), http.client.RemoteDisconnected("closed"),
                    http.client.BadStatusLine("x")):
            c, op, records, _ = self.client(exc)
            with self.assertRaises(TransportError):
                c.get("/x", 8)
            self.assertEqual(len(records), 1)

    def test_bad_paths_rejected_without_request(self):
        c, op, *_ = self.client(FakeResp(200, b"{}"))
        for p in ("http://evil.example/x", "//evil.example/x", "redfish/v1", "/a\r\nHost: x", "/a b"):
            with self.assertRaises(ValueError):
                c.get(p, 8)
        self.assertEqual(op.requests, [])

    def test_long_response_truncated_after_redaction(self):
        c, op, records, _ = self.client(FakeResp(200, json.dumps({"x": "a" * 5000, "pw": PW}).encode()))
        c.get("/x", 8)
        self.assertLess(len(records[0].response), 2100)
        self.assertNotIn(PW, records[0].response)


class _Handler(http.server.BaseHTTPRequestHandler):
    hits = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits.append(self.path)
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", self.server.target)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/json404":
            body = b'{"error": "nope"}'
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/cut":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"a": ')
            self.wfile.flush()
            self.close_connection = True
        else:
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def start_server(hits):
    handler = type("H", (_Handler,), {"hits": hits})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True).start()
    return srv


class RealOpenerTest(unittest.TestCase):
    """真的 opener 打 127.0.0.1 的假伺服器（把 base 換成 http 只為了不需要憑證）。"""

    def setUp(self):
        self.hits_a, self.hits_b = [], []
        self.a, self.b = start_server(self.hits_a), start_server(self.hits_b)
        for s in (self.a, self.b):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.a.target = f"http://127.0.0.1:{self.b.server_address[1]}/target"
        rec, self.records = make_recorder()
        self.c = RedfishClient(self.a.server_address[1], "admin", PW, rec)
        self.c.base = f"http://127.0.0.1:{self.a.server_address[1]}"

    def test_redirect_not_followed(self):
        self.assertEqual(self.c.get("/redir", 5), (302, None))
        self.assertEqual(self.hits_b, [])

    def test_json_error_and_ok(self):
        self.assertEqual(self.c.get("/json404", 5), (404, {"error": "nope"}))
        self.assertEqual(self.c.get("/ok", 5), (200, {"ok": True}))

    def test_cut_connection_midway_is_read_error(self):
        with self.assertRaises(ReadError):
            self.c.get("/cut", 5)

    def test_connection_refused(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.c.base = f"http://127.0.0.1:{port}"
        with self.assertRaises(TransportError):
            self.c.get("/x", 2)

    def test_proxy_environment_ignored(self):
        old = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY")}
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        try:
            c = RedfishClient(self.a.server_address[1], "a", "b", make_recorder()[0])
            c.base = f"http://127.0.0.1:{self.a.server_address[1]}"
            self.assertEqual(c.get("/ok", 5), (200, {"ok": True}))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_opener_configuration(self):
        op = build_opener()
        proxy = [h for h in op.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertTrue(all(h.proxies == {} for h in proxy))  # 空的 ProxyHandler 不會被登記，預設的（讀環境變數）也被取代
        https = [h for h in op.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        ctx = https[0]._context
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)
        redirect = [h for h in op.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirect), 1)
        self.assertIsNone(redirect[0].redirect_request(None, None, 302, "", {}, "http://x/"))

    def test_cert_verification_only_disabled_in_our_opener(self):
        self.assertEqual(ssl.create_default_context().verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(ssl._create_default_https_context().verify_mode, ssl.CERT_REQUIRED)


# ---------------------------------------------------------------- Journal

def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class FakeJournalServer:
    """假的 Redfish Journal。解析 $skip／$top，支援 nextLink，頁大小上限可調。"""

    def __init__(self, page_max=1000, next_link=True):
        self.members = []
        self.page_max = page_max
        self.next_link = next_link
        self.paths = []
        self.override = None
        self.seq = 0

    def add(self, n=1, boot="b0", message=None, ts=1000.0, bad_id=False):
        for _ in range(n):
            self.seq += 1
            eid = "!!notbase64!!" if bad_id else make_journal_id(self.seq, boot)
            self.members.append({"Id": eid, "Created": iso(ts + self.seq),
                                 "Message": message or f"msg{self.seq}"})

    def rotate(self, drop):
        del self.members[:drop]

    def get(self, path, timeout, auth=None):
        self.paths.append((path, timeout))
        if self.override:
            r = self.override(path)
            if r is not None:
                return r
        base, _, q = path.partition("?")
        assert base == clients.JOURNAL_URI
        params = dict(kv.split("=") for kv in q.split("&")) if q else {}
        skip, top = int(params.get("$skip", 0)), min(int(params.get("$top", self.page_max)), self.page_max)
        chunk = self.members[skip:skip + top]
        body = {"Members": chunk, "Members@odata.count": len(self.members)}
        if self.next_link and skip + top < len(self.members):
            body["Members@odata.nextLink"] = f"{base}?$skip={skip + top}&$top={top}"
        return 200, body


class Wrap:
    """包住 get 的小工具，用來改回應。"""

    def __init__(self, fn):
        self.get = fn


def reader(server, **kw):
    return RedfishJournalReader(server, **kw)


def msgs(entries):
    return [e.message for e in entries]


class JournalTest(unittest.TestCase):
    def test_implements_protocol(self):
        self.assertIsInstance(reader(FakeJournalServer()), JournalReader)

    def test_mark_empty(self):
        self.assertEqual(reader(FakeJournalServer()).mark(), JournalMark(-1, "", "", -1))

    def test_mark_last_entry(self):
        s = FakeJournalServer()
        s.add(5)
        self.assertEqual(reader(s).mark(), JournalMark(4, s.members[-1]["Id"], "b0", 5))

    def test_read_since_only_new(self):
        s = FakeJournalServer()
        s.add(5)
        r = reader(s)
        m = r.mark()
        self.assertEqual(r.read_since(m), [])
        s.add(3)
        got = r.read_since(m)
        self.assertEqual(msgs(got), ["msg6", "msg7", "msg8"])
        self.assertEqual(got[0].created, 1006.0)

    def test_only_reads_from_mark_position(self):
        s = FakeJournalServer()
        s.add(50)
        r = reader(s)
        m = r.mark()
        s.add(2)
        s.paths.clear()
        r.read_since(m)
        self.assertEqual(len(s.paths), 1)
        self.assertIn("$skip=49", s.paths[0][0])

    def test_before_includes_mark_and_n_entries(self):
        s = FakeJournalServer()
        s.add(10)
        r = reader(s)
        m = r.mark()
        s.add(2)
        self.assertEqual(msgs(r.read_since(m, before=1)), ["msg10", "msg11", "msg12"])
        self.assertEqual(msgs(r.read_since(m, before=4)),
                         ["msg7", "msg8", "msg9", "msg10", "msg11", "msg12"])
        self.assertEqual(len(r.read_since(m, before=100)), 12)

    def test_empty_baseline_everything_new(self):
        s = FakeJournalServer()
        r = reader(s)
        m = r.mark()
        s.add(3)
        self.assertEqual(len(r.read_since(m)), 3)

    def test_paging_with_next_link(self):
        s = FakeJournalServer(page_max=4)
        s.add(3)
        r = reader(s, page_size=4)
        m = r.mark()
        s.add(10)
        self.assertEqual(msgs(r.read_since(m)), [f"msg{i}" for i in range(4, 14)])
        self.assertGreater(len(s.paths), 3)

    def test_paging_without_next_link(self):
        s = FakeJournalServer(page_max=4, next_link=False)
        s.add(3)
        r = reader(s, page_size=4)
        m = r.mark()
        s.add(10)
        self.assertEqual(len(r.read_since(m)), 10)

    def test_next_link_absolute_url_uses_path_only(self):
        s = FakeJournalServer(page_max=2)
        s.add(1)
        r = reader(s, page_size=2)
        m = r.mark()
        s.add(5)

        def get(path, timeout, auth=None):
            code, body = s.get(path, timeout)
            if "Members@odata.nextLink" in body:
                body["Members@odata.nextLink"] = "https://evil.example:1" + body["Members@odata.nextLink"]
            return code, body
        r.redfish = Wrap(get)
        self.assertEqual(len(r.read_since(m)), 5)
        self.assertTrue(all(p.startswith("/redfish/") for p, _ in s.paths))

    def test_next_link_loop_is_read_error(self):
        s = FakeJournalServer()
        s.add(2)
        r = reader(s)
        m = r.mark()
        s.override = lambda p: (200, {"Members": [dict(s.members[-1])], "Members@odata.count": 99,
                                      "Members@odata.nextLink": p})
        with self.assertRaises(ReadError):
            r.read_since(m)

    def test_over_1000_entries_multi_page(self):
        s = FakeJournalServer()
        s.add(10)
        r = reader(s)
        m = r.mark()
        s.add(2500)
        self.assertEqual(len(r.read_since(m)), 2500)

    def test_rotation_shifts_position_falls_back_to_tail(self):
        s = FakeJournalServer()
        s.add(1500)
        r = reader(s)
        m = r.mark()
        s.add(5)
        s.rotate(300)  # 標記那筆還在，但位置往前移了 300
        self.assertEqual(msgs(r.read_since(m)), [f"msg{i}" for i in range(1501, 1506)])

    def test_rotation_with_before_in_tail_fallback(self):
        s = FakeJournalServer()
        s.add(1500)
        r = reader(s)
        m = r.mark()
        s.add(2)
        s.rotate(100)
        self.assertEqual(msgs(r.read_since(m, before=3)),
                         ["msg1498", "msg1499", "msg1500", "msg1501", "msg1502"])

    def test_mark_rotated_out_raises(self):
        s = FakeJournalServer()
        s.add(20)
        r = reader(s)
        m = r.mark()
        s.add(5)
        s.rotate(22)  # 連標記都沒了
        with self.assertRaises(JournalRotated):
            r.read_since(m)
        self.assertTrue(issubclass(JournalRotated, ReadError))

    def test_journal_replaced_entirely_raises(self):
        s = FakeJournalServer()
        s.add(20)
        r = reader(s)
        m = r.mark()
        s.rotate(20)
        s.add(30, boot="b1")
        with self.assertRaises(JournalRotated):
            r.read_since(m)

    def test_anchor_http_400_treated_as_rotated_position(self):
        s = FakeJournalServer()
        s.add(20)
        r = reader(s)
        m = r.mark()
        s.rotate(5)
        s.add(2)

        def get(path, timeout, auth=None):
            if "$skip=19" in path:
                return 400, {"error": "out of range"}
            return s.get(path, timeout)
        r.redfish = Wrap(get)
        self.assertEqual(msgs(r.read_since(m)), ["msg21", "msg22"])

    def test_other_boot_and_lower_seq_filtered(self):
        s = FakeJournalServer()
        s.add(5)
        r = reader(s)
        m = r.mark()
        s.add(2)                # seq 6, 7：本次開機
        s.add(2, boot="b1")     # 重開機後的紀錄，不算
        s.seq = 2
        s.add(1, message="old-seq")  # 流水號比基準小，不算
        s.seq = 9
        s.add(1)                # seq 10
        self.assertEqual(msgs(r.read_since(m)), ["msg6", "msg7", "msg10"])

    def test_before_entries_not_filtered_by_seq(self):
        s = FakeJournalServer()
        s.add(5)
        r = reader(s)
        m = r.mark()
        self.assertEqual(msgs(r.read_since(m, before=3)), ["msg3", "msg4", "msg5"])

    def test_bad_id_in_new_entries_is_read_error(self):
        s = FakeJournalServer()
        s.add(3)
        r = reader(s)
        m = r.mark()
        s.add(1, bad_id=True)
        with self.assertRaises(ReadError):
            r.read_since(m)

    def test_bad_id_of_mark_entry_is_read_error(self):
        s = FakeJournalServer()
        s.add(2, bad_id=True)
        with self.assertRaises(ReadError):
            reader(s).mark()

    def test_parse_cursor(self):
        self.assertEqual(parse_cursor(make_journal_id(0x1f, "abc123")), ("abc123", 31))
        urlsafe = base64.urlsafe_b64encode(b"s=a;i=ff;b=dd;m=0").decode()
        self.assertEqual(parse_cursor(urlsafe), ("dd", 255))
        for bad in ("", "!!", base64.b64encode(b"s=a;m=0").decode(), base64.b64encode(b"\xff\xfe").decode()):
            with self.assertRaises(ReadError):
                parse_cursor(bad)

    def test_http_error_and_bad_body_are_read_errors(self):
        s = FakeJournalServer()
        s.add(2)
        r = reader(s)
        for resp in ((500, {"error": 1}), (401, None), (200, {"Members": "x", "Members@odata.count": 1}),
                     (200, {"Members": []}), (200, {"Members": [{"Id": "x"}], "Members@odata.count": 1})):
            s.override = lambda p, resp=resp: resp
            with self.assertRaises(ReadError):
                r.mark()

    def test_bad_created_is_read_error(self):
        s = FakeJournalServer()
        s.add(2)
        s.members[1]["Created"] = "yesterday-ish"
        with self.assertRaises(ReadError):
            reader(s).mark()

    def test_created_parsed_with_offsets_and_z(self):
        s = FakeJournalServer()
        s.add(1)
        r = reader(s)
        m = JournalMark(-1, "", "", -1)
        s.members[0]["Created"] = "2026-12-10T08:00:00Z"
        a = r.read_since(m)[0].created
        s.members[0]["Created"] = "2026-12-10T16:00:00+08:00"
        self.assertEqual(r.read_since(m)[0].created, a)
        s.members[0]["Created"] = "2026-12-10T08:00:00"  # 沒有時區算 UTC
        self.assertEqual(r.read_since(m)[0].created, a)

    def test_transport_error_propagates(self):
        def dead(path, timeout, auth=None):
            raise TransportError("down")
        with self.assertRaises(TransportError):
            reader(Wrap(dead)).mark()

    def test_uses_journal_uri_and_20s_timeout(self):
        s = FakeJournalServer()
        s.add(3)
        r = reader(s)
        r.mark()
        r.read_since(JournalMark(-1, "", "", -1))
        self.assertTrue(all(t == 20.0 for _, t in s.paths))
        self.assertTrue(all(p.startswith("/redfish/v1/Managers/bmc/LogServices/Journal/Entries?")
                            for p, _ in s.paths))

    def test_journal_reads_go_through_recorder_as_redfish(self):
        rec, records = make_recorder()
        s = FakeJournalServer()
        s.add(1)

        class Fixed(RedfishClient):
            pass
        c = RedfishClient(2443, "u", "p", rec, opener=FakeOpener(FakeResp(
            200, json.dumps({"Members": [], "Members@odata.count": 0}).encode())))
        self.assertEqual(reader(c).mark(), JournalMark(-1, "", "", -1))
        self.assertEqual(records[0].channel, "redfish")


class RecorderTest(unittest.TestCase):
    def test_set_test_and_no_sink(self):
        rec = CommandRecorder(Redactor())
        rec.record("ipmi", "x", "y", 1.0, 0.1)  # sink 是 None 不報錯
        out = []
        rec = CommandRecorder(Redactor(), out.append)
        rec.record("redfish", "GET /", "200 {}", 1.0, 0.1)
        rec.set_test("abc")
        rec.record("redfish", "GET /", "200 {}", 2.0, 0.1)
        self.assertEqual([r.test for r in out], ["", "abc"])


if __name__ == "__main__":
    unittest.main()
