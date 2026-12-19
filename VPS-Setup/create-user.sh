#!/usr/bin/env bash
# Run explicitly as a host administrator. Only creates a new unprivileged user.
set -euo pipefail
umask 077
fail(){ echo "$1" >&2; exit 1; }
[[ $EUID == 0 && $# == 2 ]] || fail 'Expected an administrator, new username and Ed25519 public key blob.'
user=$1
key=$2
[[ $user == claudedev ]] || fail 'Use the dedicated claudedev username.'
[[ $key =~ ^[a-zA-Z0-9+/]{68}$ ]] || fail 'Expected an Ed25519 public key.'
for cmd in ssh-keygen getent useradd install systemctl python3; do command -v "$cmd" >/dev/null || fail "Missing $cmd"; done
printf 'ssh-ed25519 %s\n' "$key" | ssh-keygen -lf - | grep -q '(ED25519)$' || fail 'Invalid public key.'
home=/home/$user
[[ -d /home && ! -L /home && ! -e $home && ! -L $home ]] || fail 'Unexpected or existing home. No change.'
if getent passwd "$user" >/dev/null || getent group "$user" >/dev/null; then fail 'Existing user or group. No change.'; fi
[[ -d /run/systemd/system && -e /sys/fs/cgroup/cgroup.controllers ]] || fail 'Requires a systemd VPS with cgroup v2.'
budget=$(python3 -I - <<'PY'
# INSERT_RESOURCE_BUDGET
PY
)
[[ $budget =~ ^[0-9]+\ [0-9]+\ [0-9]+$ ]] || fail 'Run New-DevVps.ps1 to measure the host before creating the account.'
read -r mem cpu tasks <<< "$budget"
echo "Shared Remote SSH limits for $user are $mem MiB, $cpu% CPU and $tasks tasks."
useradd --create-home --user-group --home-dir "$home" --shell /bin/bash "$user"
chmod 700 "$home"
[[ $(id -Gn "$user") == "$user" ]] || fail 'Unexpected memberships. Review before granting access.'
[[ ! -e $home/.ssh && ! -L $home/.ssh ]] || fail 'Skeleton contains SSH files. Review before granting access.'
unit="user-$(id -u "$user").slice"
directory="/etc/systemd/system/$unit.d"
[[ ! -e $directory && ! -L $directory ]] || fail 'Existing unit overrides. Review before granting access.'
install -d -m 755 "$directory"
config="$directory/90-claude-dev.conf"
cat > "$config" <<EOF
[Slice]
CPUQuota=$cpu%
CPUWeight=20
MemoryHigh=$((mem*4/5))M
MemoryMax=${mem}M
MemorySwapMax=0
TasksMax=$tasks
EOF
chmod 644 "$config"
systemctl daemon-reload
[[ $(systemctl show "$unit" -p MemoryMax --value) == $((mem*1048576)) ]] || fail 'systemd rejected the account limit. Review before granting access.'
install -d -m 700 -o "$user" -g "$user" "$home/.ssh"
printf 'no-agent-forwarding,no-X11-forwarding ssh-ed25519 %s\n' "$key" | install -m 600 -o "$user" -g "$user" /dev/stdin "$home/.ssh/authorized_keys"
echo "Created $user. Verify a new SSH connection before closing the administrator session."
