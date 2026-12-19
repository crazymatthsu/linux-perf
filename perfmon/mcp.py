"""Model Context Protocol (MCP) endpoint over "streamable HTTP".

Stateless JSON-RPC 2.0: each POST /mcp carries one message (or a batch, as
older clients send) and gets a single application/json answer. No session
ids and no server-initiated stream, which the spec allows, so a perfmon
restart never strands a connected client.

    claude mcp add --transport http perfmon http://HOST:8080/mcp \\
        --header "Authorization: Bearer <token>"
"""

import json

from .ops import ToolError, server_info  # noqa: F401  (ToolError re-exported for callers)

SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "perfmon runs on a Linux load-test host. Use perfmon_status / perfmon_summary for CPU, memory, JVM "
    "and disk metrics; list_containers, container_logs, inspect_container, container_stats and "
    "container_top for containers; list_log_files, tail_log_file, read_log_file and grep_log_files for "
    "log files (host folders, or inside a container with `container`). To follow a log, call "
    "read_log_file again with the returned next_offset (wait_seconds makes it wait for new lines), or "
    "container_logs with `since`. `podman` runs allow-listed container CLI subcommands."
)

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603


def _error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


class McpEndpoint(object):
    def __init__(self, ops):
        self.ops = ops

    def handle_body(self, raw, client="?"):
        """Returns (http_status, response_obj_or_None)."""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 400, _error(None, PARSE_ERROR, "parse error: body is not JSON")
        if isinstance(payload, list):
            if not payload:
                return 400, _error(None, INVALID_REQUEST, "empty batch")
            out = [r for r in (self._message(m, client) for m in payload) if r is not None]
            return (200, out) if out else (202, None)
        resp = self._message(payload, client)
        return (200, resp) if resp is not None else (202, None)

    def _message(self, msg, client):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST,
                          "not a JSON-RPC 2.0 message")
        method = msg.get("method")
        if method is None:              # a response to something we never sent
            return None
        if "id" not in msg:             # notification (e.g. notifications/initialized)
            return None
        msg_id = msg["id"]
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return _error(msg_id, INVALID_PARAMS, "params must be an object")
        try:
            if method == "initialize":
                return _result(msg_id, self._initialize(params))
            if method == "ping":
                return _result(msg_id, {})
            if method == "tools/list":
                return _result(msg_id, {"tools": [t.spec() for t in self.ops.tools.values()]})
            if method == "tools/call":
                return self._call(msg_id, params, client)
            if method in ("resources/list", "prompts/list"):
                return _result(msg_id, {method.split("/")[0]: []})
            return _error(msg_id, METHOD_NOT_FOUND, "method not found: %s" % method)
        except Exception as e:  # never let one bad call kill the connection
            return _error(msg_id, INTERNAL, "internal error: %s" % e)

    @staticmethod
    def _initialize(params):
        asked = params.get("protocolVersion")
        version = asked if asked in SUPPORTED else SUPPORTED[0]
        return {"protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": server_info(),
                "instructions": INSTRUCTIONS}

    def _call(self, msg_id, params, client):
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or name not in self.ops.tools:
            return _error(msg_id, INVALID_PARAMS, "unknown tool: %s" % name)
        if not isinstance(args, dict):
            return _error(msg_id, INVALID_PARAMS, "arguments must be an object")
        text, _data, is_error = self.ops.call(name, args, client=client, transport="mcp")
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
