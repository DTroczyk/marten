#!/bin/sh
# Generates fresh keys into /shared, where the tests read them, then runs sshd.
#   /shared/client_key         private key the tests log in with (authorized for every test user)
#   /shared/host_key.pub       the server's host key, which the tests pin in known_hosts
#   /shared/other_host_key.pub another host key, to test a changed host key
set -eu

rm -f /shared/*
ssh-keygen -q -t ed25519 -N '' -C marten-tests -f /etc/ssh/ssh_host_ed25519_key
ssh-keygen -q -t ed25519 -N '' -C marten-tests -f /shared/client_key
ssh-keygen -q -t ed25519 -N '' -C marten-tests -f /shared/other_host_key
rm /shared/other_host_key
cp /etc/ssh/ssh_host_ed25519_key.pub /shared/host_key.pub
# The test container runs as an arbitrary user; this key exists only for these tests.
chmod 0644 /shared/client_key

for user in runner posix jobs; do
    install -d -m 0700 -o "$user" -g "$user" "/home/$user/.ssh"
    install -m 0600 -o "$user" -g "$user" /shared/client_key.pub "/home/$user/.ssh/authorized_keys"
done

mkdir -p /run/sshd
touch /shared/ready
exec /usr/sbin/sshd -D -e
