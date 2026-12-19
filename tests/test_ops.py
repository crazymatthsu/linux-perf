"""Remote ops tools: file access rules, container tools, the podman proxy.

A fake container CLI stands in for podman so these run anywhere.
Run from the repository root:  python3 -m unittest discover -s tests -v
"""

import gzip
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from perfmon import ops as opsmod  # noqa: E402
from perfmon.config import Config  # noqa: E402

FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
sub = args[0] if args else ""
if os.environ.get("FAKE_SLEEP"):
    time.sleep(30)
if sub == "ps":
    print(json.dumps([{"Names": ["amps"], "Id": "a" * 64, "Image": "60east/amps:5", "State": "running",
                       "Status": "Up 2 hours", "Ports": [{"host_ip": "", "host_port": 9007,
                       "container_port": 9007, "protocol": "tcp"}]},
                      {"Names": ["old"], "Id": "b" * 64, "Image": "x", "State": "exited",
                       "Status": "Exited (1)", "Ports": None}]))
elif sub == "logs":
    n = int(args[args.index("--tail") + 1])
    for i in range(1, 501)[-n:]:
        print("line %d %s" % (i, "ERROR boom" if i % 100 == 0 else "ok"))
elif sub == "inspect":
    print(json.dumps([{"Name": "amps", "Id": "a" * 64, "RestartCount": 3,
                       "State": {"Status": "running", "Running": True, "ExitCode": 0, "OOMKilled": False,
                                 "Pid": 42, "Health": {"Status": "healthy"}},
                       "Config": {"Image": "60east/amps:5", "Cmd": ["ampServer", "config.xml"],
                                  "Env": ["PATH=/bin", "DB_PASSWORD=hunter2", "MODE=prod"]},
                       "HostConfig": {"Memory": 536870912, "NanoCpus": 2000000000,
                                      "RestartPolicy": {"Name": "always"}},
                       "Mounts": [{"Source": "/data/amps", "Destination": "/logs", "RW": True}]}]))
elif sub == "stats":   # docker style: one JSON object per line
    print(json.dumps({"Name": "amps", "CPUPerc": "12.5%", "MemUsage": "100MiB / 1GiB", "MemPerc": "9.8%",
                      "NetIO": "1MB / 2MB", "BlockIO": "0B / 0B", "PIDs": "7"}))
elif sub == "top":
    print("PID  COMMAND\n1    ampServer")
elif sub == "exec":
    cmd = args[2:]
    if cmd[0] == "tail":
        for i in range(1, 11):
            print("inside %d %s" % (i, "WARN" if i % 3 == 0 else "INFO"))
    elif cmd[0] == "find":
        print("/var/log/app/a.log\n/var/log/app/b.log")
    elif cmd[0] == "grep":
        print("/var/log/app/a.log:3:WARN disk")
elif sub == "info":
    sys.stdout.write("x" * (3 * 1024 * 1024))
elif sub == "version":
    print("fake 1.0")
else:
    print("unexpected", args)
    sys.exit(3)
