"""Web dashboard (read-only) plus the optional, token-protected ops API.

The browser asks for each CSV from a byte offset, so live updates only move
the new rows; the dashboard never writes to disk or runs commands. When
[ops] is enabled the same server also answers:

    POST /mcp                     MCP (streamable HTTP) for Claude Code
    GET  /api/ops/tools           REST: list the tools
    POST /api/ops/tools/<name>    REST: call a tool with a JSON object body

Both need "Authorization: Bearer <token>"; see perfmon/ops.py for the rules.
"""

import base64
import gzip
import hmac
import json
import os
import re
import socket
import socketserver
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .recorder import FILES

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
STATIC = {"app.js": "application/javascript", "chart.js": "application/javascript",
          "style.css": "text/css"}
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_CHUNK = 8 * 1024 * 1024


def run_is_live(run_dir, meta):
    if meta.get("ended"):
        return False
    newest = 0
    for f in ("host.csv", "processes.csv", "containers.csv"):
        try:
            newest = max(newest, os.path.getmtime(os.path.join(run_dir, f)))
        except OSError:
            pass
    return time.time() - newest < max(15.0, 5 * float(meta.get("interval") or 1))


def read_meta(run_dir):
    with open(os.path.join(run_dir, "meta.json")) as f:
        meta = json.load(f)
    meta["live"] = run_is_live(run_dir, meta)
    return meta


def list_runs(base):
    out = []
    if not os.path.isdir(base):
        return out
    for d in os.listdir(base):
        path = os.path.join(base, d)
        if d == "latest" or not RUN_ID.match(d) or os.path.islink(path):
            continue
        try:
            m = read_meta(path)
        except (OSError, ValueError):
            continue
        out.append({"id": d, "name": m.get("name", d), "started": m.get("started"),
                    "ended": m.get("ended"), "live": m["live"], "host": m.get("host"),
                    "interval": m.get("interval")})
    out.sort(key=lambda r: r["started"] or 0, reverse=True)
    return out


class _Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # failed TLS handshakes, scanners and dropped connections: not worth a traceback
        import sys as _sys
        if isinstance(_sys.exc_info()[1], (ssl.SSLError, ConnectionError, socket.timeout, OSError)):
            return
        HTTPServer.handle_error(self, request, client_address)


MAX_BODY = 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "perfmon"
    sys_version = ""
    timeout = 300            # idle socket timeout: a stalled client cannot hold a thread forever
    data_dir = None
    auth = None
    ops = None               # perfmon.ops.Ops when [ops] is enabled
    mcp = None
    ops_token = None

    def setup(self):
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(30)
            self.request.do_handshake()   # in this thread, not in the accept loop
        BaseHTTPRequestHandler.setup(self)

    def log_message(self, fmt, *args):
        if args and str(args[1])[:1] in ("4", "5"):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        if len(body) > 4096 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 5)
            headers = dict(headers or {}, **{"Content-Encoding": "gzip"})
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authorized(self):
        if not self.auth:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                given = ""
            if hmac.compare_digest(given, self.auth):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="perfmon"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        if _is_ops(path):
            return self._ops("POST", path)
        self._send(405, "method not allowed", headers={"Allow": "GET, HEAD"})

    def do_DELETE(self):
        path = unquote(urlparse(self.path).path)
        if _is_ops(path):
            return self._ops("DELETE", path)
        self._send(405, "method not allowed", headers={"Allow": "GET, HEAD"})

    def do_GET(self):
        url = urlparse(self.path)
        path = unquote(url.path)
        if _is_ops(path):
            return self._ops("GET", path)
        if not self._authorized():
            return
        query = parse_qs(url.query)
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(WEB, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                name = path[len("/static/"):]
                if name in STATIC:
                    with open(os.path.join(WEB, name), "rb") as f:
                        return self._send(200, f.read(), STATIC[name] + "; charset=utf-8")
            if path == "/api/runs":
                return self._json(list_runs(self.data_dir))
            m = re.match(r"^/api/runs/([^/]+)/([a-z]+)\.(json|csv|html)$", path)
            if m and RUN_ID.match(m.group(1)):
                run_dir = os.path.join(self.data_dir, m.group(1))
                if os.path.isdir(run_dir):
                    return self._run_file(run_dir, m.group(2), m.group(3), query)
            return self._send(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200, headers=None):
        self._send(code, json.dumps(obj), "application/json", headers)

    # ------------------------------------------------------------------ ops API
    def _ops(self, method, path):
        try:
            if self.ops is None:
                return self._send(404, "not found (the ops API is disabled: [ops] enabled = no)")
            if self.headers.get("Origin"):
                return self._json({"error": "browser requests are not accepted"}, 403)
            given = self.headers.get("Authorization", "")
            if not (given.startswith("Bearer ") and
                    hmac.compare_digest(given[7:].strip().encode(), self.ops_token.encode())):
                return self._json({"error": "missing or wrong bearer token"}, 401,
                                  {"WWW-Authenticate": 'Bearer realm="perfmon"'})
            client = self.client_address[0]
            if path == "/mcp":
                if method != "POST":
                    return self._send(405, "this MCP endpoint only takes POST", headers={"Allow": "POST"})
                body = self._body()
                if body is None:
                    return
                status, obj = self.mcp.handle_body(body, client)
                if obj is None:
                    return self._send(202, b"")
                return self._json(obj, status)
            if path in ("/api/ops/tools", "/api/ops/tools/"):
                if method != "GET":
                    return self._send(405, "use GET", headers={"Allow": "GET"})
                return self._json({"tools": [t.spec() for t in self.ops.tools.values()]})
            m = re.match(r"^/api/ops/tools/([a-z_]+)$", path)
            if m:
                if method != "POST":
                    return self._send(405, "use POST with a JSON object body", headers={"Allow": "POST"})
                if m.group(1) not in self.ops.tools:
                    return self._json({"ok": False, "error": "unknown tool: %s" % m.group(1)}, 404)
                body = self._body()
                if body is None:
                    return
                try:
                    args = json.loads(body.decode("utf-8")) if body.strip() else {}
                except (ValueError, UnicodeDecodeError):
                    return self._json({"ok": False, "error": "body must be a JSON object"}, 400)
                if not isinstance(args, dict):
                    return self._json({"ok": False, "error": "body must be a JSON object"}, 400)
                text, data, is_error = self.ops.call(m.group(1), args, client=client, transport="rest")
                if is_error:
                    return self._json({"ok": False, "error": text[len("error: "):] if text.startswith("error: ")
                                       else text}, 400)
                return self._json({"ok": True, "text": text, "data": data})
            return self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            self._send(411, "Content-Length required")
            return None
        if length > MAX_BODY:
            # Read (and drop) what the client is still sending, so it gets the 413
            # instead of a broken pipe; past 16 MB just hang up.
            left = min(length, 16 * MAX_BODY)
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
            self.close_connection = True
            self._send(413, "request body too large (max %d bytes)" % MAX_BODY, headers={"Connection": "close"})
            return None
        return self.rfile.read(length)

    def _run_file(self, run_dir, name, ext, query):
        if ext == "json" and name == "meta":
            return self._json(read_meta(run_dir))
        if ext == "html" and name == "report":
            from .report import build_report_html
            html = build_report_html(run_dir)
            return self._send(200, html, "text/html; charset=utf-8", {
                "Content-Disposition": 'attachment; filename="%s_report.html"' % os.path.basename(run_dir)})
        if ext != "csv" or name not in FILES:
            return self._send(404, "not found")
        path = os.path.join(run_dir, name + ".csv")
        if not os.path.exists(path):
            return self._send(404, "no %s.csv in this run" % name)
        size = os.path.getsize(path)
        if "offset" not in query:   # plain download of the whole file
            with open(path, "rb") as f:
                return self._send(200, f.read(), "text/csv; charset=utf-8", {
                    "Content-Disposition": 'attachment; filename="%s_%s.csv"' % (os.path.basename(run_dir), name)})
        try:
            offset = max(0, int(query["offset"][0]))
        except ValueError:
            offset = 0
        if offset > size:   # file replaced: start over
            offset = 0
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(MAX_CHUNK)
        cut = chunk.rfind(b"\n") + 1   # only complete lines
        chunk = chunk[:cut]
        self._send(200, chunk, "text/csv; charset=utf-8",
                   {"X-Next-Offset": str(offset + len(chunk)), "X-File-Size": str(size)})


def _addresses():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))   # no packet is sent; picks the outbound interface
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


