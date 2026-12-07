# LLM User Guide: Desktop Control & Automation

This guide is designed for LLMs and autonomous agents interacting with a desktop environment using `plasmallm-desktop-driver`. It explains coordinate structures, navigation tools, capture options, operating contexts, and what to do when something goes wrong.

---

## 1. Operating Coordinates

- Mouse and keyboard input emulation coordinates are normalized from `0` to `1000` (representing `(0, 0)` at top-left to `(1000, 1000)` at bottom-right of the target space). Parameters are named `nx` / `ny` (not `cx` / `cy`).
- These coordinates are automatically translated by the driver to the logical screen resolution (e.g. `1920x1200`).
- **Operating Context Mapping**: When an operating context is set (a window, or a screen region; see Section 4.3), coordinates (0-1000) shift to map relative to that context (e.g. `nx=0` is the left edge, `nx=1000` the right edge, `ny=0` the top edge, `ny=1000` the bottom edge). For a window context, clicks and movements adapt if the user moves or resizes the window.

---

## 2. Navigating the Screen: State, Crops and Confirmation Images

To optimize token usage and context window efficiency, do not continually request high-resolution full-screen captures. Instead, use a multi-stage strategy:

```
┌────────────────────────────────────────────────┐
│ 1. Desktop State (get_desktop_state)           │
│    Read window badges, the window list and the │
│    accessibility tree; pick a target           │
│    e.g. nx=400, ny=600                         │
└───────────────────┬────────────────────────────┘
                    │
                    ▼
┌────────────────────────────────────────────────┐
│ 2. Move & Verify (move_mouse nx=400, ny=600)   │
│    Verify alignment via the returned crop      │
└───────────────────┬────────────────────────────┘
                    │
                    ▼
┌────────────────────────────────────────────────┐
│ 3. Execute Interaction                         │
│    Send click/drag/fill_text commands          │
└────────────────────────────────────────────────┘
```

### What each image contains
- **`get_desktop_state`**: the screenshot has **window ID badges** (`ID: w1`, `ID: w2`, ...) drawn at each visible window's top-left corner. It does **not** have a coordinate grid. Use the badges with the `windows` list (each has `normalized_bounds`) and the `accessibility_tree` (each element has `bounds` including `center_nx` / `center_ny`) to choose coordinates. Badges are left off when `crop` is given or `draw_badges` is `false`.
- **Confirmation images**: coordinate-based actions crop around the action and overlay normalized coordinates. `input_text` and `press_key` return a full frame by default. Pass `crop` to capture a specific region.
- **Context crops**: when a window or region context is set, `get_desktop_state` is cropped to the context, so `0` is its left/top edge and `1000` its right/bottom edge.
- **Zoom** for confirmation crops: `"precise"` (about 10% of screen width), `"tight"` (20%) or `"broad"` (33%, default).

---

## 3. Input Emulation Best Practices

### A. Clicking
- **Left Click**: The default interaction for buttons, checkboxes, and menu selection.
- **Double / triple click**: pass `clicks: 2` (or `3`) on `click`.
- **Right Click**: `button: 3`. Opens context menus.
- **Modifiers**: `modifiers: ["ctrl"]` (or a comma-separated string) holds those keys during the click, e.g. ctrl-click.
- **Click at the current pointer**: omit `nx` / `ny` to click where the pointer already is.

### B. Dragging
- **Verify Drag Coordinates**: For a drag, first verify the end coordinate, then verify the start coordinate (call `move_mouse` to it first and check alignment), and finally execute the drag.
- Give either a `path` (at least 2 points) or a destination `dx`/`dy` (an absolute normalized point, not an offset) with an optional start `nx`/`ny` (default: the current pointer position). `modifiers` apply as for `click`.

### C. Keyboard and Text Input
- **Focus First**: Always send a `click` on the text input *before* `input_text`, and verify focus in the returned crop.
- **Form Submission**: After typing, send `press_key` with `"enter"`, or click the form button.
- **Clearing Fields**: Click the box, then `press_key` `"ctrl+a"` followed by `"delete"`.
- **Compound `fill_text`**: One command that clicks, optionally clears (`clear_first`, default true) and types.

### D. Common Shortcuts
Combine keys with `+` in lowercase:
- Copy: `"ctrl+c"`, Paste: `"ctrl+v"`, Undo: `"ctrl+z"`
- Tab switching: `"ctrl+pagedown"` / `"ctrl+pageup"` (the key names are `pageup` and `pagedown`, not `pgup` / `pgdown`)

