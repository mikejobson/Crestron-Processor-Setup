# Crestron Processor Setup

Cross-platform interactive console for Crestron processor provisioning. Discovers devices on the LAN, creates accounts, configures settings, and manages firmware — all from a terminal menu.

## Features

- **Device Discovery** — CIP protocol broadcast (UDP 41794) finds Crestron processors on the local network, with first-boot detection
- **Interactive Console** — Arrow-key menus, checkbox device selection, animated progress tracking
- **Cross-Platform** — Python + paramiko (works on macOS, Linux, and Windows — no `expect` dependency)
- **Firmware Management** — Download firmware from configurable URLs and upload to processors
- **Firmware Audit** — Scan discovered devices, compare firmware versions and report which need updates. The scan changes nothing; pushing firmware afterwards is a separate, confirmed step and is only offered for devices whose version was read over a working login
- **Batch Provisioning** — Import device lists from CSV or YAML files for bulk provisioning with per-device credentials and profiles
- **Bulk Common Settings** — Push DNS, NTP, timezone, ports, lockout policy and FIPS to many devices at once, without confirming per-device IP settings
- **Certificate Management** — Generate CSRs, install CA-signed certs, configure TLS settings, and bulk-deploy wildcard certs
- **IP Table Management** — View, add, remove, and clear master/peer CIP entries on a device with an interactive submenu
- **Network Configuration** — Set static IP or DHCP per device during provisioning
- **Restore & Erase** — Factory-reset devices with `initialize` + `restore` commands. Success is only reported once the device is back and asking for a new account
- **6-Phase Provisioning**:
  1. **Account Creation** — Detects first-boot state; creates admin account or verifies existing credentials
  2. **Public Key Upload** — SFTP `.pub` key to `/user/`
  3. **Configuration** — Timezone, NTP, web ports, login lockout policy, FIPS mode
  4. **Network Configuration** — DHCP or static IP with subnet, gateway, and DNS. Static settings are checked before anything is sent (valid addresses, gateway inside the subnet, address not already answering on the network), and the step only passes once the device answers on its new address
  5. **Reboot** — Sends `REBOOT`, then waits for the device to go offline and come back. A device that never goes offline, or that could not be sent the command, fails the step
  6. **Firmware Upload** — Off unless you answer Yes to "Also install newer firmware?" (default from `install_firmware`). Uploads `.puf` to `/firmware/` only when the installed version could be read and the package is strictly newer

## Installation

### Homebrew (macOS)

```bash
brew install mikejobson/tap/crestron-setup
```

### pip (all platforms)

```bash
pip install crestron-setup
```

### Standalone Binary

