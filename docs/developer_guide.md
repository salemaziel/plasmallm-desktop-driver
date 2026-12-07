# Developer Guide: plasmallm-desktop-driver Integration

This guide describes how to programmatically request a remote-control session from the `plasmallm-desktop-driver` daemon and communicate over D-Bus using its JSON-RPC interface. For model-facing guidance (coordinates, crops, troubleshooting) see [llm_user_guide.md](llm_user_guide.md).

The authoritative list of JSON-RPC methods is the `method == "..."` dispatch in `execute_command_impl` in `plasmallm-desktop-driver.py`; this guide follows it.

---

## 1. The Handshake Protocol

Client applications must negotiate a session over D-Bus before they can send commands. The start call is **asynchronous**: the daemon does not reply until the user has answered the consent dialog (or a remembered client was recognised) **and** the Wayland portal session is ready. Set the client timeout to at least 90 seconds. The consent dialog waits up to 60 seconds. Each noninteractive portal step has a 10-second deadline. The KDE share prompt gets 85 seconds minus the time already spent waiting for the start reply, with a minimum of 30 seconds.

```mermaid
sequenceDiagram
    participant Client as Client Application
    participant Daemon as plasmallm-desktop-driver
    participant Auth as Consent Dialog (PySide6)
    participant Portal as Wayland Portal (RemoteDesktop/ScreenCast)
    participant Tray as System Tray Icon

    Client->>Daemon: StartSessionEx(client_token, force)
    Daemon->>Daemon: Resolve caller PID, executable, script
    Daemon->>Daemon: Generate session token (pending)
    alt Client token already known for this executable/script
        Note over Daemon,Auth: Consent dialog skipped
    else
        Daemon->>Auth: Spawn consent dialog (60 s limit)
        Auth-->>Daemon: Exit code (0 = Authorize, 1 = Deny)
    end
    alt Authorized
        Daemon->>Portal: Negotiate session (reuses an existing one)
        Portal-->>Daemon: Ready, cancelled, or failed
        Daemon->>Tray: Show tray indicator
        Daemon-->>Client: Reply (true, token, "granted", detail)
        Daemon-->>Client: Signal SessionStatusChanged(true), SessionStatusChangedEx(true, "started")
        Note over Client: ExecuteCommand calls now succeed
    else Denied / timed out / portal failed
        Daemon-->>Client: Reply (false, "", reason, detail)
    end
```

The reply is sent **after** consent and portal negotiation, not before. A token only ever reaches the client once the session is fully usable. Two calls from the same process while one is pending share the same reply.

### Takeover
If another client owns the session, `StartSessionEx` with `force = false` is refused with reason `busy`. With `force = true` the user is asked to approve the takeover (the dialog names the current owner); the current owner keeps its session until the user approves. When approved, the previous owner's session ends: its pending start calls get `superseded`, and `SessionStatusChangedEx(false, "superseded")` is emitted. If the user denies or the dialog times out, the owner's session is untouched and no inactive-session signal is emitted. A different client cannot stack a second takeover while one is pending (`busy`).

### D-Bus Interface
- **Service Name**: `com.joshuaroman.plasmallm.DesktopDriver`
- **Object Path**: `/com/joshuaroman/plasmallm/DesktopDriver`
- **Interface**: `com.joshuaroman.plasmallm.DesktopDriver`

