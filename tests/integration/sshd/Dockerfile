# A disposable SSH server for the SSH executor tests (make test-ssh). Nothing secret is
# baked in: host keys and the client key are generated at every start (entrypoint.sh).
FROM debian:bookworm-slim

# util-linux (setsid) and procps are part of a typical host; bash is the usual login shell.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends openssh-server bash procps util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/ssh/ssh_host_*

# Two users that differ only in their login shell: bash and dash (/bin/sh).
RUN useradd --create-home --shell /bin/bash --password '*' runner \
    && useradd --create-home --shell /bin/sh --password '*' posix

COPY sshd_config /etc/ssh/sshd_config.d/marten-tests.conf
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh

EXPOSE 22
HEALTHCHECK --interval=1s --timeout=2s --retries=30 \
    CMD test -f /shared/ready && bash -c 'exec 3<>/dev/tcp/127.0.0.1/22'
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
