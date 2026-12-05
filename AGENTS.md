# Agent Instructions

## Project Overview

Cross-platform Python CLI application for automated Crestron processor provisioning. Discovers devices via CIP protocol, manages accounts, configures settings, and handles firmware — all through an interactive terminal console. The legacy bash script (`setup_processor.sh`) is kept for reference.

The Crestron CLI is **not** a standard shell — it uses a custom `MODEL>` prompt (e.g., `CP4>`, `MC4>`). SSH automation uses paramiko's `invoke_shell()` with channel read/write, NOT `exec_command()`.

## Key Files

- `crestron_setup/` — Python package (the main application)
  - `cli.py` — Command line (`main()`, `build_parser()`) and the interactive menu loop (`_run_console()`)
  - `headless.py` — `crestron-setup plan`: the non-interactive dry run of a batch file
  - `discovery.py` — CIP device discovery (UDP broadcast on port 41794)
  - `ssh.py` — SSH/SFTP via paramiko (`invoke_shell()` + prompt detection)
  - `provisioning.py` — 5-phase setup logic (port of `setup_processor.sh`)
  - `firmware.py` — Firmware download, version comparison, local file discovery
  - `certificates.py` — Certificate install (`install_certificate()`), shared by the single and bulk flows
  - `batch.py` — Batch device-list loading and validation
  - `accounts.py` — User-list parsing and the rules for changing accounts
  - `hostkeys.py` — The tool's own SSH `known_hosts` (trust on first use)
  - `config.py` — YAML config loading/saving with platform-aware paths
  - `models.py` — Data classes (`Device`, `Config`, `FirmwareSource`)
  - `__main__.py` — Entry point for `python -m crestron_setup`
- `config.example.yaml` — Template configuration file
- `setup_processor.sh` — Legacy bash/expect script (macOS only)
- `crestron_command_reference.md` — 414-command CLI reference from a live CP4
- `example commands.txt` — Reference log of a manual setup session

## Architecture

### Python Application (`crestron_setup/`)

**Discovery**: `discovery.py` broadcasts a 266-byte CIP packet on UDP 41794, parses `0x15` responses to extract hostname, model, firmware version, and MAC address. Requires root/admin privileges.

**SSH**: `ssh.py` uses paramiko `invoke_shell()` with prompt detection via regex `[A-Za-z0-9-]+>`. The `CrestronSSH` class wraps connect/send_command/disconnect. `send_command()` never returns a half-read reply: it raises `PromptTimeout` when the prompt does not arrive and `ConnectionLost` when the device hangs up, and `connect()` raises `NotAtPromptError` (or `FirstBootPromptError`) rather than hand back a session that is not at a `MODEL>` prompt. A reply is not proof of success — pass `check=True`, or test it with `reply_error()`, wherever a rejected command must fail the step. `CrestronFirstBoot` handles the first-boot account creation flow (crestron/empty password → Username:/Password:/Verify prompts).

**Host keys**: every connection starts from `ssh.new_client()`, which checks the device against `hostkeys.py`'s store (a `known_hosts` beside the config file, written 0600). A host not seen before is recorded; a different key raises `HostKeyChanged` from `_connect_client()` before any login, and `probe_login()` reports it as `LOGIN_KEY_CHANGED`. `host_key_checking` (`strict` / `first-boot` / `off`) is applied process-wide by `hostkeys.configure()`, called from `main()`.

**Provisioning**: `provisioning.py` runs 5 sequential phases (same as the legacy bash script):

1. **Account Creation** — Detect first-boot, create admin account or verify existing
2. **Public Key Upload** — SFTP `.pub` to `/user/`
3. **Configuration** — 12 CLI commands (ADDPUBKEYTOUSER, TIMEZONE, TIMEDATE, SNTP, ports, lockout, FIPS, VER -V)
4. **Reboot** — Send REBOOT, poll ping + SSH (300s timeout)
5. **Firmware Upload** — opt-in (`Config.install_firmware`, asked per run). `firmware.plan_firmware()` decides; `provisioning.install_firmware()` sends it

**Non-interactive**: `crestron-setup plan --batch FILE` (`headless.run_plan()`) is the only command that runs without a terminal. It is a dry run: it validates, logs into each device once, and writes JSON. Exit status 0 = all planned, 1 = a device failed, 2 = nothing contacted. It must stay free of prompts, splash and update check, must never take a password from `argv`, and must never gain a path that changes a device without the confirmation the console gives.

**Bulk common settings**: `provisioning.apply_common_settings()` pushes a `CommonSettings` bundle (DNS, NTP, timezone, ports, lockout, FIPS) to one device over a single SSH session; `cli._flow_bulk_apply_settings()` fans it out. `CommonSettings` deliberately has **no** IP/mask/gateway/hostname fields — per-device identity stays on `NetworkConfig` and the provisioning flow. `build_common_setting_commands()` and `parse_dns_servers()` are pure and unit-tested; only fields that are not `None` produce commands.