### E. Scrolling
`scroll` takes `direction` of `up`, `down`, `left` or `right`, and `amount` in ticks. If you give `nx` / `ny` the pointer moves there first. Scroll returns no confirmation image; call `get_desktop_state` (optionally with `settle_ms`) to see the result.

### F. Reading selected text
`read_selection` sends `ctrl+c` to the focused window and returns the clipboard as `text`. It overwrites the clipboard. It needs `wl-paste` (package `wl-clipboard`) or `xclip` installed; if neither works, you get `"text": ""` plus a `clipboard_error` field (see Troubleshooting).

---

## 4. Capture Options, Saved Images and Contexts

### 4.1 Optional capture parameters

These are optional on `get_desktop_state`, `reset_context` and every command that returns a confirmation image (`click`, `move_mouse`, `drag`, `fill_text`, `input_text`, `press_key`). `scale`, `format`, `quality` and `settle_ms` apply to `scroll` where noted below. Omit them all to get the default behavior. Invalid values (unknown `format`, non-numeric `scale`, empty `crop`) return an error before any input is sent.

| Parameter | Meaning |
|---|---|
| `scale` | Resize factor, clamped to 0.25 to 1.0. **Default is 0.5**, applied after the display scale factor, so a default frame is half size. `scale: 1.0` gives a full-size frame. |
| `native_dpi` | `true` skips the display scale-factor reduction and keeps physical pixels (then `scale` applies to those). |
| `format` | `"jpeg"` (default; `"jpg"` accepted) or `"png"`. Use `png` with `scale: 1.0` when you must read small text. |
| `quality` | JPEG quality 1 to 100. Ignored for PNG. |
| `crop` (alias `region`) | `{nx, ny, nw, nh}` or `{left_nx, top_ny, right_nx, bottom_ny}`, in 0-1000 units **relative to the current context** (or the screen if there is none). See 4.3. |
| `settle_ms` | Wait before capturing, 0 to 10000. Defaults: `get_desktop_state` 0, input commands 500 (150 for `move_mouse`), `scroll` 0. |
| `draw_badges` | `false` removes window ID badges from `get_desktop_state`. |
| `zoom` | Confirmation crop size: `precise`, `tight`, `broad`. |
| `save_path` / `save_paths` | Write the image to a file and return the path instead of base64. See 4.2. |

Responses that carry an image include `image_format` (`"jpeg"` or `"png"`) and, when `crop` was used, `crop_bounds` (the crop as clamped, in context units).

### 4.2 Saved images

If the caller passes `save_path` (single image, used by `get_desktop_state` / `reset_context`) or `save_paths` (a list, used by the confirmation commands), the driver writes the file and returns the **path** in the same field that would otherwise hold base64 (`image` or `images[]`). The path must be under your home directory, `$XDG_RUNTIME_DIR`, the temp directory or `$XDG_DATA_HOME`; an existing file is only overwritten if it already holds a JPEG or PNG. A `.jpg` / `.png` extension that disagrees with `format` is swapped to match. If the path is rejected or the write fails, the driver falls back to base64, so check whether the returned string is a path or image data.

### 4.3 Operating contexts: window vs region

`set_operating_context` accepts **one** of:
- `uuid`: a window short id such as `"w1"` from `windows`.
- `region`: `{nx, ny, nw, nh}` in **screen-relative** 0-1000 units. Use this for things KWin does not list as a normal window: applet popups, menus, panels.

Do not confuse the two region-like inputs:
- `set_operating_context.region` is **screen-relative**. It changes what `nx`/`ny` mean for all later commands, until you call `reset_context` or set another context.
- `crop` / `region` on a capture command is **context-relative**. It only trims one image; it does not change what coordinates mean for clicks.

Converting a position in a cropped image back to a click: if the response had `crop_bounds` `{nx, ny, nw, nh}` and the target is at fractions `fx`, `fy` (0 to 1) across and down the image, then

```
click_nx = crop_bounds.nx + fx * crop_bounds.nw
click_ny = crop_bounds.ny + fy * crop_bounds.nh
```

These are in the same context units as other commands, so send them as `nx` / `ny` unchanged.

Every success response carries `operating_context_uuid`, `operating_context_type` (`"global"`, `"window"`, `"region"` or `"lost"`), `operating_context_geometry` and `operating_context_generation`. The generation goes up whenever the context changes (set, reset, window moved, or the windows overlapping a region changed).