| Member | Signature | Description |
|---|---|---|
| `StartSession` | `s` -> `bs` | Legacy start. Input: `client_token`. Output: `(success, token)`. Same asynchronous behavior as `StartSessionEx` with `force = false`; the reason is not returned. |
| `StartSessionEx` | `sb` -> `bsss` | Input: `client_token`, `force`. Output: `(success, token, reason, detail_json)`. On failure `token` is empty and `detail_json` is a JSON object (see reasons below). On success `detail_json` is `{"token_id": "<12 hex chars>"}`. |
| `GetSessionInfo` | `` -> `bsits` | `(active, owner_name, owner_pid, started_unix, token_id)`. Needs no token. `active` is false while consent is pending, but `owner_name` / `owner_pid` already name the pending owner. `token_id` is a short hash, never the token. |
| `IsSessionActive` | `` -> `b` | True when a session is active and the portal is ready. |
| `ExecuteCommand` | `ss` -> `s` | Input: `token`, `payload_json`. Output: response JSON string. |
| `StopSession` | `` -> `b` | Ends the session. See Section 5. |
| `Terminate` | `` -> `b` | Asks the daemon to exit. Not authenticated (Section 6). |
| `ReceiveWindowsInfo` | `s` -> `` | Internal: callback for the daemon's own KWin scripts. Replies without the pending request id are ignored. Do not call. |
| `SessionStatusChanged` (signal) | `b` | `true` when a session becomes active, `false` when it ends. |
| `SessionStatusChangedEx` (signal) | `bs` | `(active, reason)`. `(true, "started")`, or `(false, reason)` with reason one of `stopped`, `denied`, `timeout`, `portal_failed`, `superseded`, `client_disconnected`, `daemon_shutdown`. |

### `StartSessionEx` failure reasons
| Reason | When | `detail` |
|---|---|---|
| `denied` | User denied or cancelled the KDE share prompt, the consent dialog could not be launched, or the caller's PID could not be resolved. | `{}` |
| `timeout` | No answer to the consent dialog within 60 seconds. | `{}` |
| `rate_limited` | Same executable and script was denied, timed out or superseded within the last 5 seconds. | `{"retry_after_s": <float>}` |
| `busy` | Another client owns the session, or a takeover is already pending. | `{"owner_name", "owner_pid", "started", "pending"}` |
| `superseded` | This request was waiting and a forced request from another client was approved. | `{}` |
| `portal_failed` | Portal setup failed or a portal step timed out. | `{}` |
| `stopped` | The session was stopped, or the caller or daemon went away, before the start finished. | `{}` |

Note: `client_disconnected` and `daemon_shutdown` appear only in the status signal; on the start reply they are reported as `stopped`.

### Client token and whitelist
The `client_token` is a client-chosen string. After a user approves a caller once, the daemon remembers the pair (SHA-256 of the token, executable path, script path) **in memory only**, and a later start with the same executable, script, and token skips consent when no client owns the session. Forced takeover always requires consent. Recognised interpreters need a reported program path to qualify for the whitelist. A different executable or script with the same token, or a deleted executable, is not matched and goes through the dialog (a warning with a short `token_id` is logged, never the token). The memory is cleared when the daemon restarts.

This binding exists so the consent dialog can show which program is asking and so an accidental token reuse by another program does not silently skip the dialog. It is a caller display and logging aid on a single-user session bus, **not a security boundary**: any process running as the same user can read the same bus and the same files.

`plasmallm-cli` keeps its token in `$XDG_CONFIG_HOME/plasmallm-desktop-driver/client_token` (mode 0600, created on first run; override with `--token` or `PLASMALLM_CLIENT_TOKEN`). The widget keeps its own token in its configuration.

---

## 2. Establishing the Connection

Once the start call returns `success = true`, the client can issue JSON-RPC commands using `ExecuteCommand`.

- **Method**: `ExecuteCommand`
  - **Input**: `ss` (string `token`, string `payload_json`)
  - **Output Signature**: `s` (string `response_json`)
- The token must match the one issued to the caller **and** the call must come from the same process that started the session. Otherwise the reply is `{"status": "error", "message": "Not authenticated or session inactive"}`; use `GetSessionInfo` to see whether the session ended or was taken over.
- Use a long call timeout (the CLI uses 90 seconds): a capture with a settle delay and a window query can take several seconds.

---

## 3. Communication Protocol (JSON-RPC)

All communications (the `payload_json` string) use the JSON-RPC shape.

