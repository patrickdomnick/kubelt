#!/bin/sh
# Block every outgoing connection of the kublet-frame container (subnet of the kube-frame
# network in compose.yml). Replies to the reverse proxy's requests still flow: they belong to
# connections the host opened (conntrack ESTABLISHED), not NEW ones from the container.
#
# DSM: Control Panel > Task Scheduler > Create > Triggered Task > User-defined script,
#      user root, event "Boot-up", script:  sh /volume1/docker/kublet-hub/nas/frame-egress.sh
# Also add the same script as a Scheduled Task every hour: DSM rebuilds its firewall chains
# when its rules change. The script is idempotent; running it again changes nothing.
#
# Synology specifics (DSM 7.4, Docker 24):
# - DSM's iptables library redirects the built-in chain names INPUT and FORWARD to its own
#   names, so "iptables -I INPUT ..." does not reach the real INPUT chain (often: "No chain").
# - DSM rebuilds FORWARD as just "-j FORWARD_FIREWALL", so Docker's DOCKER-USER is never used.
# So the DROP goes at the top of every chain that the real INPUT and FORWARD jump to
# unconditionally (e.g. MAILSERVER_PLUS, INPUT_FIREWALL, FORWARD_FIREWALL): whichever of them
# a packet enters first, the DROP is the first rule it meets.
set -u

SUBNET="${FRAME_SUBNET:-172.30.99.0/24}"
RULE="-s $SUBNET -m conntrack --ctstate NEW -j DROP"
IPT=iptables   # DSM's wrapper: retries while another process holds the xtables lock

# Docker creates its chains when it starts; wait for that after boot (up to 5 minutes).
i=0
while ! $IPT -n -L DOCKER >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -gt 60 ]; then
        echo "frame-egress: Docker's chains not found (is Container Manager running?)" >&2
        exit 1
    fi
    sleep 5
done

# Chains the real INPUT and FORWARD jump to without conditions ("-A INPUT -j NAME").
TARGETS=$($IPT -t filter -S | sed -n -E 's/^-A (INPUT|FORWARD) -j ([A-Za-z0-9_-]+)$/\2/p' | sort -u)
TARGETS="$TARGETS DOCKER-USER"   # used on Docker setups that keep their FORWARD jumps

ok=1
for chain in $TARGETS; do
    $IPT -n -L "$chain" >/dev/null 2>&1 || continue
    # always rule 1: remove copies (they may have been pushed down), then insert at the top.
    # Bounded, so a misbehaving tool can never make this loop forever.
    n=0
    # shellcheck disable=SC2086
    while [ "$n" -lt 5 ] && $IPT -C "$chain" $RULE 2>/dev/null; do $IPT -D "$chain" $RULE 2>/dev/null; n=$((n + 1)); done
    # shellcheck disable=SC2086
    $IPT -I "$chain" 1 $RULE || ok=0
    first=$($IPT -S "$chain" | sed -n 2p)
    case "$first" in
        *"$SUBNET"*DROP*) echo "frame-egress: $chain starts with the DROP" ;;
        *) echo "frame-egress: WARNING $chain does not start with the DROP (first: $first)"; ok=0 ;;
    esac
done

for parent in INPUT FORWARD; do
    if ! $IPT -t filter -S | grep -q -E "^-A $parent -j "; then
        echo "frame-egress: WARNING the real $parent chain has no jumps (DSM firewall off?); $parent is NOT filtered"
        ok=0
    fi
done

if [ "$ok" = 1 ]; then
    echo "frame-egress: NEW connections from $SUBNET are dropped (chains: $(echo $TARGETS))"
else
    exit 1
fi
