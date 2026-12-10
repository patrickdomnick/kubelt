#!/bin/sh
# Block every outgoing connection of the kublet-frame container (subnet of the kube-frame
# network in compose.yml). Replies to the reverse proxy's requests still flow: they belong to
# connections the host opened (conntrack ESTABLISHED), not NEW ones from the container.
#
# DSM: Control Panel > Task Scheduler > Create > Triggered Task > User-defined script,
#      user root, event "Boot-up", script:  sh /volume1/docker/kublet-hub/nas/frame-egress.sh
# Also add the same script as a Scheduled Task every hour: DSM's firewall rebuilds INPUT when
# its rules change. The script is idempotent; running it again changes nothing.
set -u

SUBNET="${FRAME_SUBNET:-172.30.99.0/24}"
RULE="-s $SUBNET -m conntrack --ctstate NEW -j DROP"

# Docker creates DOCKER-USER when it starts; wait for it after boot (up to 5 minutes).
i=0
while ! iptables -n -L DOCKER-USER >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -gt 60 ]; then
        echo "frame-egress: DOCKER-USER chain not found (is Container Manager running?)" >&2
        exit 1
    fi
    sleep 5
done

# to the LAN and the internet (forwarded traffic)
# shellcheck disable=SC2086
iptables -C DOCKER-USER $RULE 2>/dev/null || iptables -I DOCKER-USER $RULE
# to the NAS itself (DSM, SMB, the home hub on 8199, ...)
# shellcheck disable=SC2086
iptables -C INPUT $RULE 2>/dev/null || iptables -I INPUT $RULE

echo "frame-egress: NEW connections from $SUBNET are dropped"