**Batch files**: `batch.py` (`load_batch()`) reads and validates a CSV/YAML device list before anything is contacted. It refuses, with row numbers, anything it would otherwise have to guess at: a username without a password (or the reverse), a YAML value that is not text, an unknown column or profile, a duplicate host. `cli._flow_batch_provision()` never fills half a row from the shared credentials.

**Firmware**: `firmware.py` downloads from per-model URLs configured in YAML, caches in `~/.cache/crestron-setup/firmware/`, falls back to a local firmware directory. Every download goes through `_fetch()` (temp file, hash, archive check, then rename). `plan_firmware()` is the single place that decides whether a device gets firmware: both versions must pass `is_version()` and the package must be strictly newer. "Cannot tell" always means leave it alone.

**Config**: `config.py` loads from `~/.config/crestron-setup/config.yaml` (macOS/Linux) or `%APPDATA%\crestron-setup\config.yaml` (Windows). A local `config.yaml` takes priority. `load_config()` raises `ConfigError` listing every problem (unknown keys, wrong types, invalid YAML) and the tool does not start. It parses with `_ConfigLoader`, where only `true`/`false` are booleans and only plain decimals are numbers, so `OFF` and `033` stay text. A new setting must be added to `_TOP_LEVEL_KEYS` (and `_PROFILE_SETTINGS` if a profile may override it) and given a rule in `setting_problem()`.

**CLI**: `cli.py` uses `rich` (tables, progress bars) and `questionary` (arrow-key menus, checkboxes, password prompts) for the interactive console.

## Conventions

- Status output uses rich markup: `[green][OK][/green]`, `[red][FAIL][/red]`, `[cyan][INFO][/cyan]`, `[yellow][WARN][/yellow]`
- Firmware filenames follow `{model_lower}_{version}.puf` (e.g., `mc4_2.8006.00284.01.puf`)
- PUF version from `VER -V` is used for firmware version comparison
- SSH connections use `look_for_keys=False, allow_agent=False` to force password auth

## Common Pitfalls

