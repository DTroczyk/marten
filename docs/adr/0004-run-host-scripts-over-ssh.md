# 4. Run host scripts over SSH

Date: 2026-12-11

## Status

Accepted

## Context

Some scripts must run on the Docker host, not in the container: backups of host disks, system maintenance, tools installed only on the host. Ways to reach the host from a container:

1. Mount the Docker socket and start helper containers. Gives the app root-equivalent control of the host.
2. Run the container `privileged` with host namespaces. Same problem, worse isolation.
3. SSH to the host as a dedicated, limited user.

## Decision

Run host scripts over **SSH** with asyncssh:

- a dedicated host user (e.g. `runner`) and a key used only by Marten, stored in `/config/ssh/`;
- recommended `authorized_keys` options: `from="<docker network>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding`;
- root only for specific commands through `sudoers`;
- the host key is pinned via `known_hosts`; an unknown or changed key aborts the run;
- parameters are passed as `KEY=<shlex.quote(value)>` prefixes; secrets are not sent to the host in v1.

The container never gets the Docker socket or `privileged`.

## Consequences

- The host decides exactly what Marten may do, with standard Unix tools.
- Setup needs a few manual steps on the host, documented in `docs/host-ssh-setup.md`.
- Targets are looked up by name, so more SSH hosts can be added later without changing the manifest format (ADR 0008).