Staleness guards on pointer commands (`click`, `move_mouse`, `drag`, `fill_text`, `scroll`):
- `expected_generation`: pass the generation from your last look. If it differs the command is refused with `error_code: "stale_context"` and nothing is clicked.
- `strict_context: true`: refuse with `stale_context` if the context geometry changed since the previous command.
- Without those, a success carries `context_geometry_changed: true` when the geometry changed, so you know your last image may be out of date.
- If the window you pinned closes, the context becomes `"lost"` and pointer commands fail with `error_code: "context_lost"` until you call `set_operating_context` or `reset_context`. This does not heal on its own, even if the window reappears.

---

## 5. Execution Workflow & Safety

1. **Look Before You Click**: Call `move_mouse` to place the pointer first and inspect the returned crop before clicking.
2. **Handle Latency & Animations**: Input commands wait `settle_ms` (default 500 ms) before capturing. Raise it for slow UIs.
3. **Recover from Missed Clicks**: If a click fails to trigger the expected response, check whether the window lost focus. Click the title bar, then retry.
4. **Immediate Confirmation Images**: Every input command (`click`, `move_mouse`, `drag`, `fill_text`, `input_text`, `press_key`) returns `"images"`: a list with one confirmation image on success (base64, or a path if you passed `save_paths`).
5. **Automatic State Tracking**: All successful commands include `windows_summary`, the operating context fields from 4.3, and `focused_item` (from the accessibility tree). If the window query failed, `windows_summary` is `[]` and `window_query_failed: true` is set; do not read that as "no windows".

### Workflow-Level Failure Recovery
If the screen state becomes ambiguous, a window closes unexpectedly, or visual context is lost, **do not guess coordinates**. Request a fresh state (`{"method": "get_desktop_state", "params": {"include_tree": true}}`) to reorient.

---

## 6. Limitations

- **Single-Session Constraint**: Only one active session is permitted at a time, so multiple applications do not inject input concurrently by accident. This is a convenience guard for a single-user desktop, not a security boundary.
- **`input_text` Character Boundaries**: `input_text` relies on the Wayland Remote Desktop portal and only supports standard alphanumeric characters and common shift symbols. It cannot inject arbitrary Unicode or complex localized characters.
- **Accessibility tree**: the tree never includes `plasmashell` (the panel and desktop shell) or `kwin`, by design, and is often partial or missing. See Troubleshooting.

---

## 7. LLM Tool Schemas

To allow LLMs to directly invoke these functions as structured tool calls, client applications should expose the following JSON schema definitions to their models. The capture options from 4.1 (`scale`, `native_dpi`, `format`, `quality`, `crop`, `settle_ms`, `save_path`/`save_paths`) are shared; they are listed once under `get_desktop_state` and `click` and apply the same way to the other image-returning commands.

