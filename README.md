# sdev

Small toolkit for automating a serial-attached Linux shell.

## Installation

```bash
pip install -e .
```

## Run a foreground command and get its exit status

Use an idle, logged-in POSIX shell with `printf` and `eval`. Close other serial clients first.
The port must already be at a command prompt. This mode does not log in or interrupt a running program.

```sh
sdev exec -d /dev/ttyUSB0 -b 115200 -t 10 'uname -m'
```

The CLI streams the combined terminal output and exits with the remote status.
On a timeout it prints a diagnostic to stderr and exits 124. Other local or transport
failures use 125. A remote program can itself return 124 or 125. Use the Python
result when you need to tell those cases apart.

```python
from sdev import SerialSession

shell = SerialSession("/dev/ttyUSB0", 115200)
shell.connect(passive=True)
try:
    first = shell.execute("cd /tmp", timeout=5)
    if first.exit_code == 0:
        result = shell.execute("pwd", timeout=5)
        print(result.status, result.exit_code, result.output)
finally:
    shell.close()
```

Each command has its own start and end markers. A prompt, echoed input or a late
response to a previous command cannot complete it. The same shell keeps working
directory and environment changes. Send a single printable line. The framed line
must fit in 1024 bytes and in the console's own line limit. For a longer job, run
a script already on the target. Do not replace the shell, run interactive programs
or change terminal settings. Unrelated asynchronous output can still appear in
the captured bytes.

By default, sdev sends network commands like any other shell command. For a
best-effort check of NFS routes, use `session.cli(command, network_guard=True)`
or `SDEV_NETWORK_GUARD=1 sdev -p '…'`. This check applies only to the prompt-based
`cli()` interface.

- `completed` includes an integer `exit_code`, including nonzero program exits.
- `timeout`, `disconnected` and `unknown` have no confirmed exit code. Inspect
  `started`, `detail`, partial `output` and `diagnostic`. The job may still be
  running. Inspect the console before reconnecting. There is no automatic
  interrupt or retry.
- `output` holds up to 8 MiB of raw terminal bytes by default. Exceeding the limit
  reports `unknown`. For a large transfer, pass a binary file as `sink=` to
  `execute`. The file receives the bytes instead of `output`.

On POSIX, `connect(passive=True)` preserves input queued by the operating
system. `reconnect()` keeps this mode. If `execute()` reads past the end
of a command, `read(size)` and `wait_for(b"ready", timeout=5)` can retrieve
the extra bytes. Read them before closing or reopening the connection.

`write` and `interrupt` are explicit actions. The older `-p`, `cli`
and `stream` interfaces retain prompt-based completion and their own timeout
behavior.

## CLI

```bash
# Run a command
sdev -p "ls /proc/meminfo" -d /dev/ttyUSB0 -b 115200

# Stream output incrementally
sdev -p "tail -f /var/log/syslog" --stream

# Stream with server-side regex filter
sdev -p "tail -f /var/log/syslog" --stream --grep "ERROR"

# Stream with complete-line output only
sdev -p "dmesg" --stream --line-mode

# Parse output with regex
sdev -p "cat /proc/meminfo" --parse "Mem.*"

# Wait for a specific output marker instead of shell prompt
sdev -p "./mnn_perf -m model.mnn" --end-flag "Frame rate:"

# Clear stray processes before running a command
sdev -p "uptime" --doctor

# Save defaults so you can omit -d and -b
sdev set-default /dev/ttyUSB0 115200
sdev -p "ls /proc/meminfo"

# Send Ctrl+C to interrupt a running command (without -p)
sdev --interrupt -d /dev/ttyUSB0 -b 115200

# Detect serial boards on this system
sdev --probe
sdev --probe --probe-baud 9600 --probe-baud 38400

# Custom prompt patterns for non-standard shells
sdev -p "ls" --prompt "[root@board]# " --prompt "admin@box> "
```

### CLI options

| Flag | Description |
|------|-------------|
| `-p, --command` | Command to execute |
| `-d, --device` | Serial device path |
| `-b, --baud` | Baud rate |
| `-t, --timeout` | Timeout in seconds (default: 300) |
| `--stream` | Incremental output instead of buffered |
| `--grep REGEX` | Filter `--stream` lines by regex |
| `--line-mode` | Only yield complete lines in `--stream` |
| `--parse REGEX` | Show only matching lines |
| `--end-flag STR` | Stop when this string appears in output |
| `--doctor` | Clear foreground processes before command |
| `--prompt PATTERN` | Custom shell prompt pattern (repeatable) |
| `--interrupt` | Send Ctrl+C and wait for prompt |
| `--probe` | Detect serial boards and print info |
| `--probe-baud BAUD` | Baud rates to try during `--probe` (repeatable) |
| `set-default` | Persist device/baud as defaults |

## Design Goals

- **Stability**: strict 5-minute timeout on all blocking operations
- **Simplicity**: small surface area, obvious API
- **Predictability**: prompt detection to determine command completion
- **Streaming**: incremental output for long-running commands
- **Parsing**: structured output with optional regex filtering

## Python API

```python
import sdev

# Session-based (recommended)
with sdev.SerialSession("/dev/ttyUSB0", 115200) as session:
    result = session.cli("ls /proc/meminfo")
    print(result.output)

# Custom prompt detection for non-standard shells
session = sdev.SerialSession("/dev/ttyUSB0", 115200, prompts=[b"[root@board]# "])
session.connect()

# Streaming for long-running commands
for chunk in session.stream("tail -f /var/log/syslog"):
    print(chunk, end="")

# Streaming with line mode — only yields complete lines
for line in session.stream("tail -f /var/log/syslog", line_mode=True):
    process(line)

# Streaming with server-side filter
for chunk in session.stream("tail -f /var/log/syslog", filter_fn=lambda t: t.upper()):
    print(chunk, end="")

# Parsing with regex filtering
parsed = session.parse("cat /proc/meminfo", pattern=r"Mem.*")
print(parsed.matched)

# Wait for a specific output marker instead of shell prompt
# Useful for benchmarks that print results then keep running
result = session.cli("./mnn_perf -m model.mnn", end_flag="Frame rate:")

# Interrupt a running command (sends Ctrl+C and waits for prompt)
session.interrupt(timeout=5)

# Clear stray foreground processes and get a clean prompt
session.doctor()

# Wait until no data arrives for N seconds (boot completion)
session.wait_for_silence(timeout=1.5)

# Recover from device reboot without creating a new session
session.reconnect()

# Monitor CPU/memory during long operations
usage = sdev.resource_usage()
print(f"RSS: {usage['memory_mb']} MB, CPU: {usage['cpu_percent']}%")

# Detect serial boards and get OS/arch info
for device in sdev.probe():
    print(f"{device['device']} @ {device['baud']}: {device['info']['os_name']}")

# Send raw bytes over serial (control sequences, custom protocols)
sdev.connect("/dev/ttyUSB0", 115200)
n = sdev.write(b"reboot\n")
print(f"Wrote {n} bytes")

# Clear stray foreground processes on the default connection
sdev.doctor()

# Wait for boot completion (no serial data for N seconds)
sdev.wait_for_silence(timeout=2.0)
```

### Thread safety

Each `SerialSession` has an internal `threading.Lock`.  Only one `cli()`
or `stream()` call can run at a time per session.  Concurrent callers
will raise `RuntimeError` after 10s if the lock is held.  `interrupt()`
does not acquire the lock — it remains the emergency escape hatch.

### Module-level convenience API

```python
sdev.connect("/dev/ttyUSB0", 115200)
result = sdev.cli("ls /proc/meminfo")
sdev.disconnect()
```

## License

MIT
