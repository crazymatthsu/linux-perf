"""MCP endpoint and REST mirror over real HTTP(S), plus the perfmon_* tools.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""

import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from perfmon import server  # noqa: E402
from perfmon.config import Config  # noqa: E402
from perfmon.recorder import Recorder  # noqa: E402

TOKEN = "test-token-0123456789abcdef"


def start(test, extra="", tls=None):
    d = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, d, True)
    logs = os.path.join(d, "logs")
    os.makedirs(logs)
    with open(os.path.join(logs, "app.log"), "w") as f:
        f.write("hello\nERROR something broke\nbye\n")
    with open(os.path.join(d, "ops.token"), "w") as f:
        f.write(TOKEN + "\n")
    os.chmod(os.path.join(d, "ops.token"), 0o600)
    conf = os.path.join(d, "perfmon.conf")
    with open(conf, "w") as f:
        f.write("[perfmon]\ninterval = 0.5\noutput_dir = data\ndocker_cmd = false\n"
                "[target self]\nprocess = unittest\n"
                "[ops]\n%slog_paths = %s\n%s" % ("" if "enabled" in extra else "enabled = yes\n", logs, extra))
        if tls:
            f.write("tls_cert = %s\ntls_key = %s\n" % tls)
    cfg = Config(conf)
    server.Handler.log_message = lambda *a: None
    httpd, is_tls = server.make_server(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def stop():
        httpd.shutdown()
        httpd.server_close()
        server.Handler.ops = server.Handler.mcp = server.Handler.ops_token = None
    test.addCleanup(stop)
    return cfg, httpd.server_address[1], d


class Client(object):
    def __init__(self, port, context=None):
        self.port, self.context = port, context

    def request(self, method, path, body=None, token=TOKEN, headers=None):
        if self.context:
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=30, context=self.context)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            h["Authorization"] = "Bearer " + token
        h.update(headers or {})
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return r.status, parsed, r

    def rpc(self, method, params=None, msg_id=1):
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        return self.request("POST", "/mcp", msg)


class McpProtocolTest(unittest.TestCase):
    def setUp(self):
        self.cfg, port, self.dir = start(self)
        self.c = Client(port)

    def test_initialize_and_version_negotiation(self):
        status, body, r = self.c.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                    "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "application/json")
        res = body["result"]
        self.assertEqual(res["protocolVersion"], "2025-03-26")
        self.assertEqual(res["serverInfo"]["name"], "perfmon")
        self.assertIn("tools", res["capabilities"])
        _, body, _ = self.c.rpc("initialize", {"protocolVersion": "2099-01-01", "capabilities": {}})
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")    # our newest

    def test_notifications_and_batches(self):
        status, body, _ = self.c.request("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, body), (202, None))
        status, body, _ = self.c.request("POST", "/mcp", [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 7, "method": "ping"},
            {"jsonrpc": "2.0", "id": 8, "method": "tools/list"}])
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in body], [7, 8])

    def test_tools_list_and_call(self):
        _, body, _ = self.c.rpc("tools/list")
        names = [t["name"] for t in body["result"]["tools"]]
        for n in ("perfmon_status", "container_logs", "tail_log_file", "grep_log_files", "podman"):
            self.assertIn(n, names)
        for t in body["result"]["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object")
        _, body, _ = self.c.rpc("tools/call", {"name": "grep_log_files", "arguments": {"pattern": "ERROR"}})
        res = body["result"]
        self.assertFalse(res["isError"])
        self.assertIn("app.log:2: ERROR something broke", res["content"][0]["text"])
        _, body, _ = self.c.rpc("tools/call", {"name": "tail_log_file", "arguments": {"path": "/etc/passwd"}})
        self.assertTrue(body["result"]["isError"])                # tool error, not protocol error

    def test_protocol_errors(self):
        _, body, _ = self.c.rpc("tools/call", {"name": "rm_rf", "arguments": {}})
        self.assertEqual(body["error"]["code"], -32602)
        _, body, _ = self.c.rpc("resources/read", {})
        self.assertEqual(body["error"]["code"], -32601)
        status, body, _ = self.c.request("POST", "/mcp", b"{not json")
        self.assertEqual((status, body["error"]["code"]), (400, -32700))
        _, body, _ = self.c.request("POST", "/mcp", {"id": 1, "method": "ping"})
        self.assertEqual(body["error"]["code"], -32600)

    def test_http_methods_and_limits(self):
        self.assertEqual(self.c.request("GET", "/mcp")[0], 405)
        self.assertEqual(self.c.request("DELETE", "/mcp")[0], 405)
        self.assertEqual(self.c.request("POST", "/mcp", b"x" * (server.MAX_BODY + 1))[0], 413)
        self.assertEqual(self.c.request("POST", "/", {})[0], 405)      # dashboard stays read-only

    def test_auth(self):
        status, _, r = self.c.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertEqual(status, 401)
        self.assertIn("Bearer", r.getheader("WWW-Authenticate"))
        self.assertEqual(self.c.request("POST", "/mcp", {}, token="wrong-token-0123456789")[0], 401)
        self.assertEqual(self.c.request("GET", "/api/ops/tools", token=TOKEN[:-1])[0], 401)
        status, _, _ = self.c.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                      headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.c.request("GET", "/", token=None)[0], 200)   # dashboard unaffected


class RestTest(unittest.TestCase):
    def setUp(self):
        self.cfg, port, self.dir = start(self)
        self.c = Client(port)

    def test_rest_mirror(self):
        status, body, _ = self.c.request("GET", "/api/ops/tools")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(body["tools"]), 14)
        status, body, _ = self.c.request("POST", "/api/ops/tools/tail_log_file", {"path": "app.log", "lines": 1})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["lines"], ["bye"])
        status, body, _ = self.c.request("POST", "/api/ops/tools/tail_log_file", {"path": "../../etc/passwd"})
        self.assertEqual(status, 400)
        self.assertIn("outside", body["error"])
        self.assertEqual(self.c.request("POST", "/api/ops/tools/nope", {})[0], 404)
        self.assertEqual(self.c.request("POST", "/api/ops/tools/tail_log_file", [1, 2])[0], 400)
        self.assertEqual(self.c.request("GET", "/api/ops/tools/tail_log_file")[0], 405)


class DisabledTest(unittest.TestCase):
    def test_disabled_by_default_and_needs_token(self):
        cfg, port, d = start(self, "enabled = no\n")
        self.assertEqual(Client(port).request("POST", "/mcp", {})[0], 404)
        os.remove(os.path.join(d, "ops.token"))
        conf = os.path.join(d, "perfmon.conf")
        with open(conf) as f:
            text = f.read()
        with open(conf, "w") as f:
            f.write(text.replace("enabled = no\n", "enabled = yes\n"))
        with self.assertRaises(SystemExit):
            server.setup_ops(Config(os.path.join(d, "perfmon.conf")))
        with open(os.path.join(d, "ops.token"), "w") as f:
            f.write("short\n")
        with self.assertRaises(SystemExit):
            server.setup_ops(Config(os.path.join(d, "perfmon.conf")))
        server.Handler.ops = server.Handler.mcp = server.Handler.ops_token = None


@unittest.skipUnless(shutil.which("openssl"), "needs openssl to make a test certificate")
class TlsTest(unittest.TestCase):
    def test_https(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        cert, key = os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")
        try:
            subprocess.check_call(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                                   "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                                   "-keyout", key, "-out", cert], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            self.skipTest("openssl too old for -addext (needs 1.1.1+)")
        cfg, port, _ = start(self, tls=(cert, key))
        ctx = ssl.create_default_context(cafile=cert)
        status, body, _ = Client(port, ctx).rpc("ping")
        self.assertEqual((status, body["result"]), (200, {}))
        with self.assertRaises(ssl.SSLError):           # an untrusting client is refused
            Client(port, ssl.create_default_context()).rpc("ping")


class MetricsToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_metrics_tools(self):
        cfg, port, d = start(self)
        c = Client(port)
        call = lambda name, args=None: c.rpc("tools/call", {"name": name, "arguments": args or {}})[1]["result"]  # noqa: E731
        rec = Recorder(cfg, name="load-test")
        t = threading.Thread(target=rec.run, kwargs={"duration": 3})
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and not rec.samples:
            time.sleep(0.1)
        res = call("perfmon_mark", {"text": "deployed v2"})       # while the recording is live
        self.assertFalse(res["isError"], res["content"][0]["text"])
        t.join()
        res = call("perfmon_mark", {"text": "too late"})
        self.assertTrue(res["isError"])
        self.assertIn("no recording is running", res["content"][0]["text"])
        res = call("perfmon_runs")
        self.assertIn("load-test", res["content"][0]["text"])
        res = call("perfmon_status")
        self.assertFalse(res["isError"])
        self.assertIn("host: cpu", res["content"][0]["text"])
        res = call("perfmon_summary", {"run": "load-test"})
        self.assertIn("Host CPU", res["content"][0]["text"])
        run = os.path.realpath(os.path.join(cfg.output_dir, "latest"))
        with open(os.path.join(run, "markers.csv")) as f:
            self.assertIn("deployed v2", f.read())
        res = call("perfmon_status", {"run": "no-such-run"})
        self.assertTrue(res["isError"])


if __name__ == "__main__":
    unittest.main()
