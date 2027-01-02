# MaxLoreServer

MaxLoreServer runs a Lore repository server with hooks for checking incoming pushes and notifying other systems after a successful write. It builds on Lore Server.

Connect it to [LoreBox](https://lorebox.org/) to assign scripts to individual servers from the admin console. You can also run it independently and send events directly to your HTTP service.

[Quick start](#quick-start) · [Connect to LoreBox](#connect-to-lorebox) · [Local development](#local-development) · [Contributing](#contributing) · [Security](SECURITY.md)

## Features

- **Hook discovery.** Once registered, the server checks LoreBox every 10 seconds for changes to the operations and phases it should handle.
- **Managed command hooks.** Pick the platform and server in LoreBox. Scripts run on the target host. The server downloads a new configuration only when rules change, without requiring a restart or local edits.
- **Self-contained deployment.** Each application archive includes the binary, configuration template and lifecycle scripts. You don't need Rust on the host. Trace checks and retries by operation or event ID.
- **HTTP hooks.** Configure static routes for pre-write checks or notify your build system after a push without installing LoreBox.

## Quick start

Choose an application archive for your OS and CPU from [Releases](https://github.com/lorebox/maxloreserver/releases). Substitute the downloaded filename in the examples below.

Linux AMD64 example (on macOS, use the matching Darwin archive)

```sh
tar -xzf maxloreserver-v0.16.1.1-linux-amd64.tar.gz
cd maxloreserver
```

Windows PowerShell

```powershell
Expand-Archive -Path .\maxloreserver-v0.16.1.1-windows-amd64.zip -DestinationPath .
Set-Location .\maxloreserver
```

The server listens on loopback by default and stores data in `data/`. Edit `local.toml` as the service account. Configure authentication, listener addresses and firewall rules before allowing remote access.

| Platform | Start | Check startup logs |
| --- | --- | --- |
| Linux / macOS | `./start.sh` | `tail -n 20 logs/server.log` |
| Windows PowerShell | `.\start.ps1` | `Get-Content .\logs\server.log -Tail 20` |

Once the server starts, choose either LoreBox discovery or [HTTP notifications](#http-notifications). Both use the same configuration section.

## Connect to LoreBox

See the [server registration guide](https://lorebox.org/docs/servers/register/) for the steps in the LoreBox Admin Panel.

### Register the server

As a site administrator, open Lore Server management. Select **Generate signing key** if prompted. Select **Create server**, enter the instance name and addresses, check **This server runs MaxLoreServer**, and save.

| Address | Connection | Example or guidance |
| --- | --- | --- |
| Internal address | LoreBox → MaxLoreServer | `lore://127.0.0.1:42337` on the same host |
| Clone address | Lore clients → MaxLoreServer | Use an address your team can reach |
| Hook endpoint | MaxLoreServer → LoreBox | LoreBox gRPC endpoint, e.g. `https://box.example:443` |

### Configure and verify discovery

Download the deployment configuration and merge the user directory, authentication and hook settings into `local.toml`. Only the hook section is shown below. Use the instance registration token and keep it out of version control.

```toml
[hooks.maxloreserver]
enabled = true
mode = "discovery"
endpoint = "https://box.example:443"
token = "<registration-token>"
# Set to false to disable remotely managed command hooks.
managed_command_hooks = true
timeout_ms = 5000
```

Remote commands are enabled by default, even if you omit `managed_command_hooks`. Set it to `false` before restarting unless you trust the administrator to run scripts as the service account.

Start the server or restart it to apply changes. Look for `"phase":"discover"` and `"status":"ready"` in the same entry in `logs/app.log`. Check `selected` for the active operations and phases.

### Configure command hooks

To try a new push check on one test server:

1. Open **Command Hooks** in LoreBox. Select the runtime platform and assign the script to the test server. Newly registered servers do not inherit existing rules.
2. In **Lore Servers**, verify the version, OS and assignment count. Wait for `synced` before testing. The `ready` status only confirms the handshake.
3. Try one push that should pass and one that should fail. Follow the `correlation_id` in `logs/app.log` to inspect each decision.

Linux and macOS use `/bin/sh`. Windows PowerShell support is experimental. If the network fails or a new script contains syntax errors, the server keeps the last valid rules. Writes may be rejected during initial synchronization if no trusted cache exists.

Scripts inherit the service account's file, network and environment access. Limit its privileges, restrict access to `managed-hooks/` and preserve that directory and its permissions during upgrades. Restart after disabling managed commands locally.

## HTTP notifications

To send a notification after a push, replace the discovery section with the following static route. Substitute your receiver URL and restart.

```toml
[hooks.maxloreserver]
enabled = true
mode = "static"
# token = "<shared-token>"

[[hooks.maxloreserver.routes]]
hook_point = "BranchPush"
phase = "post"
url = "https://receiver.example/hooks/lore-push"
```

Run `lore push` in a working copy connected to this server. Have the receiver save the event and return HTTP 2xx. Check for `"status":"confirmed"` in `logs/app.log`. A push may generate multiple events. Deduplicate by source and `event_id`.

For authentication, uncomment the token line and supply a shared secret. All routes use that token and must use HTTPS. The receiver gets `Authorization: Bearer <token>`.

### Check a push and send a message back

Append either or both routes to the static configuration above. Each endpoint receives an HTTP POST with a JSON body.

```toml
[[hooks.maxloreserver.routes]]
hook_point = "BranchPush"
phase = "pre"
url = "https://receiver.example/check"

[[hooks.maxloreserver.routes]]
hook_point = "BranchPush"
phase = "response"
url = "https://receiver.example/message"
```

- **Before the write** (`pre`), return HTTP 2xx with `{"decision":"allow"}` or `{"decision":"deny","message":"Protected branch"}`. Any explicit denial blocks the write. A timeout blocks the write by default. To allow writes on timeout, set `pre_failure_policy = "allow"` in the parent table.
- **After a successful write** (`post`), delivery is asynchronous. Temporary failures are retried. Deduplicate events by `source` and `event_id`.
- **Send a message to the caller** (`response`, BranchPush only) by returning HTTP 2xx with `{"message":"Checks are pending"}`. Use an empty string for no message. Messages appear in configuration order. A timeout preserves messages already received and never rolls back the write.

## Operations and troubleshooting

| Action | Linux / macOS | Windows PowerShell |
| --- | --- | --- |
| Start | `./start.sh` | `.\start.ps1` |
| Reload configuration | `./restart.sh` | `.\restart.ps1` |
| Stop | `./stop.sh` | `.\stop.ps1` |
| Run in foreground | `./start.sh -f` | `.\start.ps1 -Foreground` |

Stop the background process before debugging in the foreground. Back up configuration and data before upgrades.

| Symptom | What to check |
| --- | --- |
| Startup fails | Read `logs/server.log`. Check permissions and port conflicts. gRPC and QUIC default to 42337, HTTP to 42339. |
| Discovery fails | Check the gRPC address, token and certificate. Remote connections require HTTPS. Certificate failures never trigger an HTTP fallback. |
| Missing events | Compare `selected` with the operation and phase. Verify the repository uses the registered instance. |
| Missing notifications | Search `logs/app.log` by `event_id` and `target` for failures, retries and acknowledgments. |

## Local development

Install Git, rustup, Python 3.11+, CMake, native build tools and protoc. The repository pins Rust in `rust-toolchain.toml`. The first build needs access to GitHub and crates.io.

```sh
git clone https://github.com/lorebox/maxloreserver.git
cd maxloreserver
```

Run these commands at the repository root. To contribute, clone your fork in place of the upstream repository.

```sh
git switch -c fix-hook-delivery
cargo build --locked
```

On Linux, macOS or WSL 2, install Make and lsof. Run `make dev/local.toml`, review the ports and data directory, then run `make dev live`. Press Ctrl+C to stop. Change the ports in `dev/local.toml` if a packaged instance already uses the defaults.

## Where to make changes

| Area | Start here |
| --- | --- |
| Hook discovery | `src/discovery.rs` |
| Command synchronization | `src/managed.rs` |
| Static event routing | `src/static_routes.rs` |
| Notification delivery and retries | `src/delivery.rs` |
| Packaging | `tools/build.py` and `packaging/` |

For a first change, open `tests/config.rs` to see how it reads both TOML examples from this README. After editing an example, run the configuration test before the full suite.

## Test and build

Pushes to `main` and pull requests run on Linux AMD64 by default. Manual runs can check one platform or all four. Results stay in GitHub Actions. Only a successful tagged release updates the [release report](releases/README.md).

Run `cargo test --locked` for the Rust suite. During development, use these focused checks:

| Change | Check |
| --- | --- |
| Configuration or README examples | `cargo test --locked --test config` |
| Protocol | Edit `proto/maxloreserver/v1/hook.proto` and run `python3 tests/test_protocol.py` to check the descriptor. For Go interoperability, run `python3 tests/interop.py` with Go 1.27.4, protoc 36.2, protoc-gen-go 1.36.12 and protoc-gen-go-grpc 1.6.2 |
| Build, packaging or lifecycle | Run the Python tests in the [contribution guide](CONTRIBUTING.md) in order |

Run `python3.11 tools/build.py package` or `py -3.11 tools/build.py package` on Windows. Extract the archive from `target/` into a temporary directory and test startup and shutdown with isolated ports and data.

## Contributing

We welcome bug reports, tests, documentation and patches. Include the OS, CPU architecture, version, reproduction steps and sanitized logs. When fixing a bug, reproduce it with a test first.

Push your branch to your fork and open a pull request against `main`. Describe the current and expected behavior, reproduction steps, commands and platforms tested. Use whichever language you prefer. Report vulnerabilities [privately](SECURITY.md).

## License

MaxLoreServer uses [Apache-2.0](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for dependency licenses.