Download the latest binary from [GitHub Releases](https://github.com/mikejobson/Crestron-Processor-Setup/releases):

| Platform | Download                     |
| -------- | ---------------------------- |
| macOS    | `crestron-setup-macos`       |
| Windows  | `crestron-setup-windows.exe` |

```bash
# macOS — make executable and move to PATH
chmod +x crestron-setup-macos
sudo mv crestron-setup-macos /usr/local/bin/crestron-setup
```

Each release also carries `checksums.txt` (SHA-256). **Update Now** in the menu downloads the new binary, checks it against that file and keeps the running version if they differ or the release has no checksum.

### Scoop (Windows)

```powershell
scoop bucket add crestron https://github.com/mikejobson/scoop
scoop install crestron-setup
```

### From Source

```bash
git clone https://github.com/mikejobson/Crestron-Processor-Setup.git
cd Crestron-Processor-Setup
python3 -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e .
```

## Requirements

- Python 3.10+ (pip and source installs only — standalone binaries are self-contained)
- Device discovery sends a UDP broadcast on port 41794. Some systems refuse that without root/Administrator rights (recent macOS may instead ask for Local Network permission for your terminal app). Everything except discovery works without elevated privileges

## Usage

```bash
# Launch the interactive console
crestron-setup

# If discovery reports "Permission denied", run it elevated
sudo crestron-setup

# If installed via pip / from source
python -m crestron_setup
sudo .venv/bin/python -m crestron_setup

# Version and command-line help
crestron-setup --version
crestron-setup --help
```

Files the tool writes while running under `sudo` (the config, its remembered SSH host keys) are handed back to your own account, so the next run without `sudo` can still read them.

### Without Prompts: `plan`

The console needs a terminal. For a script or a CI job there is one command that asks nothing and changes nothing — the dry run of a batch file:

```bash
export CRESTRON_SETUP_PASSWORD='…'          # or: --password-file ~/.crestron-pw (chmod 600)
crestron-setup plan --batch devices.csv --username admin --out plan.json
```

It checks the config and the batch file, logs into each device **once** to read its model, firmware and current settings, and writes what provisioning would send as JSON: per device, the steps, the planned commands (the same list the real run sends) and any warnings. Summary lines go to standard error; without `--out` the JSON goes to standard output.

| Exit status | Meaning                                                                      |
| ----------- | ---------------------------------------------------------------------------- |
| `0`         | Every device was read and has a plan                                         |
| `1`         | At least one device could not be read (the others are still in the JSON)     |
| `2`         | Nothing was contacted: bad arguments, config, batch file or credentials      |

The shared password is read from an environment variable (`--password-env`, default `CRESTRON_SETUP_PASSWORD`) or a file that only you can read. There is deliberately no `--password` option — command lines show up in process lists and shell history. Rows with their own credentials in the batch file use those. With `ssh_key_auth` on, no password is needed at all.

`plan` never creates an account: a device in first-boot state is reported as such with an empty plan. Applying a batch is still done from the console, where it is confirmed.

`crestron-setup --version` and `--help` work anywhere.

## Configuration

Settings are stored in `~/.config/crestron-setup/config.yaml` (macOS/Linux) or `%APPDATA%\crestron-setup\config.yaml` (Windows). A local `config.yaml` in the working directory takes priority.

Copy `config.example.yaml` to get started. Key settings:

| Setting            | Default                  | Description                                                              |
| ------------------ | ------------------------ | ------------------------------------------------------------------------ |
| `timezone`         | `33` (GMT Standard Time) | Crestron timezone ID                                                     |
| `ntp_server`       | `pool.ntp.org`           | NTP server address                                                       |
| `pubkey_file`      | `~/.ssh/id_rsa.pub`      | SSH public key — local path or URL (e.g. `https://github.com/user.keys`) |
| `firmware_dir`     | `~/Downloads`            | Local firmware directory (fallback)                                      |
| `web_port`         | `8080`                   | Web server port                                                          |
| `secure_web_port`  | `8443`                   | Secure web server port                                                   |
| `firmware_urls`    | _(empty)_                | Per-model firmware download URLs                                         |
| `firmware_server`  | _(empty)_                | Firmware server API base URL (see below)                                 |
| `install_firmware` | `false`                  | Default answer to "Also install newer firmware?" when provisioning       |
| `dns_servers`      | _(empty)_                | DNS servers offered as the default in the bulk settings push             |
| `default_username` | _(empty)_                | Pre-filled username for SSH connection prompts                           |
| `ssh_key_auth`     | `true`                   | Try SSH key auth (agent + key files) before prompting for password       |
| `host_key_checking`| `strict`                 | What to do when a device shows a different SSH host key: `strict`, `first-boot` or `off` (see below) |

The config file is saved readable only by your account (it can hold firmware-server tokens). Keep your own `config.yaml`, batch files and certificates out of version control — the repository's `.gitignore` covers the usual names.

The file is checked when the tool starts. A misspelt setting name, a value of the wrong kind (`web_port: eighty`) or a file that is not valid YAML stops the tool with a list of what to fix; it does not start on defaults. Values are read as typed: `fips_mode: OFF` is the text OFF and `timezone: 033` is 033, whether or not they are in quotes.

Discovery behaviour is tuned under the `discovery` key:

| Setting          | Default | Description                                                        |
| ---------------- | ------- | ------------------------------------------------------------------ |
| `timeout`        | `5`     | Seconds to listen for CIP responses                                |
| `broadcast_count`| `3`     | Number of broadcast packets to send                                |
| `probe_timeout`  | `10`    | Per-device budget (seconds) for the first-boot check               |
| `probe_workers`  | `16`    | Devices probed in parallel during the first-boot check             |

### First-Boot Detection

After discovery, every device is checked for first-boot state. The checks run in
parallel (`probe_workers`) and each device is bounded by `probe_timeout`, so an
unresponsive device no longer holds up the rest of the estate. Each device is
probed cheapest-first:

1. TCP probe of `:443` — the web check is skipped if the port is closed.
2. HTTPS `GET /` — a redirect to `/createUser.html` means first boot. A page
   that loads *without* that redirect is a definitive "already provisioned", so
   no SSH attempt is made.
3. TCP probe of `:22`, then SSH as `crestron` with an empty password looking for
   the `Username:` prompt — only when the HTTPS check was inconclusive
   (unreachable, timed out, or an error response).

On a large estate of already-provisioned devices this normally settles in step 2.
Raise `probe_workers` for bigger estates, or `probe_timeout` on slow links where
devices are being misreported as already provisioned.

### SSH Key Authentication

When `ssh_key_auth` is enabled (default), the tool tries key-based authentication before asking for a password. This works with:

- **SSH agent** — macOS Keychain, ssh-agent, 1Password, etc.
- **Key files** — `~/.ssh/id_rsa`, `~/.ssh/id_ed25519`, etc.

Since provisioning already uploads public keys to devices via `ADDPUBKEYTOUSER`, subsequent connections can authenticate automatically — no password needed.

Set `default_username` in your config to skip the username prompt too:

```yaml
default_username: "mike"
ssh_key_auth: true
```

When connecting, you'll be asked whether to enter a password or use key auth only. If key auth fails, the tool falls back to password authentication.

### SSH Host Keys

The tool sends administrator passwords to whatever answers on an address, so it remembers each device's SSH host key the first time it connects and refuses a different key afterwards — before any login is tried, so nothing is sent and no login attempt is used up. The keys are kept in a `known_hosts` file of the tool's own, next to the config file; your `~/.ssh/known_hosts` is not read or changed.

When a device is refused because its key changed:

- If you replaced or factory-restored it, open **Settings → SSH Host Keys**, forget that address and run again. (A restore done with this tool forgets the key for you.)
- If you did not, something else is answering on that address. Find out what before giving it a password.

`host_key_checking` sets how strict this is:

| Value        | A device seen before shows a new key                                                             |
| ------------ | ------------------------------------------------------------------------------------------------ |
| `strict`     | Refused until you forget the old key. The default.                                               |
| `first-boot` | Accepted only if the device is in first-boot state. For bench work where new units reuse one address. Anything that looks factory-fresh is then given the new administrator password. |
| `off`        | Nothing is checked or remembered.                                                                |

The first connection to an address is always trusted — the tool has nothing to compare it with. Provision new devices on a network you control.

### Public Key

`pubkey_file` is the key that gets administrator access to every device you provision, so the file is checked before anything is sent: a private key (`id_rsa` typed for `id_rsa.pub`) or a file that is not a key stops the run, and a URL must be `https`. The key's type, fingerprint and comment are shown beside the upload step and in the dry run.

### Firmware Server API

If you have a firmware server that exposes a JSON metadata API, set `firmware_server` to the base URL. The app queries `{firmware_server}/{MODEL}/latest.json` and expects:

```json
{
  "version": "2.8006.00284.01",
  "originalFileName": "mc4_2.8006.00284.01.puf",
  "fileHash": "8377fadbb1318853...",
  "fileSizeBytes": 318169239,
  "compatibleModels": ["MC4"],
  "downloadUrl": "https://storage.googleapis.com/...signed-url..."
}
```

This enables version comparison without downloading the full firmware file, and verifies the SHA256 hash after download. The server is checked before falling back to per-model `firmware_urls`.

A server on its own is enough: no `firmware_urls` entries are needed. **Download Firmware** then asks you to type the model (models that also have a direct URL are offered as a list).

Downloads are written to a temporary file and only moved into the cache once they are complete, match the hash (when the server gives one) and open as a firmware package. A download that is cut short, or a sign-in page served in place of the file, is discarded. A package that names the models it is for is never sent to a different model.

### Batch Provisioning

Import a list of devices from a CSV or YAML file for bulk provisioning. Supports per-device credentials and profile assignments.

**CSV format** (`examples/batch.csv`):

```csv
hostname,username,password,profile
192.168.1.10,admin,ChangeMe-1,
192.168.1.20,,,touch-panels
192.168.1.30,,,
```

**YAML format** (`examples/batch.yaml`):

```yaml
devices:
  - hostname: 192.168.1.10
    username: admin
    password: "ChangeMe-1"
  - hostname: 192.168.1.20
    profile: touch-panels
  - hostname: 192.168.1.30
```

- `hostname` (or `ip` / `host`) is required, once per device
- `username` and `password` are optional but come **together** — a device with neither uses the shared credentials prompted at runtime; a device with only one of them is refused, so a row is never completed from someone else's credentials
- `profile` is optional and must be a profile defined in your config (`default` or blank means the shared selection)
- In YAML, put passwords in quotes: an unquoted `0123456`, `yes` or `1.50` is a number or a boolean, not the text you typed
- The whole file is checked first. Every problem is listed with its row number and **no device is contacted** until the file is clean
- A batch file holds passwords in plain text — keep it out of version control and delete it when the job is done
- Dry run is the first choice in the menu; provisioning asks for confirmation before it starts
- Devices run in parallel, at most 8 at a time, with live progress display

### Bulk Common Settings

**Discover Devices → Apply Common Settings** pushes the settings that are the
same across an estate to every selected device in one pass. It never prompts
for — or sends — IP address, subnet mask, gateway or hostname, so there is no
per-device confirmation to click through.

Available settings: DNS servers, NTP server, timezone, date/time sync, web and
secure web ports, user and console login attempts, user and console lockout
times, FIPS mode. Nothing is pre-selected; tick only what you want to push, and
each value is prompted with your configured default pre-filled.

DNS servers can be **replaced** or **appended**:

- **Replace** reads the device's current servers from `IPCONFIG /ALL` and issues
  the minimum `REMDNS`/`ADDDNS` pair needed to reach the list you gave. Servers
  already correct are left alone, so re-running the same list sends nothing.
- **Append** only adds, leaving anything already configured in place.

Set `dns_servers` in the config file to have your list pre-filled:

```yaml
dns_servers:
  - 10.0.0.1
  - 10.0.0.2
```

A **dry run** prints the exact commands per device without sending any, and also
shows the DNS servers it detected — worth doing once on a new model to confirm
the `IPCONFIG` output was read correctly.

Two caveats: FIPS mode only takes effect after a reboot, and this flow never
reboots. And on a device using DHCP, DHCP-supplied DNS may override what you
push here.

### Certificate Management

Manage SSL/TLS certificates on Crestron devices from the main menu:

- **View Status** — Shows current SSL mode (SELF/CA), installed webserver, intermediate, and root certificates
- **Generate CSR** — Creates a Certificate Signing Request on the device with SANs, downloads the `.csr` file via SFTP
- **Install Certificate** — Uploads `.pem`/`.cer`/`.pfx` files, installs into the correct stores (WEBSERVER, INTERMEDIATE, ROOT), then activates CA-signed SSL. The switch to the new certificate is only sent if every step before it succeeded; on any failure the device's SSL mode is left as it was. Uploaded files are removed from `/user` afterwards (a `.pfx` holds the private key)
- **Deploy Certificate** — Available from the Discover flow to deploy the same cert (e.g. wildcard) to multiple devices in parallel, with the same checks per device. First-boot devices are skipped
- **SSL/TLS Settings** — Configure minimum TLS version, SSL verification, and self-signed cert auto-reboot

Save CSR defaults in your config to avoid re-entering them for every device:

```yaml
csr_defaults:
  country: "GB"
  state: "England"
  locality: "London"
  organization: "Acme Corp"
  organizational_unit: "AV"
  email: "av@acme.com"

certificates:
  cert_file: "/path/to/wildcard.pfx"
  intermediate_file: "/path/to/intermediate.pem"
  root_ca_file: "/path/to/root-ca.pem"
```

### Account Management

**Account Management** lists, creates and deletes users, changes access levels, resets passwords and registers public keys over one SSH session. It will not help you lock a device:

- The account you are logged in with cannot be deleted or lowered, and neither can the last administrator on the device.
- An access level is changed by adding the user to the new group first and removing them from the old one only once that worked, so a failure leaves the access they had.
- A user name or password containing a space is refused: it would be cut short inside the console command and the account would get a password nobody typed.
- A delete or level change is checked against the device's user list afterwards rather than taken on trust.

### IP Table Management

View and manage CIP IP table entries on a device. Available from the main menu ("IP Table Management") or the Discover flow ("IP Table" action on a single device).

- **View IP Table** — Shows all entries in a formatted table with coloured online/offline status
- **Add Master Entry** — Add a master (gateway) entry with IP ID and hostname or IP. IP IDs are entered and shown in hexadecimal, 03 to FE, as the device uses them (`10` is sixteen)
- **Remove Master Entry** — Select entries to remove from a checkbox list
- **Add Peer Entry** — Add a peer entry with CIP ID, hostname/IP, and program number
- **Remove Peer Entry** — Select peer entries to remove
- **Clear IP Table** — Clear all entries for one program, 1 to 10 (with confirmation). The device has no "all programs" form

### Configuration Profiles

Profiles let you customise provisioning for different device types. The top-level settings act as the default; named profiles override specific fields.

```yaml
profiles:
  touch-panels:
    models: ["TSW-*", "TS-*"] # Glob patterns for auto-matching
    web_port: false # false = skip this command
    secure_web_port: false
    fips_mode: false
    extra_commands: # Custom commands after standard config
      - command: "VKENABLE OFF"
        label: "Disable virtual key bar"

  locked-down:
    models: ["CP4*", "MC4*"]
    user_login_attempts: 3 # Override a value
    user_lockout_time: "30m"
```

Key concepts:

- **`false`** = skip this command entirely (it won't be sent to the device). Only a literal `false` means skip: `fips_mode: OFF` is the value OFF
- **Omitted** = inherit the default value
- A device asked to use a profile that is not defined is **not provisioned**. It never falls back to the defaults
- **`fips_mode: "ON"`** is accepted, with a warning: the device command reference documents only `FIPSMODE OFF` and says FIPS mode is enabled with `RESTORE`. If the device rejects the command, the run fails at the Configure step
- **`models`** = glob patterns matched against `device.model` for auto-suggestion
- **`extra_commands`** = custom CLI commands run after standard phase 3 configuration

Profiles are managed interactively via **Settings → Manage Profiles**, or edited directly in `config.yaml`.

## Files

| Path                            | Purpose                                                      |
| ------------------------------- | ------------------------------------------------------------ |
| `crestron_setup/`               | Python package — CLI, discovery, SSH/CTP, provisioning, firmware, certificates, accounts |
| `tests/`                        | Pytest suite (hardware-free — network boundaries are stubbed)|
| `config.example.yaml`           | Template configuration file                                  |
| `examples/`                     | Batch file templates (CSV and YAML)                          |
| `packaging/scoop/`              | Placeholder Scoop manifest; the published one is generated by `release.yml` |
| `setup_processor.sh`            | Legacy bash script (macOS only, requires `expect`)           |
| `crestron_command_reference.md` | CLI command reference (414 commands) from a live CP4         |
| `example commands.txt`          | Reference log of a manual setup session                      |

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

pytest          # test suite
ruff check .    # lint
```

Every pull request runs lint, the test suite on Python 3.10–3.13, and a
packaging build (`.github/workflows/ci.yml`). Nothing is published from a PR —
releases are cut by pushing a `v*` tag, which triggers `release.yml`.

`release.yml` can also be re-run manually from the Actions tab
(**Run workflow**), passing the tag to release. The version is derived from the
tag by setuptools-scm, so the tag must already exist — a manual run re-drives
the pipeline for an existing tag (after a transient failure or an expired tap
token), it does not create a new version. The run fails up front if the tag is
missing or does not start with `v`.

## Legacy Bash Script

The original `setup_processor.sh` is still included for reference. It requires macOS with `expect` and takes a single hostname argument:

```bash
./setup_processor.sh <hostname-or-ip>
```
