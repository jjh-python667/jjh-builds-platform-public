#!/bin/sh
set -eu
test -s /run/shipgate/authorized_keys
install -d -m 700 -o shipgate -g shipgate /home/shipgate/.ssh
install -m 600 -o shipgate -g shipgate /run/shipgate/authorized_keys /home/shipgate/.ssh/authorized_keys
mkdir -p /run/sshd
ssh-keygen -A
nginx
exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no \
    -o PermitRootLogin=no -o AllowUsers=shipgate
