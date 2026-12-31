# Troubleshooting

## No devices found

- Run `adb devices` in the same environment as the server. The device must show as
  `device`. `unauthorized` means you must accept the USB-debugging prompt on the
  phone; `offline` usually means unplugging and replugging, or `adb kill-server`.
- The server reads `ADB_SERVER_HOST` / `ADB_SERVER_PORT` (defaults `localhost` /
  `5037`). A server running somewhere other than the ADB server's host needs these.
- Nothing starts an emulator automatically. Start one yourself, then call `list_devices`.

## The server runs in a Docker container

A container reaches the host's ADB server over TCP, not localhost. By default the
ADB server listens on `127.0.0.1:5037` only, so the container gets `Connection
refused` and finds no devices even though `adb devices` works on the host.

Check:

```bash
ss -tlnp | grep 5037
# 127.0.0.1:5037  loopback only, containers cannot connect
# *:5037          all interfaces
```

Fix for the current boot:

```bash
adb kill-server && adb -a start-server
```

To make it persistent, run `adb -a start-server` from a service of your choice (for
example a systemd user unit with `ExecStart=/usr/bin/adb -a start-server`). Then set
`ADB_SERVER_HOST` inside the container to the host's address. Note that an ADB
server on all interfaces accepts connections from your network; restrict it with a
firewall or bind it to the container bridge address instead.

After an ADB restart, USB devices reappear on their own. Wi-Fi devices need
`adb connect <ip>:<port>` again.

## ModuleNotFoundError when the client starts the server

The client must launch an interpreter that has the package's dependencies
installed. A virtual environment is tied to the interpreter that built it, so a
venv created on the host cannot be reused inside a container. Point `command` at
the interpreter you installed into (for example `/path/to/.venv/bin/python3`) and
check with:

```bash
/path/to/.venv/bin/python3 -c "import android_automation, mcp, adbutils"
```

Requirements are listed in `pyproject.toml`. Python 3.11 or newer is required.

## UiServerConflict: uiautomator dump was killed

A uiautomator2 server is running on the device: another session uses
`ANDROID_AUTOMATION_UI_BACKEND=server`, or a server was left over. Set the same
backend in every session that shares the device, or end the other session. If no
session owns it, stop it with
`adb -s <serial> shell pkill -f com.github.uiautomator2.Console`. See
[DEVICES.md](DEVICES.md#ui-server-backend-optional).

## Pillow features say "requires Pillow"

Pillow is optional. Annotation overlays, long-screenshot stitching, pixel diff and
visual reports need it; everything else works without it. Install with
`pip install 'android-automation-mcp[images]'`, or `pip install -e '.[images]'`
from a checkout.

## The client drops the connection or shows protocol errors

For a stdio server, stdout is the JSON-RPC channel. One stray non-JSON byte makes
the client tear the transport down (a past example: adbutils printed install progress
into the stream, so clients saw a broken pipe and tools died until restart).

- `server.main()` calls `_guard_stdout()`: the MCP SDK gets a private copy of the
  pipe, while fd 1 and `sys.stdout` point at stderr, so library `print()` calls and
  subprocess output land on stderr.
- `install_apk` installs through a silent path, so adbutils prints nothing.
- Logs go to stderr and to `SCREENSHOT_DIR/android_automation.log`. Look there first
  when a session misbehaves.
- If you add a dependency, check it for bare `print(` and uncaptured `subprocess.run`
  before calling it from a tool handler.

## Environment variables seem to be ignored

Clients differ in the key that carries a server's environment. Claude Desktop, Cursor
and `claude mcp add-json` use `env`. opencode uses `environment`. A wrongly named key
is usually ignored silently, and the server then targets the wrong device or uses
defaults. Restart the server (or the client session) after changing configuration.
See the examples in the [README](../README.md#configure-your-mcp-client).

## Calls fail with SESSION_REQUIRED, DEVICE_BUSY or PINNED_MISMATCH

These come from the multi-session logic; see [DEVICES.md](DEVICES.md). In short: pass
`serial` on the call, or call `select_device` first; wait for or release a busy lease
(`unlock_emulator` for a crashed session); or send the call to the server instance pinned
to that device.

## install_apk reports package_unresolved

The server reads the package name from the APK with `aapt` or `aapt2`. Set
`ANDROID_HOME` (or `ANDROID_SDK_ROOT`) to an SDK that has build-tools installed.

## A device was lost in the middle of a flow

A flow step that cannot reach the device ends the run with `status: "error"` and
`failure.kind: "device_unreachable"`. Reconnect the device, check its state, and rerun
the flow from the start. See [FLOW_REFERENCE.md](FLOW_REFERENCE.md#recovery-loop-run_flow_with_recovery-or-run_flow-with-recovery-true).
