set -eu

action=$1
host=$2
upstream_port=$3
listen_port=$4
case "${5:-duplex}" in
    duplex) unit=moq-cloud-direct; table=moq_cloud_direct ;;
    call) unit=moq-cloud-call-direct; table=moq_cloud_call_direct ;;
    *) echo "Expected duplex or call" >&2; exit 1 ;;
esac
rules=/etc/nftables.d/$unit.nft
case "$action" in
    setup|check) ;;
    *) echo "Expected setup or check" >&2; exit 1 ;;
esac

upstream=$(getent ahostsv4 "$host" | awk 'NR == 1 { print $1 }')
if [ -z "$upstream" ]; then
    echo "Could not resolve IPv4 address for $host" >&2
    exit 1
fi

render_rules() {
    # Replace our table atomically whether or not it already exists.
    cat <<EOF
add table ip $table
delete table ip $table
table ip $table {
    counter requests {}
    counter replies {}
    chain prerouting {
        type nat hook prerouting priority dstnat;
        fib daddr type local udp dport $listen_port dnat to $upstream:$upstream_port
    }
    chain postrouting {
        type nat hook postrouting priority srcnat;
        ip daddr $upstream udp dport $upstream_port ct status dnat ct original proto-dst $listen_port masquerade
    }
    chain forward {
        type filter hook forward priority filter;
        ip daddr $upstream udp dport $upstream_port ct status dnat ct original proto-dst $listen_port ct direction original counter name requests
        ip saddr $upstream udp sport $upstream_port ct status dnat ct original proto-dst $listen_port ct direction reply counter name replies
    }
}
EOF
}

if [ "$action" = check ]; then
    render_rules | cmp -s "$rules" - &&
        systemctl is-active --quiet "$unit.service" &&
        [ "$(sysctl -n net.ipv4.ip_forward)" = 1 ]
    exit $?
fi

if [ -n "$(ss -H -uan "sport = :$listen_port")" ]; then
    echo "UDP port $listen_port is already in use" >&2
    exit 1
fi

temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT
render_rules >"$temporary/rules"
nft -c -f "$temporary/rules"
nft_path=$(command -v nft)

install -d /etc/nftables.d
install -m 0644 "$temporary/rules" "$rules"
cat >"/etc/systemd/system/$unit.service" <<EOF
[Unit]
Description=MoQ cloud direct UDP forwarding
Wants=network-online.target
After=network-online.target nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$nft_path -f $rules
ExecReload=$nft_path -f $rules

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$unit.service"
systemctl reload-or-restart "$unit.service"
printf 'net.ipv4.ip_forward = 1\n' >/etc/sysctl.d/90-moq-cloud-direct.conf
sysctl -q -p /etc/sysctl.d/90-moq-cloud-direct.conf
printf 'Forwarding UDP %s to %s:%s\n' "$listen_port" "$upstream" "$upstream_port"