```json
[
  {
    "name": "move_mouse",
    "description": "Move the mouse pointer to the specified normalized coordinate and receive a close crop screenshot.",
    "parameters": {
      "type": "object",
      "properties": {
        "nx": {"type": "number", "description": "Normalized X coordinate (0-1000, relative to the operating context)"},
        "ny": {"type": "number", "description": "Normalized Y coordinate (0-1000, relative to the operating context)"},
        "zoom": {"type": "string", "description": "Zoom level for confirmation crop. Defaults to 'broad'.", "enum": ["broad", "tight", "precise"]},
        "scale": {"type": "number", "description": "Resize factor 0.25-1.0 (default 0.5)"},
        "native_dpi": {"type": "boolean"},
        "format": {"type": "string", "enum": ["jpeg", "png"]},
        "quality": {"type": "integer", "description": "JPEG quality 1-100"},
        "crop": {"type": "object", "description": "Context-relative crop {nx, ny, nw, nh} (0-1000); replaces the automatic confirmation crop"},
        "settle_ms": {"type": "integer", "description": "Wait before capture, 0-10000 (default 150 for move_mouse)"},
        "save_paths": {"type": "array", "items": {"type": "string"}, "description": "Write the confirmation image here and return the path"},
        "expected_generation": {"type": "integer", "description": "Refuse with stale_context if the operating context generation differs"},
        "strict_context": {"type": "boolean", "description": "Refuse with stale_context if the context geometry changed since the previous command"}
      },
      "required": ["nx", "ny"]
    }
  },
  {
    "name": "click",
    "description": "Emulate pointer click at the specified normalized coordinate (or at the current pointer position if nx/ny are omitted).",
    "parameters": {
      "type": "object",
      "properties": {
        "nx": {"type": "number", "description": "Normalized X coordinate (0-1000)"},
        "ny": {"type": "number", "description": "Normalized Y coordinate (0-1000)"},
        "button": {"type": "integer", "description": "Button to click (1: Left, 2: Middle, 3: Right)", "default": 1},
        "clicks": {"type": "integer", "description": "Number of clicks (2 = double click)", "default": 1},
        "modifiers": {"type": "array", "items": {"type": "string"}, "description": "Keys held during the click, e.g. [\"ctrl\"]"},
        "zoom": {"type": "string", "enum": ["broad", "tight", "precise"]},
        "scale": {"type": "number", "description": "Resize factor 0.25-1.0 (default 0.5)"},
        "native_dpi": {"type": "boolean"},
        "format": {"type": "string", "enum": ["jpeg", "png"]},
        "quality": {"type": "integer"},
        "crop": {"type": "object", "description": "Context-relative crop {nx, ny, nw, nh} (0-1000)"},
        "settle_ms": {"type": "integer", "description": "Wait before capture, 0-10000 (default 500)"},
        "save_paths": {"type": "array", "items": {"type": "string"}},
        "expected_generation": {"type": "integer"},
        "strict_context": {"type": "boolean"}
      }
    }
  },
  {
    "name": "drag",
    "description": "Emulate click, hold, drag along a path, and release.",
    "parameters": {
      "type": "object",
      "properties": {
        "path": {
          "type": "array",
          "items": {
            "type": "object",
            "properties": {
              "nx": {"type": "number"},
              "ny": {"type": "number"}
            },
            "required": ["nx", "ny"]
          },
          "description": "Array of at least 2 normalized coordinates (0-1000). Alternatively give nx/ny plus dx/dy."
        },
        "nx": {"type": "number", "description": "Start X when using dx/dy instead of path"},
        "ny": {"type": "number", "description": "Start Y when using dx/dy instead of path"},
        "dx": {"type": "number", "description": "Normalized X destination when using dx/dy instead of path"},
        "dy": {"type": "number", "description": "Normalized Y destination when using dx/dy instead of path"},
        "button": {"type": "integer", "description": "Button to hold (1: Left, 2: Middle, 3: Right)", "default": 1},
        "interpolation": {"type": "string", "enum": ["linear", "bezier"], "default": "linear"},
        "modifiers": {"type": "array", "items": {"type": "string"}},
        "zoom": {"type": "string", "enum": ["broad", "tight", "precise"]},
        "scale": {"type": "number"},
        "format": {"type": "string", "enum": ["jpeg", "png"]},
        "quality": {"type": "integer"},
        "crop": {"type": "object"},
        "settle_ms": {"type": "integer"},
        "save_paths": {"type": "array", "items": {"type": "string"}},
        "expected_generation": {"type": "integer"},
        "strict_context": {"type": "boolean"}
      }
    }
  },
  {
    "name": "fill_text",
    "description": "Click at coordinates, focus, optionally clear the field, and type text.",
    "parameters": {
      "type": "object",
      "properties": {
        "nx": {"type": "number", "description": "Normalized X coordinate (0-1000)"},
        "ny": {"type": "number", "description": "Normalized Y coordinate (0-1000)"},
        "text": {"type": "string", "description": "Text to type"},
        "clear_first": {"type": "boolean", "description": "Clear field before typing", "default": true},
        "settle_ms": {"type": "integer"},
        "save_paths": {"type": "array", "items": {"type": "string"}},
        "expected_generation": {"type": "integer"},
        "strict_context": {"type": "boolean"}
      },
      "required": ["nx", "ny", "text"]
    }
  },
  {
    "name": "input_text",
    "description": "Type text at the current cursor position.",
    "parameters": {
      "type": "object",
      "properties": {
        "text": {"type": "string", "description": "Text to type"},
        "settle_ms": {"type": "integer"},
        "save_paths": {"type": "array", "items": {"type": "string"}}
      },
      "required": ["text"]
    }
  },
  {
    "name": "press_key",
    "description": "Trigger a key combination (e.g., 'ctrl+c', 'pagedown').",
    "parameters": {
      "type": "object",
      "properties": {
        "key": {"type": "string", "description": "Key combination to press"},
        "settle_ms": {"type": "integer"},
        "save_paths": {"type": "array", "items": {"type": "string"}}
      },
      "required": ["key"]
    }
  },
  {
    "name": "get_desktop_state",
    "description": "Capture a screenshot (with window ID badges) and query KWin window lists and the accessibility tree.",
    "parameters": {
      "type": "object",
      "properties": {
        "include_tree": {"type": "boolean", "description": "Query and include the interactive accessibility tree. Defaults to true."},
        "scale": {"type": "number", "description": "Resize factor 0.25-1.0. Default 0.5; use 1.0 with format png to read small text."},
        "native_dpi": {"type": "boolean", "description": "Keep physical pixels instead of reducing by the display scale factor"},
        "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
        "quality": {"type": "integer", "description": "JPEG quality 1-100"},
        "crop": {"type": "object", "description": "Context-relative crop {nx, ny, nw, nh} (0-1000); alias: region. Response includes crop_bounds."},
        "settle_ms": {"type": "integer", "description": "Wait before capture, 0-10000 (default 0)"},
        "draw_badges": {"type": "boolean", "description": "Draw window ID badges (default true; skipped when crop is set)"},
        "save_path": {"type": "string", "description": "Write the image here and return the path in 'image'"}
      }
    }
  },
  {
    "name": "set_operating_context",
    "description": "Narrow coordinate scaling and crops to a window or a screen region. Give uuid or region, not both.",
    "parameters": {
      "type": "object",
      "properties": {
        "uuid": {"type": "string", "description": "Short client-facing window UUID (e.g., 'w1', 'w2')"},
        "region": {
          "type": "object",
          "description": "Screen-relative region (0-1000 of the whole screen) for popups, menus and panels that are not normal windows",
          "properties": {
            "nx": {"type": "number"}, "ny": {"type": "number"},
            "nw": {"type": "number"}, "nh": {"type": "number"}
          },
          "required": ["nx", "ny", "nw", "nh"]
        }
      }
    }
  },
  {
    "name": "reset_context",
    "description": "Reset the operating context (also clears a lost context) and return the global desktop state. Accepts the same capture options as get_desktop_state.",
    "parameters": {
      "type": "object",
      "properties": {
        "include_tree": {"type": "boolean"},
        "scale": {"type": "number"},
        "format": {"type": "string", "enum": ["jpeg", "png"]},
        "save_path": {"type": "string"}
      }
    }
  },
  {
    "name": "scroll",
    "description": "Emulate mouse wheel scroll, moving the pointer to nx/ny first if given.",
    "parameters": {
      "type": "object",
      "properties": {
        "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "default": "down"},
        "amount": {"type": "integer", "description": "Number of scroll ticks", "default": 1},
        "nx": {"type": "number", "description": "Normalized X coordinate (0-1000)"},
        "ny": {"type": "number", "description": "Normalized Y coordinate (0-1000)"},
        "settle_ms": {"type": "integer", "description": "Wait after scrolling, 0-10000 (default 0)"},
        "expected_generation": {"type": "integer"},
        "strict_context": {"type": "boolean"}
      }
    }
  },
  {
    "name": "apply_window_action",
    "description": "Safely apply window manager actions (minimize, maximize, restore, activate, close, move_resize) on KWin windows.",
    "parameters": {
      "type": "object",
      "properties": {
        "uuid": {"type": "string", "description": "Window UUID (e.g. 'w1')"},
        "action": {"type": "string", "enum": ["minimize", "maximize", "restore", "activate", "close", "move_resize"]},
        "nx": {"type": "number", "description": "Normalized X coordinate for move_resize"},
        "ny": {"type": "number", "description": "Normalized Y coordinate for move_resize"},
        "nw": {"type": "number", "description": "Normalized width for move_resize"},
        "nh": {"type": "number", "description": "Normalized height for move_resize"}
      },
      "required": ["uuid", "action"]
    }
  },
  {
    "name": "read_selection",
    "description": "Copy the current selection (sends ctrl+c, overwriting the clipboard) and return it as text. Needs wl-paste or xclip.",
    "parameters": {
      "type": "object",
      "properties": {}
    }
  }
]
```

