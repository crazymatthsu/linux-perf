"""Remote operations: perfmon metrics, log files, container logs and a
guarded podman/docker proxy.

Every tool takes a dict of arguments and returns (text, data). One registry
backs both the MCP endpoint (/mcp, for Claude Code) and the REST mirror
(/api/ops/...). Safety rules, enforced here and not by the callers:

* files are read only below the configured ops `log_paths` (symlinks are
  resolved first, so a link cannot point outside);
* files inside containers are read with fixed read-only commands (find,
  tail, grep) and only below `container_log_paths`;
* the proxy runs only allow-listed subcommands, never through a shell, with
  a timeout and an output cap; global flags that would re-point the CLI
  (--url, --root, --connection, ...) are refused;
* every call is appended to <output_dir>/ops-audit.log.
"""

import collections
import contextlib
import fnmatch
import gzip
import io
import json
import os
import re
import signal
import subprocess
import threading
import time

from . import __version__

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")
SINCE_RE = re.compile(r"^[0-9A-Za-z:.+-]{1,40}$")
SECRET_ENV_RE = re.compile(r"(PASS|SECRET|TOKEN|KEY|CRED|AUTH)", re.I)

# Global flags of podman/docker that would point the CLI at another
# service, storage or runtime. Refused anywhere in proxied arguments.
GLOBAL_FLAGS = {
    "--url", "--remote", "-r", "--connection", "-c", "--identity", "--ssh",
    "--root", "--runroot", "--storage-driver", "--storage-opt", "--imagestore",
    "--tmpdir", "--volumepath", "--cgroup-manager", "--conmon", "--runtime",
    "--runtime-flag", "--network-cmd-path", "--network-config-dir", "--hooks-dir",
    "--module", "--config", "--events-backend", "--registries-conf", "--host",
    "-H", "--context", "--tls", "--tlscacert", "--tlscert", "--tlskey", "--tlsverify",
}

# Subcommands that take a second word (podman image ls, podman pod stats, ...).
GROUPS = {"image", "pod", "volume", "network", "system", "container", "machine", "secret",
          "manifest", "generate", "kube", "healthcheck", "artifact", "farm", "quadlet"}

# Read-only by default. Not "inspect" / "image inspect": their raw output carries containers'
# environment variables (passwords, tokens) - the inspect_container tool masks those.
DEFAULT_PODMAN_ALLOW = ("ps, logs, stats, top, port, images, image ls, version, info, pod ps, "
                        "pod inspect, pod stats, volume ls, volume inspect, network ls, network inspect, "
                        "system df")


class ToolError(Exception):
    """A problem with the request; reported back to the caller."""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _int(args, key, default, lo, hi):
    v = args.get(key, default)
    if v is None:
        v = default
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ToolError("%s must be an integer" % key)
    return max(lo, min(hi, v))


