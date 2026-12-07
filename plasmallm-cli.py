#!/usr/bin/env python3
"""
plasmallm-cli.py
SPDX-FileCopyrightText: 2026 Joshua Roman
SPDX-License-Identifier: GPL-2.0-or-later

Command-line client for the PlasmaLLM Desktop Driver D-Bus service.
Outputs strict JSON / JSONL to stdout and diagnostics to stderr.
"""

import argparse
import json
import os
import secrets
import signal
import sys
import tempfile
from typing import Any, Dict, List, Optional, TextIO, Tuple

BUS_NAME = "com.joshuaroman.plasmallm.DesktopDriver"
OBJ_PATH = "/com/joshuaroman/plasmallm/DesktopDriver"
INTERFACE = "com.joshuaroman.plasmallm.DesktopDriver"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_BUSY = 3
EXIT_RATE_LIMITED = 4
EXIT_AUTH_FAILED = 5

SINGLE_IMAGE_METHODS = ("get_desktop_state", "reset_context")
CONFIRM_IMAGE_METHODS = (
    "click",
    "move",
    "move_mouse",
    "drag",
    "fill_text",
    "input_text",
    "press_key",
)


def default_token_path() -> str:
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "plasmallm-desktop-driver", "client_token")


def load_or_create_client_token(
    explicit_token: str = "", token_path: Optional[str] = None
) -> str:
    """Return the caller's persistent client token, creating it 0600 on first run."""
    if explicit_token:
        return explicit_token
    env_token = os.environ.get("PLASMALLM_CLIENT_TOKEN", "")
    if env_token:
        return env_token

    path = os.path.abspath(os.path.expanduser(token_path or default_token_path()))

    def read_token():
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read().strip()
        if not token:
            raise ValueError(f"Client token file is empty: {path}")
        return token

    try:
        return read_token()
    except FileNotFoundError:
        pass

    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    token = secrets.token_urlsafe(32)
    tmp_path = os.path.join(parent, f".client_token.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return read_token()
    finally:
        os.unlink(tmp_path)
    return token


def resolve_scratch_dir(scratch_dir: Optional[str] = None, create: bool = True) -> str:
    """Return the per-user scratch directory (0700), creating it if requested."""
    if scratch_dir:
        path = os.path.abspath(os.path.expanduser(scratch_dir))
    else:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            path = os.path.join(runtime_dir, "plasmallm-driver")
        else:
            path = os.path.join(tempfile.gettempdir(), f"plasmallm-driver-{os.getuid()}")
    if create:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def inject_save_paths(
    method: str,
    params: Optional[Dict[str, Any]],
    scratch_dir: str,
    inline_base64: bool = False,
    seq: int = 1,
) -> Dict[str, Any]:
    """Attach scratch save_path/save_paths matching requested format unless inline-base64."""
    out = dict(params or {})
    if inline_base64:
        return out
    fmt = str(out.get("format", "jpeg")).strip().lower()
    ext = ".png" if fmt == "png" else ".jpg"
    stem = f"{method}-{os.getpid()}-{seq}{ext}"
    if method in SINGLE_IMAGE_METHODS:
        if not out.get("save_path"):
            out["save_path"] = os.path.join(scratch_dir, stem)
    elif method in CONFIRM_IMAGE_METHODS:
        if not out.get("save_paths"):
            out["save_paths"] = [os.path.join(scratch_dir, stem)]
    return out


def parse_crop_arg(raw: str) -> Dict[str, float]:
    """Parse a crop/region argument from JSON or 'nx,ny,nw,nh'."""
    text = raw.strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("crop JSON must be an object")
        return parsed
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError("crop/region must be JSON or 'nx,ny,nw,nh'")
    nx, ny, nw, nh = (float(p) for p in parts)
    return {"nx": nx, "ny": ny, "nw": nw, "nh": nh}


def reason_to_exit_code(reason: str) -> int:
    if reason == "busy":
        return EXIT_BUSY
    if reason == "rate_limited":
        return EXIT_RATE_LIMITED
    return EXIT_AUTH_FAILED


def format_takeover_error(session_info: Optional[Tuple[Any, ...]]) -> Dict[str, Any]:
    if session_info is not None:
        active, owner_name, owner_pid, started, token_id = session_info
        owner_str = str(owner_name)
        pid_int = int(owner_pid)
        if bool(active) and owner_str:
            msg = f"Session ended or was taken over by {owner_str} (PID {pid_int})"
        elif owner_str:
            msg = f"Session inactive; current owner is {owner_str} (PID {pid_int})"
        else:
            msg = "Session ended or is no longer active"
        return {
            "status": "error",
            "error_code": "superseded",
            "message": msg,
            "session_info": {
                "active": bool(active),
                "owner_name": owner_str,
                "owner_pid": pid_int,
                "started": int(started),
                "token_id": str(token_id),
            },
        }
    return {
        "status": "error",
        "error_code": "superseded",
        "message": "Not authenticated or session inactive",
    }


def _add_global_flags(parser: argparse.ArgumentParser, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--force",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Request takeover via StartSessionEx(force=True)",
    )
    parser.add_argument(
        "--token",
        default=argparse.SUPPRESS if suppress_defaults else "",
        help="Client token (overrides PLASMALLM_CLIENT_TOKEN and client_token file)",
    )
    parser.add_argument(
        "--scratch-dir",
        default=d,
        help="Scratch directory for auto-saved screenshots (default: $XDG_RUNTIME_DIR/plasmallm-driver)",
    )
    parser.add_argument(
        "--inline-base64",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Return images inline as base64 instead of saving to scratch files",
    )


def _add_capture_flags(parser: argparse.ArgumentParser, include_state_flags: bool = False) -> None:
    parser.add_argument("--scale", type=float, default=None, help="Scale factor (0.25-1.0)")
    parser.add_argument("--native-dpi", action="store_true", help="Capture unscaled physical pixels")
    parser.add_argument("--format", dest="fmt", choices=["jpeg", "jpg", "png"], default=None)
    parser.add_argument("--quality", type=int, default=None, help="JPEG quality (1-100)")
    parser.add_argument("--settle-ms", type=int, default=None, help="Post-action settle wait in ms")
    parser.add_argument("--crop", default=None, help="Crop box as 'nx,ny,nw,nh' or JSON object")
    if include_state_flags:
        parser.add_argument("--no-badges", action="store_true", help="Disable window ID badges")
        parser.add_argument("--save-path", default=None, help="Explicit output image path")
    else:
        parser.add_argument("--zoom", choices=["broad", "tight"], default=None)
        parser.add_argument("--save-paths", nargs="+", default=None, help="Explicit confirmation paths")


def _add_context_guard_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--expected-generation", type=int, default=None)
    parser.add_argument("--strict-context", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    epilog = (
        "Batch mode (--batch <file|->):\n"
        "  Holds one authorized session for the full stream. Write one JSON object per line:\n"
        '    {"method": "get_desktop_state", "params": {"include_tree": false}}\n'
        '    {"method": "click", "params": {"nx": 500, "ny": 500}}\n'
        "  Writes one JSON response per line to stdout.\n\n"
        "Exit codes:\n"
        "  0  ok\n"
        "  1  command or runtime error\n"
        "  2  usage error\n"
        "  3  busy (another client owns the session; use --force to request takeover)\n"
        "  4  rate_limited (cooldown active after recent denial/timeout/supersession)\n"
        "  5  denied / timeout / superseded / portal_failed"
    )
    parser = argparse.ArgumentParser(
        prog="plasmallm-cli",
        description="CLI client for the PlasmaLLM Desktop Driver.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_global_flags(parser, suppress_defaults=False)
    parser.add_argument(
        "--batch",
        metavar="FILE_OR_DASH",
        default=None,
        help="Run a single session over JSON lines from FILE or '-' for stdin",
    )

    global_parent = argparse.ArgumentParser(add_help=False)
    _add_global_flags(global_parent, suppress_defaults=True)

    sub = parser.add_subparsers(dest="command", metavar="SUBCOMMAND")

    p_info = sub.add_parser("info", parents=[global_parent], help="Query active session status (no auth)")
    p_info.set_defaults(command="info")

    p_state = sub.add_parser("state", parents=[global_parent], help="Capture desktop state and tree")
    p_state.add_argument("--no-tree", action="store_true", help="Skip accessibility tree")
    _add_capture_flags(p_state, include_state_flags=True)

    p_reset = sub.add_parser("reset", parents=[global_parent], help="Reset context to global and capture state")
    p_reset.add_argument("--no-tree", action="store_true", help="Skip accessibility tree")
    _add_capture_flags(p_reset, include_state_flags=True)

    p_click = sub.add_parser("click", parents=[global_parent], help="Click at normalized coordinates")
    p_click.add_argument("nx", nargs="?", type=float, default=None)
    p_click.add_argument("ny", nargs="?", type=float, default=None)
    p_click.add_argument("--nx", dest="nx_opt", type=float, default=None)
    p_click.add_argument("--ny", dest="ny_opt", type=float, default=None)
    p_click.add_argument("--button", type=int, default=1)
    p_click.add_argument("--clicks", type=int, default=1)
    p_click.add_argument("--modifiers", nargs="+", default=None)
    _add_capture_flags(p_click)
    _add_context_guard_flags(p_click)

    p_move = sub.add_parser("move", parents=[global_parent], help="Move pointer to normalized coordinates")
    p_move.add_argument("nx", nargs="?", type=float, default=None)
    p_move.add_argument("ny", nargs="?", type=float, default=None)
    p_move.add_argument("--nx", dest="nx_opt", type=float, default=None)
    p_move.add_argument("--ny", dest="ny_opt", type=float, default=None)
    _add_capture_flags(p_move)
    _add_context_guard_flags(p_move)

    p_drag = sub.add_parser("drag", parents=[global_parent], help="Drag pointer across normalized coordinates")
    p_drag.add_argument("--nx", type=float, default=None)
    p_drag.add_argument("--ny", type=float, default=None)
    p_drag.add_argument("--dx", type=float, default=None)
    p_drag.add_argument("--dy", type=float, default=None)
    p_drag.add_argument("--path", default=None, help="JSON array of {nx, ny} points")
    p_drag.add_argument("--button", type=int, default=1)
    p_drag.add_argument("--interpolation", choices=["linear", "bezier"], default="linear")
    p_drag.add_argument("--modifiers", nargs="+", default=None)
    _add_capture_flags(p_drag)
    _add_context_guard_flags(p_drag)

    p_type = sub.add_parser("type", parents=[global_parent], help="Type text into focused window")
    p_type.add_argument("text", help="Text to type")
    _add_capture_flags(p_type)

    p_key = sub.add_parser("key", parents=[global_parent], help="Press a key or key combo")
    p_key.add_argument("key", help="Key name or chord (e.g. Return, ctrl+c)")
    _add_capture_flags(p_key)

    p_fill = sub.add_parser("fill", parents=[global_parent], help="Click, optionally clear, and type text")
    p_fill.add_argument("text", help="Text to fill")
    p_fill.add_argument("--nx", type=float, default=None)
    p_fill.add_argument("--ny", type=float, default=None)
    p_fill.add_argument("--no-clear", action="store_true", help="Do not send ctrl+a + Delete first")
    _add_capture_flags(p_fill)
    _add_context_guard_flags(p_fill)

    p_scroll = sub.add_parser("scroll", parents=[global_parent], help="Scroll at pointer or coordinate")
    p_scroll.add_argument("direction", nargs="?", choices=["up", "down", "left", "right"], default="down")
    p_scroll.add_argument("--amount", type=int, default=1)
    p_scroll.add_argument("--nx", type=float, default=None)
    p_scroll.add_argument("--ny", type=float, default=None)
    p_scroll.add_argument("--settle-ms", type=int, default=None)
    _add_context_guard_flags(p_scroll)

    p_context = sub.add_parser("context", parents=[global_parent], help="Set window or region operating context")
    ctx_group = p_context.add_mutually_exclusive_group(required=True)
    ctx_group.add_argument("--uuid", default=None, help="Window short ID (e.g. w1)")
    ctx_group.add_argument("--region", default=None, help="Screen region as 'nx,ny,nw,nh' or JSON")

    p_window = sub.add_parser("window", parents=[global_parent], help="Apply window action via KWin")
    p_window.add_argument("uuid", help="Window short ID (e.g. w1)")
    p_window.add_argument("action", choices=["minimize", "maximize", "restore", "activate", "close", "move_resize"])
    p_window.add_argument("--nx", type=float, default=None)
    p_window.add_argument("--ny", type=float, default=None)
    p_window.add_argument("--nw", type=float, default=None)
    p_window.add_argument("--nh", type=float, default=None)

    sub.add_parser("read", parents=[global_parent], help="Copy selection and read clipboard")

    p_raw = sub.add_parser("raw", parents=[global_parent], help="Send an arbitrary JSON-RPC method")
    p_raw.add_argument("method", help="Driver JSON-RPC method name")
    p_raw.add_argument("params", nargs="?", default="{}", help="JSON object of parameters")

    return parser


def _collect_capture_params(args: argparse.Namespace) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if getattr(args, "scale", None) is not None:
        params["scale"] = args.scale
    if getattr(args, "native_dpi", False):
        params["native_dpi"] = True
    if getattr(args, "fmt", None) is not None:
        params["format"] = args.fmt
    if getattr(args, "quality", None) is not None:
        params["quality"] = args.quality
    if getattr(args, "settle_ms", None) is not None:
        params["settle_ms"] = args.settle_ms
    if getattr(args, "crop", None) is not None:
        params["crop"] = parse_crop_arg(args.crop)
    if getattr(args, "no_badges", False):
        params["draw_badges"] = False
    if getattr(args, "save_path", None) is not None:
        params["save_path"] = args.save_path
    if getattr(args, "save_paths", None) is not None:
        params["save_paths"] = args.save_paths
    if getattr(args, "zoom", None) is not None:
        params["zoom"] = args.zoom
    if getattr(args, "expected_generation", None) is not None:
        params["expected_generation"] = args.expected_generation
    if getattr(args, "strict_context", False):
        params["strict_context"] = True
    return params


def _resolve_xy(args: argparse.Namespace, required: bool = False) -> Tuple[Optional[float], Optional[float]]:
    nx = args.nx_opt if args.nx_opt is not None else args.nx
    ny = args.ny_opt if args.ny_opt is not None else args.ny
    if (nx is None) != (ny is None):
        raise ValueError("both nx and ny must be provided together")
    if required and (nx is None or ny is None):
        raise ValueError("nx and ny are required")
    return nx, ny


def build_command(args: argparse.Namespace) -> Tuple[str, Dict[str, Any]]:
    cmd = args.command
    if cmd in ("state", "reset"):
        params = _collect_capture_params(args)
        if args.no_tree:
            params["include_tree"] = False
        return ("get_desktop_state" if cmd == "state" else "reset_context"), params

    if cmd == "click":
        params = _collect_capture_params(args)
        nx, ny = _resolve_xy(args, required=False)
        if nx is not None and ny is not None:
            params["nx"] = nx
            params["ny"] = ny
        params["button"] = args.button
        params["clicks"] = args.clicks
        if args.modifiers:
            params["modifiers"] = args.modifiers
        return "click", params

    if cmd == "move":
        params = _collect_capture_params(args)
        nx, ny = _resolve_xy(args, required=True)
        params["nx"] = nx
        params["ny"] = ny
        return "move_mouse", params

    if cmd == "drag":
        params = _collect_capture_params(args)
        if args.path is not None:
            parsed_path = json.loads(args.path)
            if not isinstance(parsed_path, list):
                raise ValueError("--path must be a JSON array")
            params["path"] = parsed_path
        elif args.dx is not None and args.dy is not None:
            params["dx"] = args.dx
            params["dy"] = args.dy
            if (args.nx is None) != (args.ny is None):
                raise ValueError("--nx and --ny must be provided together")
            if args.nx is not None and args.ny is not None:
                params["nx"] = args.nx
                params["ny"] = args.ny
        else:
            raise ValueError("drag requires --path or --dx and --dy")
        params["button"] = args.button
        params["interpolation"] = args.interpolation
        if args.modifiers:
            params["modifiers"] = args.modifiers
        return "drag", params

    if cmd == "type":
        params = _collect_capture_params(args)
        params["text"] = args.text
        return "input_text", params

    if cmd == "key":
        params = _collect_capture_params(args)
        params["key"] = args.key
        return "press_key", params

    if cmd == "fill":
        params = _collect_capture_params(args)
        params["text"] = args.text
        if (args.nx is None) != (args.ny is None):
            raise ValueError("--nx and --ny must be provided together")
        if args.nx is not None and args.ny is not None:
            params["nx"] = args.nx
            params["ny"] = args.ny
        if args.no_clear:
            params["clear_first"] = False
        return "fill_text", params

    if cmd == "scroll":
        params = _collect_capture_params(args)
        params["direction"] = args.direction
        params["amount"] = args.amount
        if (args.nx is None) != (args.ny is None):
            raise ValueError("--nx and --ny must be provided together")
        if args.nx is not None and args.ny is not None:
            params["nx"] = args.nx
            params["ny"] = args.ny
        return "scroll", params

    if cmd == "context":
        if args.uuid is not None:
            return "set_operating_context", {"uuid": args.uuid}
        return "set_operating_context", {"region": parse_crop_arg(args.region)}

    if cmd == "window":
        params: Dict[str, Any] = {"uuid": args.uuid, "action": args.action}
        if args.action == "move_resize":
            for key in ("nx", "ny", "nw", "nh"):
                val = getattr(args, key)
                if val is not None:
                    params[key] = val
        return "apply_window_action", params

    if cmd == "read":
        return "read_selection", {}

    if cmd == "raw":
        parsed = json.loads(args.params)
        if not isinstance(parsed, dict):
            raise ValueError("raw params must be a JSON object")
        return args.method, parsed

    raise ValueError(f"Unsupported command: {cmd}")


def _emit_json(obj: Any, out: TextIO) -> None:
    out.write(json.dumps(obj) + "\n")
    out.flush()


def _safe_session_info(iface: Any) -> Optional[Tuple[Any, ...]]:
    try:
        return tuple(iface.GetSessionInfo())
    except Exception:
        return None


def _command_succeeded(response: Dict[str, Any]) -> bool:
    return response.get("status") == "success" and response.get("result") is not False


def _execute_rpc(
    iface: Any,
    token: str,
    method: str,
    params: Dict[str, Any],
    scratch_dir: str,
    inline_base64: bool,
    seq: int,
) -> Dict[str, Any]:
    wired = inject_save_paths(method, params, scratch_dir, inline_base64=inline_base64, seq=seq)
    payload = json.dumps({"method": method, "params": wired})
    raw_res = iface.ExecuteCommand(token, payload, timeout=90)
    res = json.loads(str(raw_res))
    if not isinstance(res, dict):
        return {"status": "error", "message": "Unexpected non-object response from driver"}
    return res


def run_cli_session(
    iface: Any,
    args: argparse.Namespace,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
    stdin: Optional[TextIO] = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    stdin = stdin or sys.stdin

    if args.command == "info":
        info = iface.GetSessionInfo()
        active, owner_name, owner_pid, started, token_id = info
        _emit_json(
            {
                "status": "success",
                "active": bool(active),
                "owner_name": str(owner_name),
                "owner_pid": int(owner_pid),
                "started": int(started),
                "token_id": str(token_id),
            },
            out,
        )
        return EXIT_OK

    one_shot: Optional[Tuple[str, Dict[str, Any]]] = None
    if not args.batch:
        try:
            one_shot = build_command(args)
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"[CLI] Usage error: {exc}", file=err)
            return EXIT_USAGE

    client_token = load_or_create_client_token(args.token)
    scratch_dir = resolve_scratch_dir(args.scratch_dir, create=True)
    acquired_token = ""

    try:
        from dbus.exceptions import DBusException

        try:
            accepted, token, reason, detail_json = iface.StartSessionEx(
                client_token, bool(args.force), timeout=90
            )
        except DBusException as exc:
            if exc.get_dbus_name() not in (
                "org.freedesktop.DBus.Error.NoReply",
                "org.freedesktop.DBus.Error.Timeout",
                "org.freedesktop.DBus.Error.TimedOut",
            ):
                raise
            accepted, token, reason, detail_json = False, "", "timeout", ""
        if not bool(accepted):
            detail: Dict[str, Any] = {}
            if detail_json:
                try:
                    parsed_detail = json.loads(str(detail_json))
                    if isinstance(parsed_detail, dict):
                        detail = parsed_detail
                except json.JSONDecodeError:
                    detail = {"raw": str(detail_json)}
            reason_str = str(reason) or "denied"
            _emit_json(
                {
                    "status": "error",
                    "error_code": reason_str,
                    "message": f"Session start failed: {reason_str}",
                    "detail": detail,
                },
                out,
            )
            return reason_to_exit_code(reason_str)

        acquired_token = str(token)

        if args.batch:
            overall_exit = EXIT_OK
            seq = 0
            close_stream = args.batch != "-"
            stream = stdin if args.batch == "-" else open(args.batch, "r", encoding="utf-8")
            try:
                while True:
                    line = stream.readline()
                    if not line:
                        break
                    text = line.strip()
                    if not text:
                        continue
                    seq += 1
                    try:
                        req = json.loads(text)
                        if not isinstance(req, dict) or not isinstance(req.get("method"), str) or not req["method"]:
                            raise ValueError("Each batch line must be a JSON object with a non-empty 'method'")
                        batch_params = req.get("params") or {}
                        if not isinstance(batch_params, dict):
                            raise ValueError("'params' must be a JSON object")
                        batch_method = req["method"]
                    except (ValueError, json.JSONDecodeError) as exc:
                        _emit_json({"status": "error", "message": f"Invalid batch request: {exc}"}, out)
                        overall_exit = EXIT_ERROR
                        continue

                    res = _execute_rpc(
                        iface,
                        acquired_token,
                        batch_method,
                        batch_params,
                        scratch_dir,
                        args.inline_base64,
                        seq,
                    )
                    if (
                        res.get("status") == "error"
                        and res.get("message") == "Not authenticated or session inactive"
                    ):
                        acquired_token = ""
                        _emit_json(format_takeover_error(_safe_session_info(iface)), out)
                        return EXIT_AUTH_FAILED
                    _emit_json(res, out)
                    if not _command_succeeded(res):
                        overall_exit = EXIT_ERROR
            finally:
                if close_stream:
                    stream.close()
            return overall_exit

        assert one_shot is not None
        method, params = one_shot
        res = _execute_rpc(
            iface, acquired_token, method, params, scratch_dir, args.inline_base64, 1
        )
        if (
            res.get("status") == "error"
            and res.get("message") == "Not authenticated or session inactive"
        ):
            acquired_token = ""
            _emit_json(format_takeover_error(_safe_session_info(iface)), out)
            return EXIT_AUTH_FAILED
        _emit_json(res, out)
        return EXIT_OK if _command_succeeded(res) else EXIT_ERROR
    finally:
        if acquired_token:
            try:
                iface.StopSession(timeout=10)
            except Exception as exc:
                print(f"[CLI] StopSession failed: {exc}", file=err)
            acquired_token = ""


def _connect():
    import dbus

    bus = dbus.SessionBus()
    proxy = bus.get_object(BUS_NAME, OBJ_PATH)
    return dbus.Interface(proxy, INTERFACE)


def _install_signal_handlers() -> None:
    def _handle_sigterm(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_sigterm)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.batch and args.command:
        parser.error("--batch cannot be combined with a subcommand")
    if not args.batch and not args.command:
        parser.error("a subcommand or --batch is required")

    _install_signal_handlers()
    try:
        iface = _connect()
        return run_cli_session(iface, args)
    except KeyboardInterrupt:
        print("[CLI] Interrupted", file=sys.stderr)
        return 130
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[CLI] Error: {exc}", file=sys.stderr)
        _emit_json({"status": "error", "message": str(exc)}, sys.stdout)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