---

## 8. Troubleshooting

### Session did not start (`StartSessionEx` reasons)
A failed start returns a `reason` string (and a JSON `detail`). `plasmallm-cli` prints it as `error_code`.

| Reason | Meaning and what to do |
|---|---|
| `denied` | The user clicked Deny or cancelled the KDE share prompt, the consent dialog could not open (for example PySide6/PyQt6 missing), or the caller could not be identified. Ask the user; repeating at once is rate limited. |
| `timeout` | Nobody answered the consent dialog within **60 seconds**. Ask the user to be at the screen, then retry. |
| `rate_limited` | The same executable and script was denied, timed out or was taken over in the last 5 seconds. `detail.retry_after_s` says how long to wait. |
| `busy` | Another client owns the session (or one is pending). `detail` has `owner_name`, `owner_pid`, `started` and `pending`. Do not retry in a loop. Retry with `force` only if replacing that client is the intent; the user is then asked to approve the takeover. |
| `superseded` | While your request was waiting, a forced request from another client was approved and replaced you. |
| `portal_failed` | The desktop portal failed to set up screen sharing or remote input, or a portal step timed out. |
| `stopped` | The session was stopped (by you, the tray icon, daemon shutdown or your disconnect) before it finished starting. |

Remember the wait: the start call only returns after consent **and** portal setup, so set the client timeout to at least 90 seconds. A previously approved client with the same token, executable, and reported script can skip the consent dialog when no client owns the session. A forced takeover always requires consent.