### Message Format
- **Request**: `{"method": "<method_name>", "params": { ... }}`. Other envelope fields such as `jsonrpc` and `id` are ignored; leave them in if your client sends them.
- **Response**: `{"status": "success", ...}` or `{"status": "error", "message": "..."}`. Some errors also carry `error_code` (`context_lost`, `stale_context`).
- The payload is a plain JSON string; there is no newline framing.
- **Every successful response** also carries:
  - `focused_item`: the focused UI element from the accessibility tree (or `null`)
  - `windows_summary`: the open normal windows (`[]` if the KWin query failed, in which case `window_query_failed: true` is also set)
  - `operating_context_uuid`, `operating_context_type` (`global`, `window`, `region`, `lost`), `operating_context_geometry`, `operating_context_generation`
- Pointer commands add `context_geometry_changed: true` when the operating context geometry changed since the previous command.

### Methods
`move_mouse` (alias `move`), `click`, `drag`, `fill_text`, `input_text`, `press_key`, `scroll`, `get_desktop_state`, `set_operating_context`, `reset_context`, `apply_window_action`, `read_selection`.

### A. Input Emulation Commands

Every input command returns a confirmation image in `"images"`: `["<base64_image>"]`, or a file path instead of base64 when `save_paths` is given.
- `move_mouse`, `click`, `fill_text`: crop centered on the target coordinate.
- `drag`: crop enclosing the path.
- `input_text`, `press_key`: full frame by default.
- A caller-supplied `crop` selects the region to capture. Responses include `image_format`, and `crop_bounds` when `crop` was given.

#### 1. Move Mouse
```json
{"method": "move_mouse", "params": {"nx": 500, "ny": 400, "zoom": "tight"}}
```
`zoom` is `precise`, `tight` or `broad` (default). Response: `{"status": "success", "result": true, "images": ["..."], "image_format": "jpeg", ...}`.

#### 2. Click
```json
{"method": "click", "params": {"nx": 500, "ny": 400, "button": 1, "clicks": 2, "modifiers": ["ctrl"]}}
```
`nx` / `ny` are normalized 0-1000 (omit both to click at the current pointer position). `button`: 1 left, 2 middle, 3 right. `clicks` defaults to 1. `modifiers` is a list or comma-separated string of keys held during the click.

#### 3. Drag
```json
{"method": "drag", "params": {"path": [{"nx": 200, "ny": 200}, {"nx": 600, "ny": 600}], "button": 1, "interpolation": "bezier"}}
```
Alternatively `{"nx": 200, "ny": 200, "dx": 600, "dy": 600}`: `dx` / `dy` is an absolute normalized destination, not an offset, and the start `nx` / `ny` defaults to the current pointer position. `interpolation` is `linear` (default) or `bezier`. `modifiers` as for `click`.

#### 4. Fill Text Macro
```json
{"method": "fill_text", "params": {"nx": 500, "ny": 400, "text": "Hello World!", "clear_first": true}}
```

#### 5. Input Text
```json
{"method": "input_text", "params": {"text": "Hello, World!"}}
```

#### 6. Press Key
```json
{"method": "press_key", "params": {"key": "ctrl+alt+t"}}
```
Keys are case-insensitive and joined with `+`. Names include `enter`/`return`, `escape`/`esc`, `tab`, `space`, `backspace`, `delete`/`del`, `insert`, `home`, `end`, `pageup`, `pagedown`, the arrows, `f1` to `f12`, and the modifiers `ctrl`, `alt`, `shift`, `super`.

#### 7. Scroll
```json
{"method": "scroll", "params": {"direction": "down", "amount": 2, "nx": 500, "ny": 500}}
```
`direction`: `up`, `down`, `left`, `right`. If `nx` / `ny` are given the pointer moves there first. Response: `{"status": "success", "result": true}` (no image).

### Context guards on pointer commands
`click`, `move_mouse`, `drag`, `fill_text` and `scroll` accept:
- `expected_generation` (integer): refused with `error_code: "stale_context"` if it differs from the current `operating_context_generation`.
- `strict_context` (boolean): refused with `stale_context` if the context geometry changed since the previous command.