def _bool(args, key, default=False):
    v = args.get(key, default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _str(args, key, required=False):
    v = args.get(key)
    if v is None or v == "":
        if required:
            raise ToolError("%s is required" % key)
        return None
    if not isinstance(v, str):
        raise ToolError("%s must be a string" % key)
    if "\0" in v or "\n" in v:
        raise ToolError("%s must be a single line" % key)
    return v


def _container_name(args, required=True):
    name = _str(args, "container", required)
    if name is not None and not NAME_RE.match(name):
        raise ToolError("not a valid container name or id: %r" % name)
    return name


def _matcher(args):
    """Line filter from grep/regex/ignore_case arguments, or None."""
    pattern = _str(args, "grep") or _str(args, "pattern")
    if pattern is None:
        return None
    ic = _bool(args, "ignore_case")
    if _bool(args, "regex"):
        try:
            rx = re.compile(pattern, re.I if ic else 0)
        except re.error as e:
            raise ToolError("bad regular expression: %s" % e)
        return lambda line: rx.search(line[:65536]) is not None
    if ic:
        p = pattern.lower()
        return lambda line: p in line.lower()
    return lambda line: pattern in line


def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def _decode(b):
    return b.decode("utf-8", "replace")


def _open_text(path):
    if path.endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def _is_binary(path):
    if path.endswith(".gz"):
        return False
    try:
        with open(path, "rb") as f:
            return b"\0" in f.read(8192)
    except OSError:
        return True


def tail_lines(path, n, match=None, max_scan=64 * 1024 * 1024):
    """Last n lines (optionally only matching ones) without reading the whole file."""
    if path.endswith(".gz"):
        out = collections.deque(maxlen=n)
        with _open_text(path) as f:
            for line in f:
                line = line.rstrip("\n")
                if match is None or match(line):
                    out.append(line)
        return list(out), False
    out = []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        scanned = 0
        rest = b""
        while pos > 0 and len(out) < n and scanned < max_scan:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            chunk = f.read(step) + rest
            scanned += step
            lines = chunk.split(b"\n")
            rest = lines.pop(0)              # may be incomplete: keep for next round
            for raw in reversed(lines):
                line = _decode(raw).rstrip("\r")
                if (match is None and (raw or out)) or (match is not None and match(line)):
                    out.append(line)
                    if len(out) >= n:
                        break
        if pos == 0 and len(out) < n and (rest or out):
            line = _decode(rest).rstrip("\r")
            if match is None or match(line):
                out.append(line)
    out.reverse()
    if match is None and out and out[-1] == "":
        out.pop()
    return out[-n:], scanned >= max_scan


# --------------------------------------------------------------------------
# the tool registry
# --------------------------------------------------------------------------

class Tool(object):
    def __init__(self, name, description, schema, fn, read_only=True, destructive=False):
        self.name, self.description, self.schema, self.fn = name, description, schema, fn
        self.read_only, self.destructive = read_only, destructive

    def spec(self):
        return {"name": self.name, "description": self.description, "inputSchema": self.schema,
                "annotations": {"readOnlyHint": self.read_only, "destructiveHint": self.destructive,
                                "openWorldHint": False}}


def _schema(props, required=()):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


P_CONTAINER = {"type": "string", "description": "container name or id"}
P_GREP = {"type": "string", "description": "only lines containing this text"}
P_REGEX = {"type": "boolean", "description": "treat grep/pattern as a regular expression (Python syntax)"}
P_ICASE = {"type": "boolean", "description": "case-insensitive match"}


class Ops(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.o = cfg.ops
        self.cli = list(self.o.container_cmd or cfg.docker_cmd)
        self.allow = set(self.o.podman_allow) | set(self.o.podman_allow_extra)
        self.sem = threading.BoundedSemaphore(4)
        self._audit_lock = threading.Lock()
        self.tools = collections.OrderedDict()
        self._register()

    # ------------------------------------------------------------ dispatch
    def call(self, name, args, client="?", transport="?"):
        """Returns (text, data, is_error)."""
        t0 = time.time()
        tool = self.tools.get(name)
        if tool is None:
            raise KeyError(name)
        if not isinstance(args, dict):
            args = {}
        unknown = set(args) - set(tool.schema["properties"])
        try:
            if unknown:
                raise ToolError("unknown argument(s): %s" % ", ".join(sorted(unknown)))
            for req in tool.schema["required"]:
                if args.get(req) in (None, "", []):
                    raise ToolError("%s is required" % req)
            text, data = tool.fn(args)
            err = None
        except ToolError as e:
            text, data, err = "error: %s" % e, None, str(e)
        text = self._cap(text)
        self._audit(client, transport, name, args, err, time.time() - t0)
        return text, data, err is not None

    def _cap(self, text):
        cap = self.o.max_output_kb * 1024
        b = text.encode("utf-8", "replace")
        if len(b) <= cap:
            return text
        return _decode(b[:cap]) + "\n[output truncated at %d KB - narrow the request]" % self.o.max_output_kb

    def _audit(self, client, transport, name, args, err, secs):
        entry = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "client": client, "via": transport,
                 "tool": name, "args": json.dumps(args, sort_keys=True)[:500],
                 "ok": err is None, "ms": int(secs * 1000)}
        if err:
            entry["error"] = err[:300]
        try:
            os.makedirs(self.cfg.output_dir, exist_ok=True)
            with self._audit_lock, open(os.path.join(self.cfg.output_dir, "ops-audit.log"), "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def _register(self):
        def add(name, desc, props, fn, required=(), read_only=True, destructive=False):
            self.tools[name] = Tool(name, desc, _schema(props, required), fn, read_only, destructive)

        roots = ", ".join(self.o.log_paths) or "(none configured)"
        croots = ", ".join(self.o.container_log_paths) or "(disabled)"
        cli = " ".join(self.cli)

        add("perfmon_status",
            "Latest perfmon sample of a recording (default: the newest): host CPU/memory, "
            "per-container and per-process CPU/memory, JVM heap/GC and disk space.",
            {"run": {"type": "string", "description": "run id or part of its name; default newest"}},
            self.perfmon_status)
        add("perfmon_runs", "List perfmon recordings (newest first) with start time, duration and live state.",
            {}, self.perfmon_runs)
        add("perfmon_summary",
            "avg / p95 / max CPU, memory, heap, GC and disk growth for a whole recording.",
            {"run": {"type": "string", "description": "run id or part of its name; default newest"}},
            self.perfmon_summary)
        add("perfmon_mark", "Add a marker (e.g. 'ramp to 500 users') to the live recording's charts.",
            {"text": {"type": "string"}}, self.perfmon_mark, required=("text",), read_only=False)

        add("list_containers", "List containers (running and stopped) with state, image and ports, "
            "via `%s ps -a`." % cli,
            {"running_only": {"type": "boolean", "description": "hide stopped containers"}},
            self.list_containers)
        add("container_logs",
            "stdout/stderr of a container (`%s logs`). Use `since` to fetch only new output when "
            "polling, and `grep` to filter." % cli,
            {"container": P_CONTAINER,
             "tail": {"type": "integer", "description": "last N lines (default 200, max 5000)"},
             "since": {"type": "string", "description": "only newer output, e.g. 10m, 2h or 2026-12-19T08:00:00"},
             "grep": P_GREP, "regex": P_REGEX, "ignore_case": P_ICASE,
             "timestamps": {"type": "boolean", "description": "prefix each line with its timestamp"}},
            self.container_logs, required=("container",))
        add("inspect_container",
            "Key facts about a container: state, health, restarts, exit code, OOM kill, image, "
            "command, mounts, ports and limits. Environment variables only on request (secret-looking "
            "values are masked).",
            {"container": P_CONTAINER, "include_env": {"type": "boolean"}},
            self.inspect_container, required=("container",))
        add("container_stats", "Current CPU / memory / network / block I/O per container (`%s stats`)." % cli,
            {"container": {"type": "string", "description": "one container; default all running"}},
            self.container_stats)
        add("container_top", "Processes running inside a container (`%s top`)." % cli,
            {"container": P_CONTAINER}, self.container_top, required=("container",))

        p_path = {"type": "string", "description": "file or folder; host paths must be under %s" % roots}
        p_cont_files = {"type": "string",
                        "description": "read inside this container instead of the host (paths under %s)" % croots}
        add("list_log_files",
            "Find log files (newest first) under the allowed host folders (%s) or, with `container`, "
            "inside a container (%s)." % (roots, croots),
            {"path": p_path, "pattern": {"type": "string", "description": "file name glob, default *"},
             "max_depth": {"type": "integer", "description": "folder depth, default 4"},
             "container": p_cont_files},
            self.list_log_files)
        add("tail_log_file",
            "Last N lines of a log file (like tail -n), optionally only lines matching `grep`. Returns "
            "next_offset: pass it to read_log_file to get only what was written afterwards.",
            {"path": p_path, "lines": {"type": "integer", "description": "default 100, max 5000"},
             "grep": P_GREP, "regex": P_REGEX, "ignore_case": P_ICASE, "container": p_cont_files},
            self.tail_log_file, required=("path",))
        add("read_log_file",
            "Read a host log file from a byte offset (negative = from the end). With wait_seconds it "
            "waits for new lines like tail -f; poll again with the returned next_offset.",
            {"path": p_path, "offset": {"type": "integer"},
             "max_bytes": {"type": "integer", "description": "default 65536, max 1048576"},
             "wait_seconds": {"type": "integer", "description": "0-60: wait for new data at end of file"}},
            self.read_log_file, required=("path",))
        add("grep_log_files",
            "Search log files (also .gz) for a text or regex, with line numbers and optional context. "
            "`path` may be a file or a folder.",
            {"pattern": {"type": "string"}, "path": p_path,
             "glob": {"type": "string", "description": "only files matching this name glob"},
             "regex": P_REGEX, "ignore_case": P_ICASE,
             "context": {"type": "integer", "description": "lines of context, 0-5"},
             "max_matches": {"type": "integer", "description": "default 200, max 2000"},
             "container": p_cont_files},
            self.grep_log_files, required=("pattern",))

        writes = sorted(self.allow - set(x.strip() for x in DEFAULT_PODMAN_ALLOW.split(",")))
        add("podman",
            "Run `%s <subcommand> ...` on the perfmon host. Allowed subcommands: %s. No shell: pass "
            "each argument as its own array item, e.g. [\"ps\", \"-a\"] or [\"logs\", \"--tail\", \"50\", \"amps\"]."
            % (cli, ", ".join(sorted(self.allow))),
            {"args": {"type": "array", "items": {"type": "string"},
                      "description": "subcommand and its arguments"}},
            self.podman, required=("args",), read_only=not writes, destructive=bool(writes))

    # ------------------------------------------------------------ processes
    def _run(self, argv, timeout=None, ok_codes=(0,)):
        """Run argv (no shell) with timeout and output cap; returns (rc, text, truncated)."""
        timeout = timeout or self.o.command_timeout
        cap = self.o.max_output_kb * 1024
        buf = bytearray()
        state = {"truncated": False}
        if not self.sem.acquire(timeout=timeout):
            raise ToolError("too many commands running; try again")
        try:
            try:
                p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                raise ToolError("cannot run %s: %s" % (argv[0], e))

            def reader():
                while True:
                    chunk = p.stdout.read1(65536)
                    if not chunk:
                        break
                    room = cap - len(buf)
                    if room > 0:
                        buf.extend(chunk[:room])
                    if len(chunk) > room:
                        state["truncated"] = True
                        _kill(p)
                        break

            t = threading.Thread(target=reader, daemon=True)
            t.start()
            t.join(timeout)
            timed_out = t.is_alive()
            if timed_out:
                _kill(p)
                t.join(5)
            rc = p.wait()
            p.stdout.close()
        finally:
            self.sem.release()
        text = _decode(bytes(buf))
        if timed_out:
            text += "\n[stopped after %ds timeout]" % timeout
        elif state["truncated"]:
            text += "\n[output truncated at %d KB]" % self.o.max_output_kb
        return rc, text, state["truncated"] or timed_out

    def _cli(self, *args, **kw):
        return self._run(self.cli + list(args), **kw)

    def _cli_json(self, *args):
        rc, out, _ = self._cli(*args)
        if rc != 0:
            raise ToolError(out.strip() or "%s failed (exit %d)" % (" ".join(self.cli), rc))
        out = out.strip()
        if not out:
            return []
        try:
            v = json.loads(out)
            return v if isinstance(v, list) else [v]
        except ValueError:      # docker: one JSON object per line
            items = []
            for line in out.splitlines():
                line = line.strip()
                if line:
                    try:
                        items.append(json.loads(line))
                    except ValueError:
                        raise ToolError("unexpected output: %s" % line[:200])
            return items

    # ------------------------------------------------------------ perfmon
    def _run_dir(self, ref):
        from .cli import resolve_run
        try:
            return resolve_run(self.cfg, ref)
        except SystemExit as e:
            raise ToolError(str(e))

    def perfmon_runs(self, args):
        from .server import list_runs
        runs = list_runs(self.cfg.output_dir)
        lines = ["%-40s %-19s %9s  %s" % ("RUN", "STARTED", "DURATION", "STATE")]
        for r in runs:
            dur = int((r["ended"] or time.time()) - (r["started"] or time.time()))
            lines.append("%-40s %-19s %9s  %s" % (
                r["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["started"] or 0)),
                "%d:%02d:%02d" % (dur // 3600, dur // 60 % 60, dur % 60),
                "LIVE" if r["live"] else "done" if r["ended"] else "stopped"))
        if not runs:
            lines = ["no recordings in %s" % self.cfg.output_dir]
        return "\n".join(lines), {"runs": runs}

    def perfmon_summary(self, args):
        from .report import print_summary, summarize
        run = self._run_dir(_str(args, "run"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary(run)
        return out.getvalue(), summarize(run)

    def perfmon_mark(self, args):
        from .recorder import add_marker
        from .server import read_meta
        text = _str(args, "text", True)
        run = self._run_dir(None)
        if not read_meta(run)["live"]:
            raise ToolError("no recording is running (the newest, %s, has ended); start one on the host with "
                            "./perfmon.sh start NAME" % os.path.basename(run))
        add_marker(run, text[:200])
        return "marker added to %s: %s" % (os.path.basename(run), text[:200]), {"run": os.path.basename(run)}

    def perfmon_status(self, args):
        from .server import read_meta
        run = self._run_dir(_str(args, "run"))
        meta = read_meta(run)
        latest = {name: _latest_rows(os.path.join(run, name + ".csv"))
                  for name in ("host", "containers", "processes", "jvm", "disks")}
        t = None
        for rows in latest.values():
            for r in rows:
                t = max(t or 0, float(r.get("epoch") or 0))
        f = lambda r, k, fmt="%.1f": (fmt % float(r[k])) if r.get(k) not in (None, "") else "-"  # noqa: E731
        lines = ["run %s (%s), sample at %s" % (
            meta["id"], "LIVE" if meta["live"] else "finished" if meta.get("ended") else "stopped",
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-")]
        for r in latest["host"]:
            lines.append("host: cpu %s%%  mem %s / %s MB  load %s" % (
                f(r, "cpu_pct"), f(r, "mem_used_mb", "%.0f"), f(r, "mem_total_mb", "%.0f"), f(r, "load1", "%.2f")))
        if latest["containers"]:
            lines.append("containers (cpu %% of one core, memory MB):")
            for r in sorted(latest["containers"], key=lambda r: r.get("container", "")):
                lines.append("  %-28s cpu %7s  mem %8s  limit %s  throttled %s%%" % (
                    r.get("container"), f(r, "cpu_pct"), f(r, "mem_used_mb", "%.0f"),
                    f(r, "mem_limit_mb", "%.0f"), f(r, "throttled_pct")))
        jvm = {r.get("series"): r for r in latest["jvm"]}
        if latest["processes"]:
            lines.append("processes:")
            for r in sorted(latest["processes"], key=lambda r: r.get("series", "")):
                j = jvm.get(r.get("series"))
                extra = ("  heap %s/%s MB  gc %s%%" % (f(j, "heap_used_mb", "%.0f"), f(j, "heap_max_mb", "%.0f"),
                                                     f(j, "gc_pause_pct"))) if j else ""
                lines.append("  %-40s cpu %7s  rss %8s MB  threads %s%s" % (
                    r.get("series"), f(r, "cpu_pct"), f(r, "rss_mb", "%.0f"), r.get("threads"), extra))
        if latest["disks"]:
            lines.append("disk space:")
            for r in latest["disks"]:
                lines.append("  %-20s on %-12s used %s%%  free %s MB  folder %s MB" % (
                    r.get("path"), r.get("mount"), f(r, "fs_used_pct"), f(r, "fs_avail_mb", "%.0f"),
                    f(r, "dir_size_mb", "%.0f")))
        return "\n".join(lines), {"run": meta["id"], "live": meta["live"], "epoch": t, **latest}

    # ------------------------------------------------------------ containers
    def list_containers(self, args):
        argv = ["ps", "--format", "json"]
        if not _bool(args, "running_only"):
            argv.insert(1, "-a")
        items = self._cli_json(*argv)
        rows = []
        for c in items:
            names = c.get("Names") or c.get("Name") or ""
            name = names[0] if isinstance(names, list) and names else names
            ports = c.get("Ports")
            if isinstance(ports, list):
                ports = ", ".join("%s:%s->%s/%s" % (p.get("host_ip") or "", p.get("host_port"),
                                                    p.get("container_port"), p.get("protocol") or "tcp")
                                  for p in ports if isinstance(p, dict)) or ""
            rows.append({"name": name, "id": (c.get("Id") or c.get("ID") or "")[:12],
                         "image": c.get("Image", ""), "state": c.get("State", ""),
                         "status": c.get("Status", ""), "ports": ports or ""})
        lines = ["%-28s %-10s %-28s %-40s %s" % ("NAME", "STATE", "STATUS", "IMAGE", "PORTS")]
        for r in rows:
            lines.append("%-28s %-10s %-28s %-40s %s" % (r["name"], r["state"], str(r["status"])[:28],
                                                         r["image"][:40], r["ports"]))
        return "\n".join(lines), {"containers": rows}

    def container_logs(self, args):
        name = _container_name(args)
        n = _int(args, "tail", 200, 1, 5000)
        match = _matcher(args)
        argv = ["logs", "--tail", str(min(100000, max(n * 50, 5000)) if match else n)]
        since = _str(args, "since")
        if since:
            if not SINCE_RE.match(since):
                raise ToolError("since must look like 10m, 2h or 2026-12-19T08:00:00")
            argv += ["--since", since]
        if _bool(args, "timestamps"):
            argv.append("--timestamps")
        argv += ["--", name]
        rc, out, _ = self._cli(*argv)
        if rc != 0:
            raise ToolError(out.strip() or "logs failed (exit %d)" % rc)
        lines = out.splitlines()
        if match:
            lines = [l for l in lines if match(l)]
        lines = lines[-n:]
        head = "%d line(s) from %s%s" % (len(lines), name, " matching" if match else "")
        return head + "\n" + "\n".join(lines), {"container": name, "lines": lines}

    def inspect_container(self, args):
        name = _container_name(args)
        items = self._cli_json("inspect", "--", name)
        if not items:
            raise ToolError("no such container: %s" % name)
        c = items[0]
        st = c.get("State") or {}
        conf = c.get("Config") or {}
        hc = c.get("HostConfig") or {}
        health = st.get("Health") or st.get("Healthcheck") or {}
        info = collections.OrderedDict([
            ("name", (c.get("Name") or "").lstrip("/")), ("id", (c.get("Id") or "")[:12]),
            ("image", conf.get("Image") or c.get("ImageName") or c.get("Image")),
            ("status", st.get("Status")), ("running", st.get("Running")),
            ("started_at", st.get("StartedAt")), ("finished_at", st.get("FinishedAt")),
            ("exit_code", st.get("ExitCode")), ("oom_killed", st.get("OOMKilled")),
            ("error", st.get("Error") or None), ("health", health.get("Status")),
            ("restart_count", c.get("RestartCount")),
            ("restart_policy", (hc.get("RestartPolicy") or {}).get("Name")),
            ("entrypoint", conf.get("Entrypoint")), ("command", conf.get("Cmd")),
            ("user", conf.get("User")), ("pid", st.get("Pid")),
            ("memory_limit_mb", round(hc["Memory"] / 1048576.0) if hc.get("Memory") else None),
            ("cpus", hc["NanoCpus"] / 1e9 if hc.get("NanoCpus") else None),
            ("network_mode", hc.get("NetworkMode")),
            ("mounts", ["%s -> %s%s" % (m.get("Source"), m.get("Destination"),
                                        "" if m.get("RW", True) else " (ro)") for m in c.get("Mounts") or []]),
            ("ports", (c.get("NetworkSettings") or {}).get("Ports")),
        ])
        if _bool(args, "include_env"):
            env = []
            for kv in conf.get("Env") or []:
                k, _, v = kv.partition("=")
                env.append("%s=%s" % (k, "***" if SECRET_ENV_RE.search(k) else v))
            info["env"] = env
        text = "\n".join("%s: %s" % (k, json.dumps(v) if isinstance(v, (list, dict)) else v)
                         for k, v in info.items() if v not in (None, [], {}))
        return text, dict(info)

    def container_stats(self, args):
        name = _container_name(args, required=False)
        argv = ["stats", "--no-stream", "--format", "json"] + (["--", name] if name else [])
        items = self._cli_json(*argv)
        rows = []
        for s in items:
            g = lambda *ks: next((s[k] for k in ks if s.get(k) not in (None, "")), "")  # noqa: E731
            rows.append({"name": g("name", "Name"), "cpu": g("cpu_percent", "CPUPerc", "CPU"),
                         "mem": g("mem_usage", "MemUsage"), "mem_pct": g("mem_percent", "MemPerc"),
                         "net": g("net_io", "NetIO"), "block": g("block_io", "BlockIO"),
                         "pids": g("pids", "PIDs")})
        lines = ["%-28s %8s %-24s %7s %-22s %-22s %s" % ("NAME", "CPU", "MEM", "MEM%", "NET I/O", "BLOCK I/O", "PIDS")]
        for r in rows:
            lines.append("%-28s %8s %-24s %7s %-22s %-22s %s" % (r["name"], r["cpu"], r["mem"], r["mem_pct"],
                                                               r["net"], r["block"], r["pids"]))
        return "\n".join(lines), {"stats": rows}

    def container_top(self, args):
        name = _container_name(args)
        rc, out, _ = self._cli("top", name)
        if rc != 0:
            raise ToolError(out.strip() or "top failed (exit %d)" % rc)
        return out, {"container": name, "output": out}

    # ------------------------------------------------------------ host files
    def _roots(self):
        return [os.path.realpath(r) for r in self.o.log_paths]

    def _host_path(self, path, kind="file"):
        roots = self._roots()
        if not roots:
            raise ToolError("no host log folders are configured ([ops] log_paths)")
        if path is None:
            path = roots[0]
        if not os.path.isabs(path):
            path = os.path.join(roots[0], path)
        real = os.path.realpath(path)
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            raise ToolError("%s is outside the allowed log folders (%s)" % (path, ", ".join(self.o.log_paths)))
        if kind == "file" and not os.path.isfile(real):
            raise ToolError("not a file: %s" % path)
        if kind == "dir" and not os.path.isdir(real):
            raise ToolError("not a folder: %s" % path)
        if kind == "any" and not os.path.exists(real):
            raise ToolError("no such file or folder: %s" % path)
        return real

    def _walk(self, top, pattern="*", max_depth=4, limit=2000):
        """Regular files under top (inside the allowed roots), newest first."""
        roots = self._roots()
        if os.path.isfile(top):
            return [top]
        found = []
        base = top.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(top):
            if dirpath.rstrip("/").count("/") - base >= max_depth:
                dirnames[:] = []
            for fn in filenames:
                if not fnmatch.fnmatch(fn, pattern):
                    continue
                p = os.path.join(dirpath, fn)
                real = os.path.realpath(p)
                if not os.path.isfile(real) or not any(real.startswith(r.rstrip("/") + "/") for r in roots):
                    continue
                found.append(p)
                if len(found) >= limit:
                    break
        found.sort(key=lambda p: _mtime(p), reverse=True)
        return found

    # ------------------------------------------------------------ container files
    def _container_path(self, path):
        if not self.o.container_log_paths:
            raise ToolError("reading files inside containers is disabled ([ops] container_log_paths is empty)")
        if path is None:
            path = self.o.container_log_paths[0]
        if not path.startswith("/"):
            raise ToolError("container paths must be absolute")
        norm = os.path.normpath(path)
        if not any(norm == r or norm.startswith(r.rstrip("/") + "/") for r in self.o.container_log_paths):
            raise ToolError("%s is outside the allowed container folders (%s)"
                            % (path, ", ".join(self.o.container_log_paths)))
        return norm

    def _exec(self, name, *cmd, **kw):
        return self._cli("exec", name, *cmd, **kw)

    # ------------------------------------------------------------ file tools
    def list_log_files(self, args):
        pattern = _str(args, "pattern") or "*"
        depth = _int(args, "max_depth", 4, 1, 8)
        cname = _container_name(args, required=False)
        if cname:
            path = self._container_path(_str(args, "path"))
            rc, out, _ = self._exec(cname, "find", path, "-maxdepth", str(depth), "-type", "f", "-name", pattern)
            if rc not in (0, 1) and not out.strip():
                raise ToolError("find failed in %s (exit %d)" % (cname, rc))
            files = sorted(l for l in out.splitlines() if l.startswith("/"))
            return "%d file(s) in %s:%s\n%s" % (len(files), cname, path, "\n".join(files)), \
                {"container": cname, "files": files}
        tops = [self._host_path(_str(args, "path"), "dir")] if _str(args, "path") else \
            [r for r in self._roots() if os.path.isdir(r)]
        files = []
        for top in tops:
            files += self._walk(top, pattern, depth)
        files.sort(key=lambda p: _mtime(p), reverse=True)
        files = files[:1000]
        rows = [{"path": p, "size": _size(p), "modified": _mtime(p)} for p in files]
        lines = ["%10s  %-19s  %s" % ("SIZE", "MODIFIED", "PATH")]
        for r in rows:
            lines.append("%10s  %-19s  %s" % (_human(r["size"]),
                                              time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["modified"])),
                                              r["path"]))
        if not rows:
            lines = ["no files matching %s under %s" % (pattern, ", ".join(tops) or "(no existing log folders)")]
        return "\n".join(lines), {"files": rows}

    def tail_log_file(self, args):
        n = _int(args, "lines", 100, 1, 5000)
        match = _matcher(args)
        cname = _container_name(args, required=False)
        if cname:
            path = self._container_path(_str(args, "path", True))
            scan = min(200000, max(n * 50, 5000)) if match else n
            rc, out, _ = self._exec(cname, "tail", "-n", str(scan), path)
            if rc != 0:
                raise ToolError(out.strip() or "tail failed in %s (exit %d)" % (cname, rc))
            lines = out.splitlines()
            if match:
                lines = [l for l in lines if match(l)]
            lines = lines[-n:]
            return "%s:%s - last %d line(s)%s\n%s" % (cname, path, len(lines), " matching" if match else "",
                                                     "\n".join(lines)), \
                {"container": cname, "path": path, "lines": lines}
        path = self._host_path(_str(args, "path", True))
        size = _size(path)
        lines, partial = tail_lines(path, n, match)
        head = "%s (%s) - last %d line(s)%s%s" % (path, _human(size), len(lines), " matching" if match else "",
                                                 " (searched the last 64 MB only)" if partial else "")
        return "%s\n%s\n[next_offset=%d]" % (head, "\n".join(lines), size), \
            {"path": path, "lines": lines, "next_offset": size, "size": size}

    def read_log_file(self, args):
        path = self._host_path(_str(args, "path", True))
        if path.endswith(".gz"):
            raise ToolError("read_log_file reads plain files; use tail_log_file or grep_log_files for .gz")
        max_bytes = _int(args, "max_bytes", 65536, 1, 1048576)
        wait = _int(args, "wait_seconds", 0, 0, 60)
        offset = _int(args, "offset", 0, -(1 << 62), 1 << 62)
        size = _size(path)
        note = ""
        if offset < 0:
            offset = max(0, size + offset)
        elif offset > size:
            note = "[file is smaller than offset: it was truncated or rotated, reading from the start]\n"
            offset = 0
        deadline = time.time() + wait
        while offset >= size and time.time() < deadline:
            time.sleep(0.5)
            size = _size(path)
            if size < offset:
                note = "[file was truncated or rotated, reading from the start]\n"
                offset = 0
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(max_bytes)
        if len(chunk) == max_bytes and b"\n" in chunk:
            chunk = chunk[:chunk.rfind(b"\n") + 1]        # whole lines only
        nxt = offset + len(chunk)
        text = _decode(chunk)
        status = "no new data" if not chunk else "%d bytes" % len(chunk)
        return "%s%s [%d..%d of %d, %s]\n%s[next_offset=%d]" % (
            note, path, offset, nxt, max(size, nxt), status, text if text.endswith("\n") or not text else text + "\n",
            nxt), {"path": path, "offset": offset, "next_offset": nxt, "size": max(size, nxt), "text": text}

    def grep_log_files(self, args):
        match = _matcher(args)
        ctx = _int(args, "context", 0, 0, 5)
        maxm = _int(args, "max_matches", 200, 1, 2000)
        glob = _str(args, "glob") or "*"
        cname = _container_name(args, required=False)
        pattern = _str(args, "pattern", True)
        if cname:
            path = self._container_path(_str(args, "path"))
            argv = ["grep", "-r", "-n", "-m", str(maxm)]
            argv += ["-i"] if _bool(args, "ignore_case") else []
            argv += ["-E"] if _bool(args, "regex") else ["-F"]
            argv += ["-C", str(ctx)] if ctx else []
            if glob != "*":
                argv += ["--include", glob]        # GNU grep only (not busybox)
            rc, out, _ = self._exec(cname, *(argv + ["--", pattern, path]))
            if rc not in (0, 1):
                raise ToolError(out.strip() or "grep failed in %s (exit %d)" % (cname, rc))
            lines = out.splitlines()
            return ("%d line(s) in %s:%s\n" % (len(lines), cname, path)) + out, \
                {"container": cname, "lines": lines}
        if _str(args, "path"):
            tops = [self._host_path(_str(args, "path"), "any")]
        else:                                   # every configured log folder
            tops = [r for r in self._roots() if os.path.isdir(r)]
            if not tops:
                raise ToolError("none of the log folders exist yet: %s" % ", ".join(self.o.log_paths))
        files = []
        for top in tops:
            files += self._walk(top, glob, 8, 5000)
        deadline = time.time() + 20
        results, scanned, stopped, hits = [], 0, None, 0
        for p in files:
            if hits >= maxm:
                stopped = "max_matches reached"
                break
            if time.time() > deadline:
                stopped = "time limit (20s) reached"
                break
            if _is_binary(p):
                continue
            scanned += 1
            before = collections.deque(maxlen=ctx)
            after = 0
            try:
                with _open_text(p) as f:
                    for no, line in enumerate(f, 1):
                        line = line.rstrip("\n")
                        shown = line if len(line) <= 4000 else line[:4000] + "..."
                        if match(line):
                            for bno, bl in before:
                                results.append({"path": p, "line": bno, "text": bl, "context": True})
                            before.clear()
                            results.append({"path": p, "line": no, "text": shown})
                            hits += 1
                            after = ctx
                            if hits >= maxm:
                                break
                        elif after:
                            results.append({"path": p, "line": no, "text": shown, "context": True})
                            after -= 1
                        else:
                            before.append((no, shown))
                        if no % 5000 == 0 and time.time() > deadline:
                            break
            except (OSError, EOFError) as e:
                results.append({"path": p, "line": 0, "text": "[cannot read: %s]" % e, "context": True})
        lines = ["%s%s%d: %s" % (r["path"], "-" if r.get("context") else ":", r["line"], r["text"]) for r in results]
        head = "%d match(es) for %r in %d file(s)%s" % (hits, pattern, scanned,
                                                        " - stopped: %s" % stopped if stopped else "")
        return head + "\n" + "\n".join(lines), {"matches": results, "files_scanned": scanned, "stopped": stopped}

    # ------------------------------------------------------------ proxy
    def podman(self, args):
        argv = args.get("args")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ToolError("args must be a non-empty array of strings, e.g. [\"ps\", \"-a\"]")
        if any("\0" in a or "\n" in a for a in argv):
            raise ToolError("arguments must be single-line")
        sub1 = argv[0]
        sub2 = "%s %s" % (argv[0], argv[1]) if len(argv) > 1 else None
        if sub1 not in self.allow and sub2 not in self.allow:
            if sub1 in ("inspect", "container") and (sub1 == "inspect" or sub2 == "container inspect"):
                raise ToolError("raw inspect output includes environment secrets, so it is not allowed by "
                                "default: use the inspect_container tool (masks secrets)")
            raise ToolError("subcommand %r is not allowed. Allowed: %s. An administrator can add more with "
                            "[ops] podman_allow_extra." % (sub2 if sub1 in GROUPS and sub2 else sub1,
                                                           ", ".join(sorted(self.allow))))
        for a in argv:
            flag = a.split("=", 1)[0]
            if flag in GLOBAL_FLAGS:
                raise ToolError("global option %s is not allowed through the proxy" % flag)
        argv = list(argv)
        follow = lambda a: (a in ("--follow", "--follow=true") or  # noqa: E731
                            (re.match(r"^-[A-Za-z]+$", a) is not None and "f" in a))
        if (sub1 == "logs" or sub2 in ("container logs", "pod logs")) and any(follow(a) for a in argv):
            raise ToolError("--follow never ends; use container_logs with `since` to poll for new output")
        if sub1 in ("stats", "pod") and "stats" in argv[:2] and "--no-stream" not in argv:
            argv.insert(argv.index("stats") + 1, "--no-stream")
        if sub1 == "events" and not any(a.startswith("--until") or a.startswith("--stream") for a in argv):
            argv.insert(1, "--stream=false")
        rc, out, cut = self._cli(*argv)
        text = "$ %s %s\n%s%s[exit %d]" % (" ".join(self.cli), " ".join(_q(a) for a in argv), out,
                                           "" if out.endswith("\n") or not out else "\n", rc)
        return text, {"argv": self.cli + argv, "exit_code": rc, "output": out, "truncated": cut}


# --------------------------------------------------------------------------

def _q(a):
    return a if re.match(r"^[A-Za-z0-9_@%+=:,./-]+$", a) else "'" + a.replace("'", "'\\''") + "'"


def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        try:
            p.kill()
        except OSError:
            pass


def _size(p):
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


def _mtime(p):
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0


def _latest_rows(path, tail_bytes=262144):
    """Rows of a run CSV that carry the newest timestamp."""
    import csv
    try:
        with open(path, "rb") as f:
            header = f.readline()
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(len(header), size - tail_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    if start > len(header):
        data = data[data.find(b"\n") + 1:]
    rows = list(csv.DictReader(io.StringIO(_decode(header + data))))
    if not rows:
        return []
    newest = max(r.get("epoch") or "" for r in rows)
    return [r for r in rows if r.get("epoch") == newest]


def server_info():
    return {"name": "perfmon", "title": "perfmon (Linux performance + ops)", "version": __version__}
