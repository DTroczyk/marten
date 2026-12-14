"""Hosts that scripts can target besides ``local``, looked up by name (spec §11).

In v0.1 the ``SSH_*`` settings define one host named ``host``. Everything else looks hosts
up by name through :func:`hosts_from_settings`, so more named hosts can be added later
without touching the runner or the manifest format.
"""

from dataclasses import dataclass
from pathlib import Path

from marten.config import Settings

SSH_HOST_NAME = "host"
"""Name of the host defined by the ``SSH_*`` settings, used as ``run.target`` in manifests."""


@dataclass(frozen=True)
class HostConfig:
    """How to reach one host over SSH."""

    name: str
    address: str
    port: int
    user: str | None
    """``None`` uses the app's own user name, like ``ssh`` without ``-l``."""
    key_path: Path
    """Private key used only by Marten; it must not be protected by a passphrase."""
    known_hosts_path: Path
    """``known_hosts`` file that pins the host's key."""


def hosts_from_settings(settings: Settings) -> dict[str, HostConfig]:
    """The configured hosts by name: ``host`` when ``SSH_HOST`` is set, otherwise none."""
    if not settings.ssh_host:
        return {}
    host = HostConfig(
        name=SSH_HOST_NAME,
        address=settings.ssh_host,
        port=settings.ssh_port,
        user=settings.ssh_user,
        key_path=_filled_in(settings.ssh_key_path),
        known_hosts_path=_filled_in(settings.ssh_known_hosts_path),
    )
    return {host.name: host}


def _filled_in(path: Path | None) -> Path:
    """A path setting that validation fills in from ``CONFIG_DIR`` when it is not set."""
    if path is None:
        msg = "SSH paths are only known for settings created by load_settings()"
        raise ValueError(msg)
    return path