They are always refused with `error_code: "context_lost"` while the context is `lost` (the pinned window is gone). That state is sticky: only `set_operating_context` or `reset_context` leaves it. Error responses include the `operating_context_*` fields.

---

## 4. Desktop State & Vision Commands

### Image encoding, scaling and saving
- Default: base64 JPEG, quality 85 for state images, **half size**. A full-screen capture is reduced by the display scale factor (e.g. 2.0 on a scaled 4K screen) and then by `scale` (default `0.5`), using LANCZOS.
- Optional parameters on `get_desktop_state`, `reset_context`, and every command that returns a confirmation image:

| Parameter | Description |
|---|---|
| `scale` | 0.25 to 1.0, default 0.5. `1.0` gives a full-size frame. |
| `native_dpi` | `true`: skip the display scale-factor reduction (keep physical pixels). |
| `format` | `"jpeg"` (default, `"jpg"` accepted) or `"png"`. |
| `quality` | JPEG quality 1-100. |
| `crop` (alias `region`) | `{nx, ny, nw, nh}` or `{left_nx, top_ny, right_nx, bottom_ny}`, 0-1000, **relative to the operating context** (the screen if global). Clamped to the context. |
| `settle_ms` | Delay before the capture, 0-10000. Defaults: `get_desktop_state` 0; input commands 500 (`move_mouse` 150); `scroll` 0. |
| `draw_badges` | `get_desktop_state` only; `false` omits window ID badges (also omitted when `crop` is set). |
| `save_path` | `get_desktop_state` / `reset_context`: write the image to this file and return the path in `image`. |
| `save_paths` | Confirmation commands: list of paths for the images in `images`. |

Invalid values return `{"status": "error", "message": ...}` before any input is sent.

Save path rules: the resolved path must be under the user's home directory, `$XDG_RUNTIME_DIR`, the temp directory, or `$XDG_DATA_HOME`. An existing target must be a regular file starting with JPEG or PNG magic bytes (symlinks are resolved first). A `.jpg` / `.jpeg` / `.png` extension that disagrees with `format` is switched. If the path is rejected or the write fails, the daemon falls back to returning base64 in the same field, so clients should check whether the returned string is a path.

### `crop_bounds` and converting crop positions to clicks
When `crop` is used the response includes `crop_bounds` = `{nx, ny, nw, nh}`, the clamped crop in context-normalized units. The crop is placed against the whole context, including any part that is off screen, then cut to the visible screen, so `crop_bounds` is the part actually returned. A crop with nothing on screen is an error, reported before any click or key press happens. For a point at fractions `fx`, `fy` (0-1) across and down the returned image:

```
click_nx = crop_bounds.nx + fx * crop_bounds.nw
click_ny = crop_bounds.ny + fy * crop_bounds.nh
```
Send those values as `nx` / `ny`, in the same operating context the crop was taken in.

### A. Get Desktop State (Visual & Accessibility Tree)
Queries KWin windows, captures the screen, draws window ID badges (`ID: w1`) on visible windows, and extracts accessible interactive nodes.
- **Request**:
  ```json
  {"method": "get_desktop_state", "params": {"include_tree": true, "scale": 1.0, "format": "png", "save_path": "/run/user/1000/plasmallm-driver/state.png"}}
  ```