- A command that is accepted by `send_command()` may still have been **rejected by the device** (`ERROR: Bad or Incomplete Command`). Provisioning and the bulk push collect these and fail the device; new code that sends a setting must do the same.
- After a `PromptTimeout` the session is out of step with the device — abandon it, do not send the next command.
- The phase-3 settings are built only by `provisioning.configuration_commands()`. The dry run prints that list and the real run sends it; do not build either list by hand again.
- `main()` refuses to start the console without a TTY. Anything meant for scripts goes in `headless.py` and returns an exit status.
- Account changes are decided in `accounts.py` (`delete_problem()`, `level_change_problem()`): never delete or lower the logged-in account or the last administrator. An access level is changed by **adding** the new group and only then removing the old ones. Account replies are judged with `accounts.reply_problem()`, and names and passwords that would split the console command are refused (`name_problem()`, `password_problem()`).
- Never construct `paramiko.SSHClient()` directly or use `AutoAddPolicy` — use `ssh.new_client()`. `LOGIN_KEY_CHANGED` is final like `LOGIN_REFUSED`: never poll it, and never treat it as "unreachable". Only `new_client(first_boot=True)` (account creation) may replace a recorded key, and only in `first-boot` mode; the restore flow forgets a key because the operator ordered the wipe.
- Tests never touch the real host-key store: `tests/conftest.py` points `hostkeys.known_hosts_path` at a temp folder for every test. A fake SSH client needs `get_host_keys()`.
- `save_config()` and the host-key store write through a temp file and `os.replace`, mode 0600. Do not write either with a plain `open(path, "w")`.
- `provisioning._resolve_pubkey()` raises `PublicKeyError` for a private key, a non-key or an `http` URL; `None` still means "no key, skip the step". The self-update installs nothing it cannot check against the release's `checksums.txt`.
- Never put a password in an exception message or log line; `redact_command()` masks the commands that carry one.
- Crestron SSH is NOT a standard shell — `exec_command()` will not work. Must use `invoke_shell()` with channel read/write and prompt regex matching.
- `VER -V` output has **leading whitespace** — don't anchor with `^` when parsing.
- The processor needs time after reboot before SFTP is ready (SSH may respond first). Firmware uploads happen **before** the reboot phase.
- Discovery requires root/admin for UDP broadcast on port 41794.
- `ADDDNS` in the provisioning flow only runs in the **static IP** branch (`provisioning.py`), which is why bulk DNS pushes go through `apply_common_settings()` instead.
- `parse_dns_servers()` tolerates several `IPCONFIG /ALL` layouts because the wording varies by model/firmware; it returns `[]` on an unrecognised layout rather than guessing. The bulk flow's dry run prints what it detected, so a new model can be confirmed before applying.
- An empty DNS entry in the bulk flow means "leave DNS alone", never "remove every server".
- First-boot detection is staged and bounded (see `CrestronFirstBoot.check_first_boot`): TCP probe :443 → HTTPS check for `/createUser.html` redirect → the same web check on each of `web_ports` (the secure web ports the config moves devices to, from `provisioning.first_boot_web_ports()`) → TCP probe :22 → SSH as `crestron` with empty password. The SSH stage is a failed login on a provisioned device, so it stays last; always pass `web_ports`. `_check_first_boot_https` is **tri-state**: True = first boot, False = definitively provisioned (skip SSH), None = inconclusive (try SSH). If the `Username:` prompt appears over SSH, it's first boot; if a `MODEL>` prompt appears, it's already configured.
- Parallel runs are capped by `cli._parallel_workers()` (`MAX_PARALLEL_DEVICES`); do not size a thread pool by the number of devices. A worker that raises must mark its own tracker failed (`cli._fail_tracker`) — never let one device's exception discard the others' results.
- Anything that provisions (accounts, security settings, reboot) asks for confirmation first (`cli._confirm_provision`), defaulting to No. Dry run needs none.
- **Failed logins lock accounts out.** Use `ssh.probe_login()` (or `provisioning._login_state()`), which tells `LOGIN_REFUSED` from `LOGIN_UNREACHABLE`. A refused login is tried once and never polled; only an unreachable device may be retried. `_connect_client()` never offers an empty password and never dials an unreachable host twice.
- The first-boot account is created only on a device positively identified as first boot (`provisioning._establish_account`), never as a guess because a login failed, and never with an empty password. `Device.first_boot_checked` records that the check has run so it is not repeated.
- Firmware is never pushed implicitly. Do not add a path that installs firmware without the operator opting in, on a device whose version was not read over a working login, or from a file that has not passed `firmware_file_problem()`. File names from a server go through `safe_firmware_name()`.
- Network settings go through `models.validate_network()` before the device is contacted, and `provisioning.network_commands()` is the only place the command list is built (dry run and real run share it). A static address is reported as set only after `_await_login()` gets an answer on it; an address that already answers a ping is refused.
- A restart is sent with `provisioning._send_restart_command()` and waited for with `_await_restart()`, which requires the device to be seen offline and then back. Never report a reboot from a fixed sleep, and never swallow a failure to send the command. A factory restore is confirmed by `check_first_boot()` being true afterwards. Tests fake time by patching `provisioning._clock` and `time.sleep`.
- Certificates go through `certificates.install_certificate()`. `SSL CA` is sent only after the WEBSERVER add was accepted; certificate replies are judged with `reply_problem()` because they do not all say `ERROR`. File names and the key password become words of a console command, so `plan_problems()` refuses any that would split or extend it.
- `resolve_profile()` raises `UnknownProfileError` for a name that is not defined. Never catch it and continue with the defaults: a profile exists to keep settings off a device.
- `FIPSMODE ON` is not in the command reference (only `OFF`; `RESTORE` enables FIPS). The config accepts it and `models.setting_warnings()` flags it.
- `sys.stderr`, logger levels and `SSH_AUTH_SOCK` are process-wide and devices are worked in parallel. `_quiet_ssh()` is reference-counted for that reason, and the agent socket is set once by `ssh._use_configured_agent()`. Do not save-and-restore process-wide state around a per-device call.
- IP IDs are hexadecimal. Keep them as the two hex digits the device prints (`cli._cip_id()`); never `int()` them. `IPTABLE -C` requires `-P:program`.
- Text from a device or an exception goes through `rich.markup.escape()` before it is printed; a reply such as `[OFF]` is otherwise read as markup.
- Never check first-boot state in a serial loop over discovered devices — use `CrestronFirstBoot.check_first_boot_batch` (or `cli._check_first_boot_states`), which fans out across a thread pool with a per-device time budget.

## Testing

CI (`.github/workflows/ci.yml`) runs on every pull request and on pushes to
`main`: ruff, pytest across Python 3.10–3.13, and a packaging build. It never
publishes — releasing is `release.yml`, triggered only by a `v*` tag. Run the
same checks locally before pushing:

```bash
# Create venv and install with test dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# The two gates CI enforces
pytest
ruff check .

# Run the console
python -m crestron_setup

# Discovery requires sudo
sudo .venv/bin/python -m crestron_setup

# Legacy bash script (macOS only)
bash -n setup_processor.sh
./setup_processor.sh <hostname-or-ip>
```

Tests must stay hardware-free — no real device is reachable in CI. Network
boundaries are stubbed: `httpx.get` for the web check, `_port_open` for TCP
probes, `CrestronFirstBoot.check_first_boot` for batch-level tests. Timing
assertions use generous headroom so slow runners do not flake.