def _is_ops(path):
    return path == "/mcp" or path == "/api/ops" or path.startswith("/api/ops/")


def setup_ops(cfg):
    """Configure the ops API on Handler; returns the token, or None when disabled."""
    Handler.ops = Handler.mcp = Handler.ops_token = None
    if not cfg.ops.enabled:
        return None
    token = cfg.ops.token()
    if not token or len(token) < 16:
        raise SystemExit("[ops] is enabled but no token (of 16+ characters) is set. Create one with:\n"
                         "    ./perfmon.sh ops-token\n"
                         "(it is written to %s; or set $PERFMON_OPS_TOKEN)" % cfg.ops.token_file)
    if not os.environ.get("PERFMON_OPS_TOKEN") and cfg.ops.token_file and \
            os.stat(cfg.ops.token_file).st_mode & 0o077:
        print("  warning: %s is readable by other users; run: chmod 600 %s"
              % (cfg.ops.token_file, cfg.ops.token_file))
    from .mcp import McpEndpoint
    from .ops import Ops
    Handler.ops = Ops(cfg)
    Handler.mcp = McpEndpoint(Handler.ops)
    Handler.ops_token = token
    return token


def make_server(cfg, bind, port, auth=None):
    Handler.data_dir = cfg.output_dir
    Handler.auth = auth
    setup_ops(cfg)
    httpd = _Server((bind, port), Handler)
    tls = bool(cfg.ops.tls_cert and cfg.ops.tls_key)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfg.ops.tls_cert, cfg.ops.tls_key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
    return httpd, tls


def serve(cfg, bind="0.0.0.0", port=8080, auth=None):
    httpd, tls = make_server(cfg, bind, port, auth)
    scheme = "https" if tls else "http"
    host = socket.gethostname()
    print("perfmon dashboard serving %s" % cfg.output_dir)
    if bind in ("0.0.0.0", ""):
        print("  open from your desktop:  %s://%s:%d/" % (scheme, host, port))
        for ip in _addresses():
            print("                           %s://%s:%d/" % (scheme, ip, port))
    else:
        print("  listening on %s://%s:%d/" % (scheme, bind, port))
    print("  blocked by a firewall? tunnel it:  ssh -L %d:localhost:%d <user>@%s  then open %s://localhost:%d/"
          % (port, port, host, scheme, port))
    if auth:
        print("  basic auth enabled (user: %s)" % auth.split(":", 1)[0])
    if Handler.ops is not None:
        print("  ops API enabled: MCP at %s://%s:%d/mcp, REST at /api/ops/tools (bearer token required)"
              % (scheme, host, port))
        print("  connect Claude Code:  ./perfmon.sh ops-info")
        if not tls:
            print("  note: plain HTTP - use an SSH tunnel or set [ops] tls_cert/tls_key on untrusted networks")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
