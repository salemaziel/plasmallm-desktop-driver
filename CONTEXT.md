# plasmallm-desktop-driver — PlasmaLLM Linux Desktop Driver Daemon

One job: Provide Wayland-native desktop automation, D-Bus interfaces, GStreamer vision capture, and consent handshakes for AI agents.

## Inputs
- Working: `plasmallm-desktop-driver.py`, `plasmallm-auth-dialog.py`, `plasmallm-indicator.py`, `plasmallm-a11y-helper.py`, `check_deps.sh`, `Makefile`, `test/`, `packaging/`
- Reference: `README.md`, `CLAUDE.md`, `requirements.txt`, `docs/developer_guide.md`
- Do NOT load: `__pycache__/`, `test_outputs/`, systemd runtime journal logs

## Process
1. Verify system dependencies (Wayland, GStreamer, PipeWire, PyGObject) via `./check_deps.sh`.
2. Run the driver daemon in foreground for testing: `python3 plasmallm-desktop-driver.py`.
3. Execute client integration tests using `python3 test/driver_test_client.py`.
4. Install systemd user service and desktop entry via `make install-user` or build packages via `make deb` / `make rpm`.

## Outputs
- Active D-Bus automation service interface (`com.joshuaroman.plasmallm.DesktopDriver`).
- Systemd user unit file (`plasmallm-desktop-driver.service`).
- Packaged release installers (`.deb` / `.rpm` under `packaging/`).

## Human Check
Run `./check_deps.sh` and execute `python3 test/driver_test_client.py` to confirm the desktop authorization dialog triggers and input injection succeeds.
