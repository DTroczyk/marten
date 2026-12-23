# Running scripts on the Docker host over SSH

Scripts with `run.target: host` run on the Docker host, not in the container: backups of host disks, maintenance, tools installed only on the host. Marten reaches the host over SSH as a dedicated, limited user ([ADR 0004](adr/0004-run-host-scripts-over-ssh.md)). The container never gets the Docker socket or `privileged` mode.

The boundary is the host user's own rights. Anyone who can use the panel can run any command as that user (a host script's `run.command` is an arbitrary command line), and so can any local script, because local scripts can read Marten's private key in `/config/ssh/`. `sudoers` limits only what runs as root. Give the user no more rights than the host scripts need.

This guide sets up:

1. a dedicated host user,
2. a key pair used only by Marten,
3. `authorized_keys` options that allow nothing but running commands, from the container only,
4. `sudoers` rules for the few commands that need root,
5. the pinned host key in `known_hosts`,
6. Marten's settings.

The commands assume a Debian/Ubuntu host, the compose file from the [README](../README.md#installation) in `/srv/marten` (so `./config` there is `/config` in the container) and a host user called `runner`. As in the README, run them as the non-root user whose ids are `PUID`/`PGID`, so the files you create are readable by the app; `sudo` is used only for system files. Adjust names and paths to your setup.

## What leaves the container

A host run sends the host only:

- `run.command` from the manifest, exactly as written,
- `RUN_ID`, `RUN_TRIGGER` and the `PARAM_*` variables of the run, as `KEY=<shell-quoted value>` prefixes of the command.

**Host runs receive no script secrets in v1**, and no other variable of the app or the container. `RUN_OUTPUT_DIR` does not exist on the host. Keep the credentials a host script needs on the host, readable only by the user that runs it.

Parameter values are part of the remote command line, so other users on the host can see them (`ps`, `/proc`) while the run lasts. Do not put sensitive data in parameters of host scripts.

The command's output comes back over the same SSH session, and Marten stops a run by signalling the command as the SSH user. See [Stopping a host run, and losing the session](#stopping-a-host-run-and-losing-the-session) for what this means for commands run as root.

## Requirements on the host

- An SSH server (OpenSSH) reachable from the container.
- For the SSH user: a POSIX-compatible login shell (`sh`, `bash`, `dash`, `zsh`), `setsid` (util-linux, present on common Linux distributions) and `kill`. Each command runs in its own process group, so a timeout or shutdown ends it with everything it started, as long as it runs as the SSH user (see below).

## Stopping a host run, and losing the session

On timeout or when the app shuts down, Marten runs `kill` **as the SSH user** on the run's process group: SIGTERM, then SIGKILL. Two consequences matter for commands that run as root through `sudo` (step 4):

- **They may not be stopped.** `sudo` passes SIGTERM on to the command it started, so a command that simply ends on SIGTERM stops as usual. (This was verified with the classic `sudo` from sudo.ws, which Marten runs without a terminal; other implementations such as sudo-rs may behave differently, so check yours before relying on it.) Everything else runs as root, and the kernel refuses the SSH user's signals for it: SIGKILL ends only `sudo` and the user's own shell. A root command that ignores or handles SIGTERM, needs longer than the grace period to clean up (10 seconds on timeout, 3 on shutdown), or leaves other processes behind, keeps running on the host. Marten then checks the group and writes a `marten:` line to the run log (and a warning to the app log): *the command may still be running on host …: could not stop process group … (Operation not permitted)*. The run is recorded as timed out or interrupted, but the command runs on until it finishes. Set the script's `timeout` above its longest expected duration; if it needs a hard limit, enforce it on the host (e.g. with `timeout` from coreutils inside the root-owned wrapper below).
- **Losing the SSH session can kill them half-way, without their cleanup.** The command's output goes back over the SSH session. When the session is gone (container restart or upgrade, a timeout that could not stop the command, a lost network), its stdout and stderr are a closed pipe, and the next write raises SIGPIPE. Its default action ends a shell script at once; even a `trap cleanup EXIT` that bash still runs dies at its first `echo`. A backup script can leave a disk mounted this way.

Commands that run as the SSH user are stopped normally, so this concerns mainly `sudo`. For those, use the root-owned wrapper from step 4: it keeps reading the command's output after the session is gone, so the command never writes into a closed pipe, runs to its end and cleans up.

## 1. Create the host user

```sh
sudo useradd --create-home --shell /bin/bash runner
```

Do not give it a password (it logs in only with Marten's key) and do not add it to the `sudo`, `docker` or other privileged groups. Membership in `docker` would give it root on the host.

## 2. Generate Marten's key

Marten uses its own key and nothing else: no SSH agent, no passwords, no `~/.ssh/config`. The key must be **unencrypted** (Marten cannot enter a passphrase), so protect the file instead.

```sh
cd /srv/marten
mkdir -p config/ssh
ssh-keygen -t ed25519 -N "" -C marten -f config/ssh/id_ed25519
chmod 700 config/ssh
chmod 600 config/ssh/id_ed25519
```

This creates `config/ssh/id_ed25519` (private key, read by Marten as `/config/ssh/id_ed25519`) and `config/ssh/id_ed25519.pub` (the public key for the next step). Use this key for nothing else.

## 3. Authorize the key with restrictions

Pin the subnet of the network the Marten container uses. Its connections arrive at the host with the container's address on that network. Docker picks the subnet from its default pools (ranges in `172.16.0.0/12` and `192.168.0.0/16`) and may pick a different one when the network is recreated, so pin it in `compose.yaml`. Choose a range that no other Docker network and nothing on your LAN uses:

```yaml
networks:
  default:
    ipam:
      config:
        - subnet: 172.30.0.0/24
```

The subnet applies when the network is created, so recreate it with `docker compose down` and `docker compose up -d`. Check it with:

```sh
docker network inspect marten_default --format '{{(index .IPAM.Config 0).Subnet}}'
```

`marten_default` is the default network of a compose project in a folder called `marten`; `docker network ls` lists yours.

Install the public key for `runner` with the `from=` and `restrict` options:

```sh
sudo install -d -m 700 -o runner -g runner /home/runner/.ssh
printf 'from="172.30.0.0/24",restrict %s\n' "$(cat config/ssh/id_ed25519.pub)" \
  | sudo tee /home/runner/.ssh/authorized_keys >/dev/null
sudo chown runner:runner /home/runner/.ssh/authorized_keys
sudo chmod 600 /home/runner/.ssh/authorized_keys
```

The resulting line looks like this (key shortened):

```
from="172.30.0.0/24",restrict ssh-ed25519 AAAAC3Nz...example marten
```

- `from="..."`: the key is accepted only from these addresses (comma-separated IPs or CIDR ranges).
- `restrict` (OpenSSH 7.2 and later) turns off port, agent and X11 forwarding, terminal allocation and `~/.ssh/rc`. Marten needs none of them: it only runs commands, without a terminal and with empty standard input.

On older OpenSSH versions use the explicit options instead:

```
from="172.30.0.0/24",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAAC3Nz...example marten
```

Do not add `command="..."`: Marten runs `run.command` inside a small wrapper (process group handling) and stops timed-out runs with `kill` over a second channel, so a forced command would break every run.

If the host has a firewall, allow port 22 (or your SSH port) from the container network.

## 4. Allow specific commands as root with `sudoers`

Most host scripts should run as `runner` itself. When a script really needs root (mounting disks, reading all files for a backup), allow exactly that command and nothing else.

A command run through `sudo` may not be stopped by Marten, and losing the SSH session can kill it before its cleanup (see [Stopping a host run, and losing the session](#stopping-a-host-run-and-losing-the-session)). So do not put the script itself in `sudoers`, but a small root-owned wrapper that runs it and keeps reading its output, e.g. `/usr/local/sbin/marten-backup-offsite`:

```bash
#!/bin/bash
# Runs the offsite backup as root for Marten. When Marten's SSH session is gone, the first
# cat fails to write and ends; the second one reads the rest of the output and discards it,
# so the backup never writes into a closed pipe and always runs its cleanup. SIGTERM, which
# sudo passes on when Marten stops the run, is caught so the wrapper keeps waiting for it.
trap : TERM
set -o pipefail
/opt/scripts/backup.sh --offsite 2>&1 | { cat || cat >/dev/null; }
```

- `pipefail` makes the wrapper exit with the backup's own exit status.
- `2>&1` sends the script's stderr through the same pipe, so the run log shows all of its output as stdout.
- Put the script's arguments in the wrapper, so `sudoers` can allow the wrapper without any. To pass Marten's parameters, use variables (see `env_keep` below) rather than arguments.
- `trap : TERM` keeps the wrapper (and so `sudo`) running until the backup ends, with its exit status. Without it, the SIGTERM that `sudo` passes on ends the wrapper at once and `sudo` with it; the backup goes on without them and its exit status is lost. Use `trap :`, not `trap ''`: an ignored signal would be inherited by the backup, a caught one is not.
- Marten therefore cannot stop the script behind the wrapper: it always runs to its end, and a stopped run gets the `marten:` line described above. Set `timeout` with that in mind, or limit the run time inside the wrapper, e.g. `timeout 5h /opt/scripts/backup.sh --offsite 2>&1 | …` (the script then gets SIGTERM and must clean up on it). Without `--foreground`, coreutils `timeout` moves the script into its own process group, so Marten's check no longer sees it and a stopped run gets no warning.

Edit a drop-in file with `visudo`, which checks the syntax before saving:

```sh
sudo visudo -f /etc/sudoers.d/marten-runner
```

```
# Marten's host user may run these commands as root, without a password, and nothing else.
Defaults:runner env_keep += "RUN_ID RUN_TRIGGER PARAM_*"
runner ALL=(root) NOPASSWD: /usr/local/sbin/marten-backup-offsite ""
```

- List the full path and, if the command takes arguments, the exact arguments. A command without arguments in `sudoers` allows it with **any** arguments; `/usr/local/sbin/marten-backup-offsite ""` allows it only without arguments.
- `sudo` clears the environment, so the `env_keep` line passes Marten's `RUN_*` and `PARAM_*` variables on to the wrapper and the script it starts. Leave it out if the script does not need them. Treat these values as untrusted input in a script that runs as root.
- The wrapper, the script and every folder above them must be owned by root and not writable by `runner`, otherwise `runner` could change what runs as root:

  ```sh
  sudo chown root:root /usr/local/sbin/marten-backup-offsite /opt/scripts /opt/scripts/backup.sh
  sudo chmod 755 /usr/local/sbin/marten-backup-offsite /opt/scripts /opt/scripts/backup.sh
  ```

- Never allow shells, editors, interpreters (`bash`, `python`, `vi`) or commands that run other commands (`find -exec`, `tar --to-command`), and never `ALL`.

Call the wrapper with `sudo -n` in the manifest, so a missing rule fails at once instead of waiting for a password:

```yaml
name: Backup offsite
run:
  target: host
  command: sudo -n /usr/local/sbin/marten-backup-offsite
timeout: 6h
```

## 5. Pin the host key in `known_hosts`

Marten connects only to a host whose key is listed in its `known_hosts` file (`/config/ssh/known_hosts` by default). An unknown or changed key refuses the connection; the run fails to start with a `marten:` message explaining why. There is no "accept on first use".

The entry must name the host exactly as `SSH_HOST` does, and as `[address]:port` when `SSH_PORT` is not 22. On the host itself, the safest way is to build the entry from the host's own public key file, which needs no network at all. With `SSH_HOST=host.docker.internal`:

```sh
cd /srv/marten
awk '{ print "host.docker.internal", $1, $2 }' /etc/ssh/ssh_host_ed25519_key.pub > config/ssh/known_hosts
```

For a different port, e.g. 2222, write `[host.docker.internal]:2222` as the first field.

Alternatively, scan the key over the network and **check its fingerprint** before trusting it:

```sh
ssh-keyscan -t ed25519 -p 22 192.0.2.10 > /tmp/scanned_key
ssh-keygen -lf /tmp/scanned_key                       # fingerprint you received
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub      # fingerprint of the host, run on the host
```

Both commands must print the same `SHA256:...` fingerprint. Only then copy the line into `config/ssh/known_hosts`, replacing the first field with the value of `SSH_HOST` if it differs.

When the host key changes (reinstall, new SSH server keys), host runs fail until you update this file; that is the point of pinning.

## 6. Configure Marten

Set these variables in the compose file (they are commented out in the example `compose.yaml`):

| Variable | Default | Notes |
| --- | --- | --- |
| `SSH_HOST` | none | address of the host; setting it defines the host named `host` for `run.target` |
| `SSH_PORT` | `22` | |
| `SSH_USER` | the app's user name (`marten`) | set it to the host user, e.g. `runner` |
| `SSH_KEY_PATH` | `/config/ssh/id_ed25519` | `CONFIG_DIR/ssh/id_ed25519`; unencrypted private key |
| `SSH_KNOWN_HOSTS_PATH` | `/config/ssh/known_hosts` | `CONFIG_DIR/ssh/known_hosts` |

The container reaches the Docker host through `host.docker.internal`. On Linux this name exists only when you map it to the host gateway:

```yaml
services:
  marten:
    environment:
      SSH_HOST: host.docker.internal
      SSH_USER: runner
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

You can also use the host's address on your network instead (then pin the key under that address).

Without `SSH_HOST`, no host is configured and a manifest with `run.target: host` is listed with a validation error. The key and `known_hosts` are read at every run, so fixing them needs no restart.

## 7. Test it

1. Put a test script in the scripts folder, e.g. `scripts/host-check/script.yaml`:

   ```yaml
   name: Host check
   run:
     target: host
     command: 'echo "run $RUN_ID as $(id -un) on $(hostname)"'
   timeout: 1m
   ```

2. Open it in the panel and run it. The log should show the line with the `runner` user.
3. If it fails to start, the log's `marten:` line says why:
   - *not in its known_hosts file or has changed*: the entry in `known_hosts` does not match `SSH_HOST` (and port) or the key; see step 5.
   - *did not accept Marten's SSH key*: check `authorized_keys`, its permissions and the `from=` range (the host's `/var/log/auth.log` or `journalctl -u ssh` shows the refused address).
   - *cannot read the SSH client key* / *is not an unencrypted private key*: check the path, the owner (`PUID`) and that the key has no passphrase.
   - *timed out* / *cannot connect*: check `SSH_HOST`, `extra_hosts` and the firewall.

Remove the test script when done.