'''


def make_env(test, extra_ops=""):
    d = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, d, True)
    cli = os.path.join(d, "fakepodman")
    with open(cli, "w") as f:
        f.write(FAKE_CLI)
    os.chmod(cli, 0o755)
    logs = os.path.join(d, "logs")
    os.makedirs(os.path.join(logs, "app"))
    conf = os.path.join(d, "perfmon.conf")
    with open(conf, "w") as f:
        f.write("[perfmon]\noutput_dir = data\ndocker_cmd = false\n"
                "[ops]\nenabled = yes\nlog_paths = %s\ncontainer_cmd = %s\ncontainer_log_paths = /var/log\n%s"
                % (logs, cli, extra_ops))
    os.environ["FAKE_LOG"] = os.path.join(d, "argv.log")
    test.addCleanup(os.environ.pop, "FAKE_LOG", None)
    cfg = Config(conf)
    return d, logs, opsmod.Ops(cfg)


def argv_log(d):
    path = os.path.join(d, "argv.log")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f]


class FileRulesTest(unittest.TestCase):
    def setUp(self):
        self.d, self.logs, self.ops = make_env(self)
        with open(os.path.join(self.logs, "app", "server.log"), "w") as f:
            f.write("".join("line %d %s\n" % (i, "ERROR x" if i % 10 == 0 else "ok") for i in range(1, 101)))
        secret = os.path.join(self.d, "secret.txt")
        with open(secret, "w") as f:
            f.write("top secret\n")
        os.symlink(secret, os.path.join(self.logs, "link-out.log"))
        os.symlink(os.path.join(self.logs, "app", "server.log"), os.path.join(self.logs, "link-in.log"))

    def call(self, name, **args):
        return self.ops.call(name, args)

    def test_paths_outside_roots_are_refused(self):
        for p in ("/etc/passwd", os.path.join(self.logs, "..", "secret.txt"), "../secret.txt",
                  os.path.join(self.logs, "link-out.log")):
            text, _, err = self.call("tail_log_file", path=p)
            self.assertTrue(err, p)
            self.assertIn("outside the allowed log folders", text)
        text, _, err = self.call("read_log_file", path="link-out.log")
        self.assertTrue(err)
        self.assertNotIn("top secret", text)

    def test_symlink_inside_root_is_fine(self):
        text, data, err = self.call("tail_log_file", path="link-in.log", lines=1)
        self.assertFalse(err)
        self.assertEqual(data["lines"], ["line 100 ERROR x"])

    def test_listing_skips_links_that_leave_the_root(self):
        _, data, err = self.call("list_log_files")
        self.assertFalse(err)
        paths = [r["path"] for r in data["files"]]
        self.assertIn(os.path.join(self.logs, "app", "server.log"), paths)
        self.assertNotIn(os.path.join(self.logs, "link-out.log"), paths)

    def test_grep_does_not_follow_links_out(self):
        _, data, err = self.call("grep_log_files", pattern="secret")
        self.assertFalse(err)
        self.assertEqual(data["matches"], [])

    def test_container_paths_and_names(self):
        for p in ("/etc/shadow", "/var/log/../../etc/shadow", "relative/path"):
            text, _, err = self.call("tail_log_file", container="amps", path=p)
            self.assertTrue(err, p)
        for name in ("amps; id", "$(id)", "a b", "-rf", "../x"):
            text, _, err = self.call("container_logs", container=name)
            self.assertTrue(err, name)
            self.assertIn("not a valid container name", text)
        self.assertEqual(argv_log(self.d), [])       # nothing was executed

    def test_argument_checks(self):
        text, _, err = self.call("tail_log_file")
        self.assertTrue(err)
        self.assertIn("path is required", text)
        text, _, err = self.call("tail_log_file", path="app/server.log", bogus=1)
        self.assertTrue(err)
        self.assertIn("unknown argument", text)
        text, _, err = self.call("grep_log_files", pattern="(", regex=True)
        self.assertTrue(err)
        self.assertIn("bad regular expression", text)


class HostFileToolsTest(unittest.TestCase):
    def setUp(self):
        self.d, self.logs, self.ops = make_env(self)
        self.log = os.path.join(self.logs, "app", "server.log")

    def write(self, text, path=None, mode="w"):
        with open(path or self.log, mode) as f:
            f.write(text)

    def test_tail(self):
        self.write("".join("line %d\n" % i for i in range(1, 50001)))          # multi-chunk file
        _, data, err = self.ops.call("tail_log_file", {"path": self.log, "lines": 3})
        self.assertFalse(err)
        self.assertEqual(data["lines"], ["line 49998", "line 49999", "line 50000"])
        self.assertEqual(data["next_offset"], os.path.getsize(self.log))
        _, data, _ = self.ops.call("tail_log_file", {"path": self.log, "lines": 2, "grep": "line 1000"})
        self.assertEqual(data["lines"], ["line 10008", "line 10009"])   # last two matches, in file order

    def test_tail_edge_cases(self):
        self.write("a\r\nb\r\nc")                          # CRLF, no trailing newline
        _, data, _ = self.ops.call("tail_log_file", {"path": self.log, "lines": 5})
        self.assertEqual(data["lines"], ["a", "b", "c"])
        self.write("")
        _, data, _ = self.ops.call("tail_log_file", {"path": self.log, "lines": 5})
        self.assertEqual(data["lines"], [])
        gz = os.path.join(self.logs, "app", "old.log.gz")
        with gzip.open(gz, "wt") as f:
            f.write("".join("g%d\n" % i for i in range(10)))
        _, data, _ = self.ops.call("tail_log_file", {"path": gz, "lines": 2})
        self.assertEqual(data["lines"], ["g8", "g9"])

    def test_read_offsets_and_rotation(self):
        self.write("one\ntwo\nthree\n")
        _, data, _ = self.ops.call("read_log_file", {"path": self.log})
        self.assertEqual(data["text"], "one\ntwo\nthree\n")
        end = data["next_offset"]
        _, data, _ = self.ops.call("read_log_file", {"path": self.log, "offset": -6})
        self.assertEqual(data["text"], "three\n")
        self.write("four\n", mode="a")
        _, data, _ = self.ops.call("read_log_file", {"path": self.log, "offset": end})
        self.assertEqual(data["text"], "four\n")
        self.write("new\n")                                # rotated: smaller than our offset
        text, data, _ = self.ops.call("read_log_file", {"path": self.log, "offset": end + 5})
        self.assertIn("truncated or rotated", text)
        self.assertEqual(data["text"], "new\n")
        self.write("".join("%05d\n" % i for i in range(1000)))
        _, data, _ = self.ops.call("read_log_file", {"path": self.log, "max_bytes": 100})
        self.assertTrue(data["text"].endswith("\n"))    # cut at a line boundary
        self.assertEqual(len(data["text"]), 96)

    def test_follow_waits_for_new_lines(self):
        self.write("start\n")
        end = os.path.getsize(self.log)

        def later():
            time.sleep(1.0)
            self.write("appended\n", mode="a")
        threading.Thread(target=later).start()
        t0 = time.time()
        _, data, _ = self.ops.call("read_log_file", {"path": self.log, "offset": end, "wait_seconds": 10})
        self.assertEqual(data["text"], "appended\n")
        self.assertLess(time.time() - t0, 5)
        t0 = time.time()
        _, data, _ = self.ops.call("read_log_file", {"path": self.log, "offset": data["next_offset"],
                                                     "wait_seconds": 1})
        self.assertEqual(data["text"], "")
        self.assertGreaterEqual(time.time() - t0, 0.9)

    def test_grep(self):
        self.write("".join("l%d %s\n" % (i, "ERROR db" if i in (5, 20) else "ok") for i in range(1, 31)))
        with gzip.open(os.path.join(self.logs, "app", "server.log.1.gz"), "wt") as f:
            f.write("old ERROR rotated\n")
        self.write("\0\0binary ERROR\n", os.path.join(self.logs, "core.bin"))
        _, data, err = self.ops.call("grep_log_files", {"pattern": "error", "ignore_case": True, "context": 1})
        self.assertFalse(err)
        hits = [m for m in data["matches"] if not m.get("context")]
        self.assertEqual(sorted((os.path.basename(m["path"]), m["line"]) for m in hits),
                         [("server.log", 5), ("server.log", 20), ("server.log.1.gz", 1)])
        ctx = [m["line"] for m in data["matches"] if m.get("context") and m["path"].endswith("server.log")]
        self.assertEqual(sorted(ctx), [4, 6, 19, 21])
        _, data, _ = self.ops.call("grep_log_files", {"pattern": "ok", "max_matches": 3, "path": self.log})
        self.assertEqual(len(data["matches"]), 3)
        _, data, _ = self.ops.call("grep_log_files", {"pattern": r"l\d+ ERROR", "regex": True, "glob": "*.log"})
        self.assertEqual(len(data["matches"]), 2)

    def test_grep_searches_every_log_folder(self):
        second = os.path.join(self.d, "more-logs")
        os.makedirs(second)
        self.write("FATAL in second root\n", os.path.join(second, "other.log"))
        self.write("FATAL in first root\n")
        conf = os.path.join(self.d, "perfmon.conf")
        with open(conf) as f:
            text = f.read()
        with open(conf, "w") as f:
            f.write(text.replace("log_paths = %s" % self.logs, "log_paths = %s, %s" % (self.logs, second)))
        ops = opsmod.Ops(Config(conf))
        _, data, err = ops.call("grep_log_files", {"pattern": "FATAL"})
        self.assertFalse(err)
        self.assertEqual(sorted(os.path.basename(m["path"]) for m in data["matches"]), ["other.log", "server.log"])

    def test_list_newest_first(self):
        a = os.path.join(self.logs, "a.log")
        self.write("x\n", a)
        self.write("y\n")
        os.utime(a, (time.time() - 100, time.time() - 100))
        _, data, _ = self.ops.call("list_log_files", {"pattern": "*.log"})
        self.assertEqual([os.path.basename(r["path"]) for r in data["files"]], ["server.log", "a.log"])


class ContainerToolsTest(unittest.TestCase):
    def setUp(self):
        self.d, self.logs, self.ops = make_env(self)

    def test_list_and_inspect(self):
        _, data, err = self.ops.call("list_containers", {})
        self.assertFalse(err)
        self.assertEqual([c["name"] for c in data["containers"]], ["amps", "old"])
        self.assertIn("9007->9007/tcp", data["containers"][0]["ports"])
        self.assertEqual(argv_log(self.d)[-1], ["ps", "-a", "--format", "json"])
        text, data, _ = self.ops.call("inspect_container", {"container": "amps"})
        self.assertEqual((data["restart_count"], data["health"], data["memory_limit_mb"], data["cpus"]),
                         (3, "healthy", 512, 2.0))
        self.assertNotIn("env", data)
        self.assertNotIn("hunter2", text)
        _, data, _ = self.ops.call("inspect_container", {"container": "amps", "include_env": True})
        self.assertIn("DB_PASSWORD=***", data["env"])
        self.assertIn("MODE=prod", data["env"])

    def test_logs(self):
        _, data, _ = self.ops.call("container_logs", {"container": "amps", "tail": 3, "since": "10m",
                                                      "timestamps": True})
        self.assertEqual(data["lines"], ["line 498 ok", "line 499 ok", "line 500 ERROR boom"])
        self.assertEqual(argv_log(self.d)[-1], ["logs", "--tail", "3", "--since", "10m", "--timestamps", "--", "amps"])
        _, data, _ = self.ops.call("container_logs", {"container": "amps", "grep": "ERROR", "tail": 2})
        self.assertEqual(data["lines"], ["line 400 ERROR boom", "line 500 ERROR boom"])
        text, _, err = self.ops.call("container_logs", {"container": "amps", "since": "10m; reboot"})
        self.assertTrue(err)

    def test_stats_docker_json_lines_and_top(self):
        _, data, _ = self.ops.call("container_stats", {})
        self.assertEqual(data["stats"][0]["cpu"], "12.5%")
        self.assertEqual(argv_log(self.d)[-1], ["stats", "--no-stream", "--format", "json"])
        text, _, _ = self.ops.call("container_top", {"container": "amps"})
        self.assertIn("ampServer", text)

    def test_files_inside_container(self):
        _, data, _ = self.ops.call("tail_log_file", {"container": "amps", "path": "/var/log/app/a.log",
                                                     "lines": 2, "grep": "WARN"})
        self.assertEqual(data["lines"], ["inside 6 WARN", "inside 9 WARN"])
        self.assertEqual(argv_log(self.d)[-1][:4], ["exec", "amps", "tail", "-n"])
        _, data, _ = self.ops.call("list_log_files", {"container": "amps"})
        self.assertEqual(data["files"], ["/var/log/app/a.log", "/var/log/app/b.log"])
        _, data, _ = self.ops.call("grep_log_files", {"container": "amps", "pattern": "WARN"})
        self.assertEqual(argv_log(self.d)[-1], ["exec", "amps", "grep", "-r", "-n", "-m", "200", "-F",
                                                "--", "WARN", "/var/log"])


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.d, self.logs, self.ops = make_env(self, "command_timeout = 2\nmax_output_kb = 16\n")

    def run_args(self, *args):
        return self.ops.call("podman", {"args": list(args)})

    def test_allow_list(self):
        text, data, err = self.run_args("ps", "-a")
        self.assertFalse(err)
        self.assertEqual(argv_log(self.d)[-1], ["ps", "-a"])
        for bad in (["restart", "amps"], ["exec", "amps", "sh"], ["rm", "-f", "amps"], ["image", "rm", "x"],
                    ["system", "prune", "-f"], ["container", "restart", "amps"], ["inspect", "amps"],
                    ["container", "inspect", "amps"], ["image", "inspect", "x"]):
            text, _, err = self.run_args(*bad)
            self.assertTrue(err, bad)
            self.assertIn("not allowed", text)
        _, data, err = self.run_args("image", "ls")
        self.assertFalse(err)
        self.assertEqual(len(argv_log(self.d)), 2)     # refused ones never ran

    def test_global_flags_and_follow_refused(self):
        for bad in (["ps", "--url", "tcp://x:1"], ["ps", "--root=/tmp/x"], ["ps", "-H", "tcp://x"],
                    ["logs", "-f", "amps"], ["logs", "-tf", "amps"], ["logs", "--follow", "amps"]):
            text, _, err = self.run_args(*bad)
            self.assertTrue(err, bad)
        self.assertEqual(argv_log(self.d), [])

    def test_arguments_are_not_shell_interpreted(self):
        _, data, _ = self.run_args("top", "amps; touch /tmp/pwned", "$(id)")
        self.assertEqual(argv_log(self.d)[-1], ["top", "amps; touch /tmp/pwned", "$(id)"])
        self.assertFalse(os.path.exists("/tmp/pwned"))
        text, _, err = self.ops.call("podman", {"args": "ps -a"})
        self.assertTrue(err)

    def test_raw_inspect_points_to_masked_tool(self):
        text, _, err = self.run_args("inspect", "amps")
        self.assertTrue(err)
        self.assertIn("inspect_container", text)
        d, logs, ops = make_env(self, "podman_allow_extra = inspect\n")    # admin opt-in still works
        _, _, err = ops.call("podman", {"args": ["inspect", "amps"]})
        self.assertFalse(err)

    def test_stats_never_streams(self):
        self.run_args("stats", "--format", "{{.Name}}")
        self.assertEqual(argv_log(self.d)[-1], ["stats", "--no-stream", "--format", "{{.Name}}"])

    def test_output_cap_and_timeout(self):
        text, data, _ = self.run_args("info")
        self.assertTrue(data["truncated"])
        self.assertLess(len(text), 40 * 1024)
        os.environ["FAKE_SLEEP"] = "1"
        try:
            t0 = time.time()
            text, data, _ = self.run_args("version")
        finally:
            os.environ.pop("FAKE_SLEEP")
        self.assertLess(time.time() - t0, 10)
        self.assertIn("timeout", text)

    def test_extra_allowed_subcommands(self):
        d, logs, ops = make_env(self, "podman_allow_extra = restart, image rm\n")
        text, _, err = ops.call("podman", {"args": ["restart", "amps"]})
        self.assertNotIn("not allowed", text)
        self.assertEqual(argv_log(d)[-1], ["restart", "amps"])
        spec = ops.tools["podman"].spec()
        self.assertTrue(spec["annotations"]["destructiveHint"])
        self.assertFalse(self.ops.tools["podman"].spec()["annotations"]["destructiveHint"])


class AuditAndConfigTest(unittest.TestCase):
    def test_audit_log(self):
        d, logs, ops = make_env(self)
        ops.call("tail_log_file", {"path": "/etc/passwd"})
        ops.call("podman", {"args": ["ps"]})
        with open(os.path.join(d, "data", "ops-audit.log")) as f:
            entries = [json.loads(l) for l in f]
        self.assertEqual([(e["tool"], e["ok"]) for e in entries], [("tail_log_file", False), ("podman", True)])
        self.assertIn("outside", entries[0]["error"])

    def test_config_parsing(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        conf = os.path.join(d, "perfmon.conf")
        with open(conf, "w") as f:
            f.write("[ops]\nenabled = yes\npodman_allow = ps,  image   ls\npodman_allow_extra = restart\n"
                    "container_log_paths = /logs/\ntoken_file = secret/t\n")
        o = Config(conf).ops
        self.assertTrue(o.enabled)
        self.assertEqual(o.podman_allow, ["ps", "image ls"])
        self.assertEqual(o.container_log_paths, ["/logs"])
        self.assertEqual(o.token_file, os.path.join(d, "secret", "t"))
        self.assertIsNone(o.token())
        os.environ["PERFMON_OPS_TOKEN"] = "from-the-environment-123"
        try:
            self.assertEqual(o.token(), "from-the-environment-123")
        finally:
            os.environ.pop("PERFMON_OPS_TOKEN")
        with open(conf, "w") as f:
            f.write("[ops]\ncontainer_log_paths = logs\n")
        with self.assertRaises(ValueError):
            Config(conf)
        self.assertFalse(Config(None).ops.enabled)      # off by default

    def test_ops_token_command(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        conf = os.path.join(d, "perfmon.conf")
        with open(conf, "w") as f:
            f.write("[perfmon]\noutput_dir = data\n[ops]\nenabled = yes\n")
        run = lambda *a: subprocess.run([sys.executable, "-m", "perfmon", "-c", conf] + list(a),  # noqa: E731
                                        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        universal_newlines=True)
        out = run("ops-token").stdout
        token_file = os.path.join(d, "ops.token")
        self.assertEqual(stat.S_IMODE(os.stat(token_file).st_mode), 0o600)
        with open(token_file) as f:
            first = f.read().strip()
        self.assertGreaterEqual(len(first), 40)
        self.assertIn("claude mcp add --transport http perfmon", out)
        self.assertIn(first, out)
        run("ops-token")
        with open(token_file) as f:
            self.assertEqual(f.read().strip(), first)      # kept without --rotate
        run("ops-token", "--rotate")
        with open(token_file) as f:
            self.assertNotEqual(f.read().strip(), first)


if __name__ == "__main__":
    unittest.main()