### Who owns the session? (`GetSessionInfo` / `plasmallm-cli info`)
`plasmallm-cli info` (no authorization needed) prints `{"active", "owner_name", "owner_pid", "started", "token_id"}`. `owner_name` may be filled while `active` is still `false` (consent pending). If your command fails with "Not authenticated or session inactive", call this to find out whether the session ended or someone took it over. The CLI does this for you and reports `error_code: "superseded"` with a `session_info` block.

### Images look too small or blurry
Default captures are **half size** (`scale` 0.5, applied after the display scale factor) and JPEG. To read fine print, request `"scale": 1.0` with `"format": "png"`, or crop to the area with `crop` instead of capturing the full screen. Crops keep their pixel size unless you pass `scale`.

### `accessibility_tree_error`
When the tree is empty or partial, `get_desktop_state` / `reset_context` add `accessibility_tree_error` with the reason, for example AT-SPI unavailable (suspended for 60 seconds after a failure), a query timeout, no matching window, output truncated, or elements found outside the target bounds. An empty tree with no error means the window simply exposes nothing.

The tree **never walks `plasmashell` or `kwin`**, whatever you ask; the error then reads `skipped unsafe AT-SPI target: ...`. For panel widgets, popups and menus, use the screenshot instead: `set_operating_context` with a screen `region` around the popup, then `get_desktop_state` with `format: "png"` (and `scale: 1.0` if you need detail) and read the coordinates from the image.

### `context_lost` and `stale_context`
- `context_lost`: the pinned window is gone. It stays lost until you call `set_operating_context` or `reset_context`. Re-read `get_desktop_state`.
- `stale_context`: your `expected_generation` is out of date, or `strict_context` caught a geometry change. Get a fresh `get_desktop_state`, read the new `operating_context_generation`, and retry.

### `read_selection` returns empty text
The response has `clipboard_error` when `wl-paste` and `xclip` both failed. Install `wl-clipboard` (Wayland) or `xclip`. An empty `text` without `clipboard_error` means nothing was selected or the app did not copy.

### Command-line client (`plasmallm-cli`)
`plasmallm-cli` is a ready-made client; each call prints JSON to stdout and diagnostics to stderr.

- Images are saved to a scratch directory (`$XDG_RUNTIME_DIR/plasmallm-driver`, mode 0700, or `--scratch-dir`) and the response gives file paths. Add `--inline-base64` to get base64 instead.
- A one-shot call starts and stops its own session. For many steps use `--batch FILE` (or `--batch -` for stdin) with one JSON request per line, such as `{"method": "click", "params": {"nx": 500, "ny": 500}}`; the session is held for the whole stream and one JSON response is printed per line. An operating context lasts only as long as its session, so a one-shot `plasmallm-cli context ...` does not carry over to the next call; put `set_operating_context` inside the batch.
- Exit codes: 0 ok, 1 command error, 2 usage error, 3 busy, 4 rate limited, 5 denied / timeout / superseded / portal failed.
- `--force` asks for a takeover of another client's session (the user is asked to approve).

Examples:

```bash
plasmallm-cli info
plasmallm-cli state --no-tree --scale 1.0 --format png
plasmallm-cli click 500 400 --clicks 2
plasmallm-cli read
```