- **Response** (abridged):
  ```json
  {
    "status": "success",
    "image": "<base64 image or the saved path>",
    "image_format": "png",
    "windows": [
      {
        "title": "Color Clicker",
        "uuid": "w1",
        "minimized": false,
        "active": true,
        "on_current_desktop": true,
        "geometry": {"x": 100, "y": 100, "width": 380, "height": 240},
        "normalized_bounds": {
          "left_nx": 50, "right_nx": 250, "top_ny": 80, "bottom_ny": 280,
          "center_nx": 150, "center_ny": 180
        }
      }
    ],
    "accessibility_tree": [
      {
        "role": "push button",
        "name": "Click Me!",
        "pid": 4242,
        "bounds": {"left_nx": 100, "right_nx": 200, "top_ny": 120, "bottom_ny": 160, "center_nx": 150, "center_ny": 140}
      }
    ],
    "accessibility_tree_error": "",
    "operating_context_uuid": "",
    "operating_context_type": "global",
    "operating_context_generation": 0,
    "focused_item": null,
    "windows_summary": []
  }
  ```
  `accessibility_tree_error` is present only when non-empty. It explains why the tree is empty or partial: AT-SPI unavailable (queries are then suspended for 60 seconds), helper timeout or crash, no window matched the target, output truncated, elements outside the target bounds, or a skipped target. The `plasmashell` and `kwin` processes are **always** skipped (reported as `skipped unsafe AT-SPI target: ...`), because walking them has crashed the panel. Set `PLASMALLM_A11Y_SKIP_APPS` (comma-separated) to skip more.

### B. Operating Context Management
Narrow the capture and accessibility search, and remap coordinate inputs, to one window or one screen region.
- **Window**: `{"method": "set_operating_context", "params": {"uuid": "w1"}}`. Response `{"status": "success", "message": "Operating context set to window UUID w1", ...context fields}`.
- **Region**: `{"method": "set_operating_context", "params": {"region": {"nx": 700, "ny": 0, "nw": 300, "nh": 400}}}`. The region is **screen-relative** 0-1000 (use it for applet popups, menus and panels that KWin does not list as normal windows). Give `uuid` or `region`, not both.
- Do not confuse this with `crop` / `region` on capture commands, which is **context-relative** and affects one image only.
- **Generation**: `operating_context_generation` increases on every change (set, reset, a pinned window moving or resizing, and, for a region, a change in the set of windows overlapping it).
- **Lost**: if the pinned window disappears, the type becomes `lost` and pointer commands return `context_lost` until the context is set or reset again.
- **Failed window query**: if KWin does not answer, `set_operating_context` with `uuid` returns an error with `window_query_failed: true` and leaves the context unchanged.
- **Reset**: `{"method": "reset_context", "params": {}}` returns the global desktop state (same response and options as `get_desktop_state`).

### C. Apply Window Action
```json
{"method": "apply_window_action", "params": {"uuid": "w1", "action": "minimize"}}
```
`action` is one of `minimize`, `maximize`, `restore`, `activate` (raise and focus), `close`, `move_resize` (with `nx`, `ny`, `nw`, `nh`). Window ids are the short `wN` ids only.

### D. Read Selection
Sends `ctrl+c` and reads the clipboard with `wl-paste` (or `xclip` as a fallback). This overwrites the clipboard.
- **Request**: `{"method": "read_selection", "params": {}}`
- **Response**: `{"status": "success", "text": "..."}`. If neither tool works, `text` is `""` and `clipboard_error` lists what failed.

---

## 5. Ending the Session

