#!/bin/sh
# Writes the host's OS patch state to logs/os_patches.json for site_health to read.
# Read-only: it changes no package and needs no root. Run daily by fishauctions-os-patches.timer;
# installed with the deploy timer (deploy/poller.py's docstring).
set -eu

out="${1:-$(dirname "$0")/../logs/os_patches.json}"

running=$(uname -r)
newest=$(ls /boot/vmlinuz-* 2>/dev/null | sed 's|^/boot/vmlinuz-||' | sort -V | tail -n 1 || true)

reboot_since=""
reboot_pkgs=""
if [ -e /var/run/reboot-required ]; then
    reboot_since=$(stat -c %Y /var/run/reboot-required)
    [ -r /var/run/reboot-required.pkgs ] && reboot_pkgs=$(sort -u /var/run/reboot-required.pkgs | tr '\n' ' ')
fi

livepatch=""
if command -v canonical-livepatch >/dev/null 2>&1; then
    # The client only answers root, and this unit runs without it (NoNewPrivileges also stops the snap
    # from starting). The kernel says the same thing to anyone: a patch that is loaded and enabled.
    livepatch=$(canonical-livepatch status --format json 2>/dev/null || true)
    if [ -z "$livepatch" ]; then
        loaded=""
        for patch in /sys/kernel/livepatch/*/; do
            [ "$(cat "$patch/enabled" 2>/dev/null)" = "1" ] && loaded="$loaded $(basename "$patch")"
        done
        if [ -n "$loaded" ]; then
            livepatch="{\"Status\": [{\"Livepatch\": {\"State\": \"applied\", \"Version\": \"${loaded# }\"}}]}"
        else
            livepatch='{"Status": [{"Livepatch": {"State": "none-loaded"}}]}'
        fi
    fi
fi

pending=""
security=""
if command -v apt-get >/dev/null 2>&1; then
    simulated=$(apt-get -s -o Debug::NoLocking=1 dist-upgrade 2>/dev/null || true)
    pending=$(printf '%s\n' "$simulated" | grep -c '^Inst ' || true)
    # The ones from a security pocket. The automatic updates install these within a day, so the reader
    # only minds when the same count has been waiting longer (the previous file says since when).
    security=$(printf '%s\n' "$simulated" | grep '^Inst ' | grep -ci 'security' || true)
fi

# Docker's own packages come from Docker's apt repository, which Ubuntu's automatic security updates
# leave alone unless it was added to them, so say what is installed and whether an upgrade waits.
docker_engine=$(dpkg-query -W -f '${Version}' docker-ce 2>/dev/null || dpkg-query -W -f '${Version}' docker.io 2>/dev/null || true)
# When each running container's image was built: an image scan elsewhere sees today's images, and only
# this says how far behind the ones in use are. Empty when this user can't reach Docker.
images=""
if command -v docker >/dev/null 2>&1; then
    images=$(docker ps --format '{{.Image}}' 2>/dev/null | sort -u | while read -r image; do
        printf '%s %s\n' "$image" "$(docker image inspect --format '{{.Created}}' "$image" 2>/dev/null)"
    done || true)
fi
docker_waiting=""
if command -v apt-get >/dev/null 2>&1; then
    docker_waiting=$(apt-get -s -o Debug::NoLocking=1 dist-upgrade 2>/dev/null |
        awk '$1 == "Inst" && $2 ~ /^(docker|containerd)/ {print $2}' | sort -u | tr '\n' ' ' || true)
fi
docker_auto=false
if grep -rqsE '^[^/#]*(Docker|download\.docker\.com)' /etc/apt/apt.conf.d/*unattended-upgrades* 2>/dev/null; then
    docker_auto=true
fi

RUNNING="$running" NEWEST="$newest" REBOOT_SINCE="$reboot_since" REBOOT_PKGS="$reboot_pkgs" \
LIVEPATCH="$livepatch" PENDING="$pending" SECURITY="$security" OUT="$out" \
IMAGES="$images" DOCKER_ENGINE="$docker_engine" DOCKER_WAITING="$docker_waiting" DOCKER_AUTO="$docker_auto" python3 -I - <<'PY'
import json, os, time
from datetime import datetime, timezone

env = os.environ
since = env["REBOOT_SINCE"]
livepatch = None
if env["LIVEPATCH"]:
    try:
        raw = json.loads(env["LIVEPATCH"])
        kernels = raw.get("Status") or [{}]
        patch = (kernels[0] or {}).get("Livepatch") or {}
        livepatch = {
            "state": patch.get("State", raw.get("error", "unknown")),
            "check_state": patch.get("CheckState"),
            "version": patch.get("Version"),
            "fixes": len(patch.get("Fixes") or []) if isinstance(patch.get("Fixes"), list) else None,
            "last_check": raw.get("Last-Check"),
        }
    except (ValueError, AttributeError, IndexError, TypeError):
        livepatch = {"state": "unreadable"}
# Since when security upgrades have been waiting: carried over from the last file while any still are.
security = int(env["SECURITY"]) if env["SECURITY"].isdigit() else None
security_since = None
if security:
    try:
        with open(env["OUT"]) as handle:
            before = json.load(handle)
        if before.get("security_upgrades"):
            security_since = datetime.fromisoformat(before["security_upgrades_since"]).isoformat()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    security_since = security_since or datetime.now(timezone.utc).isoformat(timespec="seconds")
state = {
    "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "running_kernel": env["RUNNING"],
    "newest_installed_kernel": env["NEWEST"] or None,
    "reboot_required": bool(since),
    "reboot_required_since": datetime.fromtimestamp(int(since), timezone.utc).isoformat() if since else None,
    "reboot_required_days": round((time.time() - int(since)) / 86400, 1) if since else None,
    "reboot_required_packages": env["REBOOT_PKGS"].split(),
    "livepatch": livepatch,
    "pending_upgrades": int(env["PENDING"]) if env["PENDING"].isdigit() else None,
    "security_upgrades": security,
    "security_upgrades_since": security_since,
    "docker": {
        "engine": env["DOCKER_ENGINE"] or None,
        "upgrades_waiting": env["DOCKER_WAITING"].split(),
        "updated_automatically": env["DOCKER_AUTO"] == "true",
        "images_built": dict(line.split(" ", 1) for line in env["IMAGES"].splitlines() if " " in line.strip()),
    },
}
tmp = env["OUT"] + ".tmp"
with open(tmp, "w") as handle:
    json.dump(state, handle, indent=1)
os.replace(tmp, env["OUT"])
PY
