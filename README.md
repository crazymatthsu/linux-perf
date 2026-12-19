# linux-perf / perfmon

Record **CPU, memory, JVM heap/GC, network and disk** for Docker containers and
the processes inside them (Deephaven, AMPS, any Java service) during a load test.
Every sample goes to CSV. You can watch the charts **live in a browser on your
desktop**, or open a single self-contained HTML report afterwards.

* **Nothing to install.** Python 3.6+ standard library and plain HTML/JS. There
  are no pip packages, no CDN and no agents in your containers, so it works on
  air-gapped boxes.
* **Low overhead.** perfmon reads `/proc` and the cgroup filesystem directly
  (about 1% of one core at a 1 s interval). It never `docker exec`s into your
  containers.
* **JVM heap and GC with no JMX and no jstat.** It reads the HotSpot perf-data
  file (`hsperfdata`) that every JVM already maintains.
* **Container and process view.** Container rows match `docker stats`. Process
  rows add RSS, threads and FDs, so you can tell which process inside a
  container is responsible.
* **Remote access for Claude Code.** An optional, token-protected MCP
  endpoint (plus REST) lets Claude Code on your desktop read metrics, tail and
  grep logs, and run allow-listed `podman` commands on the box
  ([section 5](#5-remote-access-claude-code-mcp-and-scripts-rest)).
* **Disk space for `/logs` and `/apps` by default** (configurable). For each
  folder: the filesystem it's on, like `df`, and the folder's own size, like
  `du`, with a growth rate and a time-to-full estimate.

![dashboard](docs/dashboard.png)

---

## 1. Deploy

Copy the folder to the Linux box. Only `perfmon.sh`, `perfmon/` and the
example config are needed:

```bash
# from your desktop / build box
tar czf perfmon.tgz perfmon.sh perfmon.conf.example perfmon/
scp perfmon.tgz user@loadbox:/opt/
# on the Linux box
cd /opt && mkdir perfmon && tar xzf perfmon.tgz -C perfmon && cd perfmon
```

Or clone straight onto the Linux box: `git clone https://github.com/crazymatthsu/linux-perf.git`.

**Line endings.** All files use Linux (LF) line endings. `.gitattributes`
keeps them that way even when the repo is cloned on Windows, where Git
otherwise converts to CRLF by default. If the files went through a Windows
editor or a tool that converts them anyway, fix them on the Linux box:

```bash
sed -i 's/\r$//' perfmon.sh perfmon.conf* perfmon/*.py perfmon/web/*   # or: dos2unix ...
chmod +x perfmon.sh          # unzipping on Windows drops the executable bit
```

A `perfmon.conf` saved by Windows Notepad is fine as is; only `perfmon.sh`
is sensitive.

Requirements on the box: `bash` and Python **3.6+**. RHEL 8's
`/usr/libexec/platform-python` is detected automatically. You also need the
`docker` (or `podman`) CLI. Root is **not** required; see the next section.

### Running without root (service account)

perfmon can run as an ordinary account, such as the service account that
runs your applications. What it can see depends on which host user each
process runs as:

| metric | any process | processes running as the same user as perfmon |
|---|---|---|
| process CPU, memory, threads | yes | yes |
| container CPU, memory, throttling, network, disk | yes | yes |
| host CPU, memory, network | yes | yes |
| disk space of the filesystem (`df`) | yes | yes |
| folder size (`du`) | only the subfolders the account can read; the log notes when the size is a lower bound | yes |
| JVM heap / GC | no | yes |
| open-file count | no | yes |

The account also needs to list containers. With Docker, that means
membership in the `docker` group, which is effectively root-equivalent. With
rootless Podman, the account's own `podman` is enough.

**Which user is a process really?** It's the user the process runs as on the
host, not the user who ran `docker run`. Many images run as root inside the
container, and with Docker that is root on the host too. Check:

```bash
ps -eo user,pid,comm | grep -E 'java|ampServer'
```

* Shows your service account: everything works without root.
* Shows `root` or a number (rootless Podman maps non-root container users
  to numeric "subordinate" UIDs): CPU and memory are still recorded, but heap/GC
  and open-file counts need root. `discover` labels these JVMs `needs root`.
  The alternative is to run the container as your account (`--user <uid>`,
  or as root inside a rootless Podman container).

perfmon writes its data under its own directory, so install it somewhere the
account can write (e.g. its home). The dashboard port (8080) needs no
privileges.

### RHEL 9 / RHEL 10 and Podman

RHEL 10 works as is. Two things are different from older RHEL: it uses
**cgroup v2 only**, and its own container engine is **Podman**. perfmon handles
both.

| | what to do |
|---|---|
| Python | RHEL 10 ships Python 3.12. If a minimal install lacks it: `sudo dnf install python3` |
| Docker CE | nothing to change |
| Podman (rootful, `sudo podman ...`) | set `docker_cmd = podman` in `perfmon.conf`. With the `podman-docker` package installed, `docker` works too |
| Podman (rootless, containers started by a normal user) | run perfmon **as that user, without sudo**. Root's `podman ps` cannot see another user's rootless containers. See [Running without root](#running-without-root-service-account) for which JVMs then report heap/GC |
| firewalld (on by default) | open the dashboard port: `sudo firewall-cmd --add-port=8080/tcp` (add `--permanent` and `--reload` to keep it), or use the SSH tunnel in [section 4](#4-watch-from-your-desktop) |
| SELinux (enforcing) | nothing to change. perfmon is an ordinary host process reading `/proc` and `/sys/fs/cgroup` |

Tested: the test suite and a full discover → record → web → report cycle on
the AlmaLinux 10.2 userland (binary-compatible with RHEL 10: Python 3.12,
bash 5.2, glibc 2.39), and live discovery against rootful Podman 4.9 (CPU and
memory match `podman stats`). Podman's systemd cgroup layout on cgroup v2
(`machine.slice/libpod-<id>.scope`, with its `libpod-conmon-<id>.scope`
monitor excluded) and rootless layouts are covered by unit tests. They have not
been run on a live RHEL 10 kernel, so check `./perfmon.sh discover` against
`docker stats` / `podman stats` once on the real box.

## 2. Configure

```bash
cp perfmon.conf.example perfmon.conf
vi perfmon.conf          # container / process names for your environment
sudo ./perfmon.sh discover
```

Without a `perfmon.conf`, perfmon records **every process in every running
container**. The example config defines one target per workload:

```ini
[perfmon]
interval = 1                 ; seconds between samples

[target deephaven]
container = deephaven        ; regex on the container name
exe = java                   ; the JVM itself, not its sh wrapper
jvm = yes                    ; heap / GC metrics

[target amps]
container = amps
exe = ampServer

[target java-apps]
container = ^(app|svc)-      ; every container named app-* or svc-*
exe = java
```

Disk space is set in the `[perfmon]` section. The defaults watch `/logs` and
`/apps`. Folders that don't exist are skipped, and checked again every 10 s:

```ini
[perfmon]
disk_paths = /logs, /apps, /data/deephaven   ; comma-separated; empty = off
disk_scan_interval = 60                      ; seconds between folder-size walks; 0 = df only
```

### Data folder and sample rate

| | in `perfmon.conf` (`[perfmon]`) | for one run | default |
|---|---|---|---|
| where data is written | `output_dir = /data/perfmon` (absolute, `~/…`, or relative to the config file) | `./perfmon.sh start NAME -o /data/perfmon`, or `PERFMON_OUTPUT_DIR=/data/perfmon` | `data/` next to `perfmon.sh` |
| sample every N seconds | `interval = 5` (0.2 to 3600) | `./perfmon.sh start NAME -i 5` | 1 |

* **Which folder wins:** `-o`, then `$PERFMON_OUTPUT_DIR`, then `output_dir`
  in the config. After `start NAME -o DIR`, the other commands (`mark`,
  `stop`, `status`, `web`, `list`, `summary`, `report`) use DIR until the next
  `start`. `./perfmon.sh status` shows which folder is in use. If the
  dashboard is showing another folder, `start` prints how to restart it.
* **What the interval means:** rates (CPU %, network, disk I/O, GC pause %)
  are averages over each interval. Memory, heap, threads and disk space are
  the value at the moment of the sample. At `interval = 30`, a 2-second CPU
  spike is averaged into its 30 s window, so it shows at about 1/15 of its
  height. Use 1 to 2 s to catch spikes, and 5 to 10 s for multi-hour soak tests.
* Each run stores its interval in `meta.json`; the charts, gaps and live
  refresh adapt to it. A changed interval takes effect at the next `start`.
* **Disk use:** a dozen processes and containers produce roughly 7 MB of CSV
  per hour at 1 s, and 1.4 MB per hour at 5 s.
* Two other timers are separate: `discover_interval` (looking for
  new/restarted containers, 10 s) and `disk_scan_interval` (folder sizes,
  60 s).

`discover` is a dry run. It shows exactly what will be recorded, with current
CPU, memory and heap readings:

```
CONTAINERS (4)
  NAME           IMAGE                       CPU%    MEM MB  LIMIT MB  RX Mb/s  PIDS
  deephaven      ghcr.io/deephaven/server   136.1     482.9    1024.0      0.0    24
  amps           60east/amps:5.3             42.2     158.1     512.0     11.8     1
  ...
PROCESSES (4)
  SERIES                          TARGET      PID    CPU%    RSS MB   THR    HEAP used/max
  deephaven/java:JettyMain        deephaven  2178   136.0     500.2    23       376/512 MB
  amps/ampServer                  amps       2097    41.7     161.3     1                -
  app-orders/java:OrderService    java-apps  2624    91.4     366.3    22       290/384 MB

DISK SPACE (/logs, /apps; folder size every 60s)
  PATH       FILESYSTEM      SIZE   USED      FREE INODES FOLDER SIZE     FILES
  /logs      /logs       200.0 GB  41.3%  117.4 GB   0.4%     82.6 GB    14,208
  /apps      /           252.0 GB  28.5%   27.8 GB   1.6%      3.9 GB    51,377
```

Target options (all regular expressions):

| option      | matches                                                              |
|-------------|----------------------------------------------------------------------|
| `container` | container name (search). Omit `container` and `image` to match processes on the host itself |
| `image`     | image name                                                           |
| `exe`       | executable name, full match (`java`, `ampServer`)                    |
| `process`   | anywhere in the full command line (e.g. a main class)                |
| `exclude`   | command lines to skip                                                |
| `label`     | fixed display name instead of the derived one                        |
| `jvm`       | `auto` (default: on for `java`), `yes`, `no`                         |

Series are named `<container>/<name>`. For Java processes, the name is the
main class, jar or module (`java:JettyMain`, `java:orders-1.2.jar`). A process
that restarts keeps its series. The restart shows as a gap plus an event marker.

## 3. Run a load test

`sudo` in these examples is optional; see
[Running without root](#running-without-root-service-account).

```bash
sudo ./perfmon.sh start 500-users          # background recorder -> data/<timestamp>_500-users/
sudo ./perfmon.sh web                      # dashboard on :8080 (leave it running)
./perfmon.sh mark "ramp to 500 users"      # vertical marker on every chart
./perfmon.sh mark "steady state"
sudo ./perfmon.sh stop                     # stops and writes data/<run>/report.html
./perfmon.sh summary                       # avg / p95 / max table in the terminal
```

Alternatively, wrap your load-test command. perfmon then starts, marks the
start and end, cools down, stops and writes the report:

```bash
sudo ./perfmon.sh wrap 1000-users --cooldown 30 -- ./run-gatling.sh --users 1000
```

Other commands: `status`, `list`, `report [RUN] [--resample 10s]`, `web-stop`.
Add `-i 2 -d 1h` to `start` for a 2-second interval that stops after 1 hour,
and `-o DIR` to write the run somewhere else (see
[Data folder and sample rate](#data-folder-and-sample-rate)).
Run `./perfmon.sh help` for the full list.

## 4. Watch from your desktop

`./perfmon.sh web` prints the URLs to open:

```
perfmon dashboard serving /opt/perfmon/data
  open from your desktop:  http://loadbox:8080/
                           http://10.20.30.40:8080/
```

* **Live:** the default "Latest run (auto-follow)" view updates every interval
  and switches to a new recording automatically. Leave it open across tests.
* **History:** pick any earlier run from the drop-down.
* **Firewall in the way?** Tunnel it over SSH and open `http://localhost:8080/`:
  ```bash
  ssh -L 8080:localhost:8080 user@loadbox
  ```
* **Shared network?** Add a login (`web_auth = user:password` in
  `perfmon.conf`, or `./perfmon.sh serve --auth user:pw`), or bind to
  localhost (`web_bind = 127.0.0.1`) and use the tunnel. The server is
  read-only: it only serves the UI and the run CSV files.

Using the charts:

* Drag across any chart to zoom every chart to that time range. Double-click to
  reset.
* The summary tables (avg / p95 / max, RSS growth, GC totals) always cover the
  range in view. Zoom into the steady-state phase to get clean numbers for
  your test report. Each table has a **Download CSV** button.
* Click a legend entry to hide that series everywhere. Type in the filter box
  (regex, e.g. `deephaven|amps`) to narrow all charts and tables.
* **Download report** saves a single HTML file containing all data. It opens
  offline in any browser and can be emailed or attached to a ticket.

## 5. Remote access: Claude Code (MCP) and scripts (REST)

The dashboard server can also expose a token-protected **ops API**. With it,
Claude Code on your Windows desktop (or any script) can work with the Linux
box directly: ask about the metrics, read, tail, grep and follow log files
and container logs, and run allow-listed `podman` commands. The API is off
by default.

**1. Turn it on, on the Linux box:**

```bash
./perfmon.sh ops-token            # creates ops.token (chmod 600) next to perfmon.conf
vi perfmon.conf                   # in [ops]: enabled = yes, and check log_paths
./perfmon.sh web-stop; ./perfmon.sh web
./perfmon.sh ops-info             # prints settings and the exact command for step 2 (includes the token)
```

```ini
[ops]
enabled = yes
log_paths = /logs, /apps/deephaven/logs   ; host folders the file tools may read
container_log_paths = /logs, /var/log     ; folders readable *inside* containers (empty = off)
podman_allow_extra = restart              ; state-changing subcommands you want to allow
```

**2. Connect Claude Code on Windows** (PowerShell or cmd):

```powershell
claude mcp add --transport http perfmon http://loadbox:8080/mcp --header "Authorization: Bearer <token>"
claude mcp list          # perfmon: http://loadbox:8080/mcp (HTTP) - ✓ Connected
```

Plain HTTP sends the token unencrypted, so on a network you don't fully
trust use one of these:

* **SSH tunnel** (no extra port, uses the OpenSSH client built into
  Windows): keep `ssh -N -L 8080:localhost:8080 user@loadbox` running and add
  the server as `http://localhost:8080/mcp`. You can also set
  `web_bind = 127.0.0.1` so the port is reachable only through the tunnel.
* **TLS:** set `tls_cert` / `tls_key` in `[ops]` (PEM files) and use
  `https://…/mcp`. This also covers the dashboard. For a self-signed or
  internal-CA certificate, let Claude Code trust it:
  `setx NODE_EXTRA_CA_CERTS C:\certs\perfmon-ca.pem`, then restart Claude Code.

**3. Ask in plain language**, for example:

* *"What are deephaven's CPU and heap doing right now?"* → `perfmon_status`
* *"Show the last 100 ERROR lines from the amps container"* → `container_logs`
* *"Search /logs, including rotated .gz files, for OutOfMemoryError"* → `grep_log_files`
* *"Restart amps and watch its log until it says 'started'"* → `podman` restart, then `container_logs` with `since`
* *"Mark 'ramp to 1000 users' on the charts"* → `perfmon_mark`

| tool | what it does |
|---|---|
| `perfmon_status`, `perfmon_runs`, `perfmon_summary`, `perfmon_mark` | latest sample, recordings, avg/p95/max of a run, add a marker to the live run |
| `list_containers`, `container_logs`, `inspect_container`, `container_stats`, `container_top` | container list, stdout/stderr with tail / `since` / grep, key facts (state, health, restarts, OOM, mounts, limits), live stats, processes |
| `list_log_files`, `tail_log_file`, `read_log_file`, `grep_log_files` | find, tail, page through or follow (`next_offset` + `wait_seconds`), and search (regex, context, `.gz`) log files, on the host or inside a container (`container` argument) |
| `podman` | `podman <subcommand> …` limited to the allow-list (read-only by default) |

**REST** returns the same tools as JSON, for scripts:

```bash
curl -s -H "Authorization: Bearer $TOKEN" http://loadbox:8080/api/ops/tools
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"container": "amps", "tail": 50, "grep": "ERROR"}' http://loadbox:8080/api/ops/tools/container_logs
```

```powershell
Invoke-RestMethod -Method Post -Uri http://loadbox:8080/api/ops/tools/perfmon_status `
  -Headers @{Authorization="Bearer $token"} -ContentType application/json -Body "{}"
```

A call answers `{"ok": true, "text": "...", "data": {...}}`, or HTTP 400
`{"ok": false, "error": "..."}`.

**Security model.** The ops API runs commands for remote callers, so it is
fenced in on the server side, whatever the client asks:

* Off unless `enabled = yes`, and it won't start without a token of 16 or
  more characters. Every call needs `Authorization: Bearer <token>`, checked
  in constant time; the dashboard's `web_auth` is separate. Requests carrying
  a browser `Origin` header are refused, so web pages can't reach the API.
* The file tools read only below `log_paths`. Symlinks are resolved first,
  so a link pointing outside is refused. Inside containers, only fixed
  read-only commands run (`find`, `tail`, `grep` via `exec`), and only below
  `container_log_paths`.
* The `podman` proxy never uses a shell, so each argument stays a literal
  string. It runs only allow-listed subcommands (`podman_allow`, read-only
  by default, plus `podman_allow_extra`). Raw `inspect` is not in the
  default list because its output includes environment secrets; use
  `inspect_container`, which masks them. It refuses global options that
  re-point the CLI (`--url`, `--root`, `--connection`, …) and `logs
  --follow`, forces `stats --no-stream`, and kills commands that exceed
  `command_timeout` (60 s) or `max_output_kb` (1 MB). At most four commands
  run at once.
* `inspect_container` leaves out environment variables unless asked, and
  then masks secret-looking values (`*PASSWORD*`, `*TOKEN*`, `*KEY*`, …).
* Every call (time, client IP, tool, arguments, result) is appended to
  `<output_dir>/ops-audit.log`.
* Commands run as the account that runs perfmon. Rootless Podman then sees
  that account's containers; for rootful containers, set
  `docker_cmd = sudo podman` or run perfmon as root.
* Be deliberate with `podman_allow_extra`. `restart`, `stop` and `start` are
  reasonable. `exec` runs arbitrary commands in containers, and `run` (for
  example with `-v /:/host`) is root on the host under rootful Podman.
* To rotate the token: `./perfmon.sh ops-token --rotate`, restart `web`, and
  re-run `claude mcp add` on the desktop.

## 6. What is recorded

Each run is a directory of CSV files. They open directly in Excel, pandas or
anything else.

```
data/20261009-101500_500-users/
  meta.json        host, CPUs, RAM, interval, targets, start/end
  processes.csv    per matched process
  jvm.csv          per JVM
  containers.csv   per container (cgroup)
  host.csv         whole machine
  disks.csv        per watched folder: its filesystem (df) + the folder's size (du)
  markers.csv      your marks + automatic process/container start/stop events
  recorder.log
  report.html      written by `stop` / `report`
```

| file | columns |
|------|---------|
| `processes.csv` | `cpu_pct` (`user_pct` + `sys_pct`), `rss_mb`, `swap_mb`, `vsz_mb`, `threads`, `fds` |
| `jvm.csv` | `heap_used_mb`, `heap_committed_mb`, `heap_max_mb`, `young_used_mb`, `old_used_mb`, `metaspace_mb`, `gc_young_count`/`_ms`, `gc_full_count`/`_ms`, `gc_other_count`/`_ms` (per interval), `gc_pause_pct`, `java_threads` |
| `containers.csv` | `cpu_pct`, `cpu_limit_cores`, `throttled_pct`, `mem_used_mb`, `mem_limit_mb`, `mem_pct`, `mem_cache_mb`, `net_rx_mbps`, `net_tx_mbps`, `disk_read_mbs`, `disk_write_mbs`, `pids` |
| `host.csv` | `cpu_pct`, `iowait_pct`, `steal_pct`, `load1`, `mem_used_mb`, `mem_avail_mb`, `swap_used_mb`, `net_rx_mbps`, `net_tx_mbps`, `ctx_switches_ps`, `collector_cpu_pct` |
| `disks.csv` | `path`, `mount`, `fs_size_mb`, `fs_used_mb`, `fs_avail_mb`, `fs_used_pct`, `inodes_used_pct`, `dir_size_mb`, `dir_files` |

Every row also has `time` (server local time) and `epoch`.

Definitions:

* **CPU %** for processes and containers is top-style: 100% = one fully busy
  core, so 350% = 3.5 cores. Host CPU % is the share of *all* cores.
* **Container memory** is cgroup usage minus inactive page cache, the same
  figure `docker stats` shows. `mem_cache_mb` is the page cache.
* **Throttling** is the percentage of CFS periods in which the container hit
  its `--cpus` limit. If this is above zero during a test, the container is
  CPU-capped and latency suffers before CPU % looks "full".
* **GC pause %** is the share of wall time spent in GC pauses during the
  interval (the same counters `jstat -gc` reads; GCT = young + full + other).
* **Network** is Mbit/s, read from the container's network namespace.
  Containers using `--network host` share the host's interfaces, so they show
  no per-container network (see the host network chart).
* **Disk space** has two views per folder:
  * `fs_*` describe the **filesystem the folder is on**, sampled every
    interval. `fs_used_pct` matches `df`'s Use%. `fs_avail_mb` is what
    non-root users can still write. If `/logs` and `/apps` share a
    filesystem, their `fs_*` values are identical.
  * `dir_size_mb` / `dir_files` are the **folder itself**, like `du -sx`:
    allocated space (sparse files count what's really used), hard links
    counted once, symlinks not followed, other filesystems mounted inside not
    included. The walk runs in the background at the lowest CPU/IO priority
    every `disk_scan_interval` seconds, and the last value is repeated until
    the next walk.
  * The summary's **disk growth** is the filesystem's used-space change per
    minute over the range in view. **Disk full in** projects the free space at
    that rate. Zoom to the steady-state phase of a test for a meaningful
    figure.

## 7. JVM notes

* Heap and GC data come from `/tmp/hsperfdata_<user>/<pid>` inside the
  container, read from the host via `/proc/<pid>/root`. The format is the same in every
  HotSpot JDK since 8. It was tested here with JDK 21 using G1, Parallel and
  ZGC. The image doesn't need JDK tools.
* If `discover` shows `no hsperfdata`, the JVM isn't keeping the file:
  * it runs with `-XX:-UsePerfData` or `-XX:+PerfDisableSharedMem` (remove the flag), or
  * it runs under a UID that has **no name in the container's `/etc/passwd`**
    (typical for `--user 1500` on an image that doesn't define that user).
    The JVM silently skips the file, and `jstat` fails too. Define the user in
    the image, or mount a passwd file that has it
    (`-v /etc/passwd:/etc/passwd:ro`).
* `needs root` means the JVM runs as a different host user than perfmon; see
  [Running without root](#running-without-root-service-account).
* **Non-generational ZGC** (`-XX:+UseZGC` on Java 15–22 without
  `-XX:+ZGenerational`) maps the heap up to three times, so process RSS can
  read up to 3× the real use. For those services, read the heap chart and the
  container memory, which counts each physical page once. Generational ZGC
  (the default from Java 23) and the other collectors report RSS accurately.
* For leak hunting, watch **Old generation used**: a floor that keeps rising
  after each GC means retained objects. The summary's **RSS Δ** column shows
  growth over the range in view.

## 8. No Python on the box?

Run perfmon itself in a container. It needs the host's PID, network and cgroup
namespaces, and the Docker socket:

```bash
docker run -d --name perfmon --pid=host --network=host --cgroupns=host --privileged \
  -v /sys/fs/cgroup:/sys/fs/cgroup:ro \
  -v /var/run/docker.sock:/var/run/docker.sock -v "$(command -v docker)":/usr/bin/docker:ro \
  -v /opt/perfmon:/perfmon -w /perfmon \
  python:3.12-slim python -m perfmon record -n my-test
# dashboard the same way: ... python -m perfmon serve
```

The host's `docker` binary is a static Go binary, but it needs a glibc at
least as new as the one it was built against. Use a recent base image.
(`--cgroupns` requires Docker 20.10+.)

## 9. Troubleshooting

| symptom | fix |
|---------|-----|
| `/usr/bin/env: 'bash\r': No such file or directory` or `$'\r': command not found` | the script got Windows line endings on the way: `sed -i 's/\r$//' perfmon.sh` (see [Deploy](#1-deploy)) |
| `claude mcp list` shows perfmon as failed | on the Linux box run `./perfmon.sh ops-info`: is the API enabled, is a token set, and is `web` running? From the desktop, check the port is reachable (firewall), or use the SSH tunnel |
| ops API answers 401 | wrong or old token. After `ops-token --rotate`, restart `web` and re-run `claude mcp add` with the new token |
| ops API answers 404 on `/mcp` | `[ops] enabled` is not `yes`, or `web` was started before you enabled it (restart it) |
| `./perfmon.sh: Permission denied` | the executable bit was lost (e.g. unzipped on Windows): `chmod +x perfmon.sh`, or run `bash perfmon.sh ...` |
| `container discovery failed: permission denied` | add the account to the `docker` group, run with `sudo`, or set `docker_cmd = sudo docker` |
| a process is missing in `discover` | check its name with `docker top <container>`. `exe` must match the executable exactly. Use `process` for command-line text |
| container rows but no process rows | the process regex didn't match. Try `process = .*` and narrow down |
| JVM heap shows `no hsperfdata` | see [JVM notes](#7-jvm-notes) |
| page loads, charts empty | no recording yet. `./perfmon.sh start test` (the dashboard auto-follows) |
| cannot reach `:8080` from the desktop | firewall: use the SSH tunnel above, or open the port (`sudo firewall-cmd --add-port=8080/tcp`) |
| browser slow on multi-hour runs | record with `-i 2`..`-i 5`, or make a smaller report with `report --resample 10s` |
| log warns that measuring a folder's size is slow | the folder has very many files: raise `disk_scan_interval`, or set it to `0` to record only filesystem usage |
| a disk folder shows no rows | it doesn't exist (see `discover` / `recorder.log`) or isn't a directory |
| podman | `docker_cmd = podman`; rootless containers: run perfmon as their owner. See [RHEL 9 / RHEL 10 and Podman](#rhel-9--rhel-10-and-podman) |

## 10. How it works

```
 discover (every 10 s)                 sample (every interval)
 ─────────────────────                 ──────────────────────────────────────────────
 docker ps  → container ids/names      /proc/<pid>/stat,status   → processes.csv
 /proc/*/cgroup → which pid lives in   /sys/fs/cgroup/<container> → containers.csv
   which container                     /proc/<pid>/net/dev        ↗
 [target] rules → tracked processes    /proc/<pid>/root/tmp/hsperfdata_*/<nspid> → jvm.csv
                                       /proc/stat, meminfo, net/dev → host.csv
                                       statvfs(/logs, /apps) + background du-walk → disks.csv

 ops API (optional, same port):  POST /mcp (MCP) and /api/ops/tools/* (REST) → perfmon/ops.py
                                 tools: metrics from the run CSVs, log files, podman (allow-listed)
```

The web server (`perfmon/server.py`) is a small read-only HTTP server. The
browser fetches each CSV from a byte offset, so a live update only transfers
new rows. Charts are drawn by a ~450-line canvas library
(`perfmon/web/chart.js`) with min/max decimation, so spikes stay visible at any
zoom level. The library supports cgroup v1, v2 and hybrid, and both the systemd
and cgroupfs Docker drivers.

Tests (standard library only; one test uses a real JVM if `java` and `javac`
are present):

```bash
python3 -m unittest discover -s tests -v
```

### Alternatives

For a permanent, fleet-wide setup, the usual stack is
**cAdvisor + node-exporter + Prometheus + Grafana**, with JMX exporter for
JVMs. perfmon is aimed at the load-test case: one box, no infrastructure, one
command to start, and a portable artefact (CSV + HTML) per test run.