### Client-initiated
Call `StopSession()` on the interface:
- Returns `true` if the caller owned the session (or there was none), or cancelled its own pending takeover.
- Returns `false` and leaves the session alone if the caller is neither the owner nor the tray indicator. This is an accident guard (so one program does not stop another's session by mistake), not an access control; the owner check uses the caller's PID from the bus.
- The portal session is kept, so the next approved start does not need to re-prompt the portal. Later `ExecuteCommand` calls fail with the authentication error.

### User-initiated
The tray icon's **Disconnect** action calls `StopSession()` from the indicator process, which the daemon accepts.

### Other endings
The session also ends when the owner disconnects from the bus (`client_disconnected`), when the daemon shuts down (`daemon_shutdown`), or when a takeover is approved (`superseded`). All emit `SessionStatusChangedEx(false, reason)`.

---

## 6. Limitations and Security Model Clarifications

- **Two-Layer Consent Model**: The KDE/Wayland portal consent grants capability to the *daemon*; the daemon's own start consent is a second, application-level prompt that names the program asking.
- **Single-Session Constraint**: Only one session at a time, so applications do not inject input concurrently by accident.
- **Single-user bus assumptions**: The caller identity shown in the dialog (executable, script, PID), the whitelist binding, the `StopSession` owner check and the unauthenticated `Terminate` are display and accident guards for a single-user session bus. They are not a security boundary against other processes of the same user. `Terminate` simply exits the daemon (`--terminate` uses it); it is not authenticated.
- **`input_text` Character Boundaries**: relies on the Remote Desktop portal's keysym injection; only standard alphanumeric characters and common shift symbols are supported.
- **Exit code 77**: if the bus name is already owned, the daemon refuses to start and exits 77 (the packaged unit does not restart on it). Use `--terminate` to stop the existing instance.
- **Logging**: output is line-buffered (the unit runs `python3 -u`, and `main()` also sets line buffering for foreground runs) so `journalctl --user -u plasmallm-desktop-driver -f` shows lines promptly. Authorization decisions are logged with the prefix `[Daemon][Auth]` and a short `token_id`, never the token.

---

## 7. Command-line Client Example

`plasmallm-cli` wraps the handshake, the token file and image saving. Output is JSON on stdout; diagnostics go to stderr.

```bash
# Who owns the session? (no authorization needed)
plasmallm-cli info

# Capture the desktop without the accessibility tree, as a full-size PNG saved to the scratch dir
plasmallm-cli state --no-tree --scale 1.0 --format png

# Act on the focused window
plasmallm-cli click 500 400
plasmallm-cli type "Hello from the CLI"
plasmallm-cli key ctrl+s

# Hold one session for several steps (one JSON request per line).
# An operating context only lasts as long as the session, so pin it inside the batch.
printf '%s\n' \
  '{"method": "set_operating_context", "params": {"region": {"nx": 700, "ny": 0, "nw": 300, "nh": 400}}}' \
  '{"method": "get_desktop_state", "params": {"include_tree": false, "crop": {"nx": 0, "ny": 0, "nw": 1000, "nh": 500}}}' \
  '{"method": "click", "params": {"nx": 500, "ny": 250}}' \
  | plasmallm-cli --batch -
```

Notes:
- A one-shot subcommand starts its own session and stops it when it exits; each call re-uses the remembered client token, so only the first call from a new token or executable shows the consent dialog. `--batch FILE` / `--batch -` keeps one session for the whole stream. The operating context is reset when a session ends, so a one-shot `plasmallm-cli context ...` has no effect on the next call; use `--batch` (with `set_operating_context` as a line) whenever steps depend on a context.
- Images go to `$XDG_RUNTIME_DIR/plasmallm-driver` (mode 0700; `--scratch-dir` to change) and responses carry the paths. `--inline-base64` returns base64 instead.
- `--force` requests a takeover; `--token` / `PLASMALLM_CLIENT_TOKEN` override the token file.
- Exit codes: 0 ok, 1 command error or `result: false`, 2 usage error, 3 `busy`, 4 `rate_limited`, 5 `denied` / `timeout` / `superseded` / `portal_failed`. A D-Bus timeout on the start call prints `error_code: "timeout"` and exits 5. When the session is lost mid-run the CLI prints `error_code: "superseded"` with the new owner from `GetSessionInfo` and exits 5.
- There is no `stop` subcommand; the CLI releases the session itself on exit.
- Subcommands: `info`, `state`, `reset`, `click`, `move`, `drag`, `type`, `key`, `fill`, `scroll`, `context`, `window`, `read`, `raw <method> [json-params]`.

If you write your own client in Python, call `StartSessionEx(token, force, timeout=90)` with `dbus-python`, check the first return value, then call `ExecuteCommand(token, json_payload, timeout=90)` and finish with `StopSession()`.
