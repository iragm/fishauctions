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
    livepatch=$(canonical-livepatch status --format json 2>/dev/null || echo '{"error": "status failed"}')
fi

pending=""
if command -v apt-get >/dev/null 2>&1; then
    pending=$(apt-get -s -o Debug::NoLocking=1 dist-upgrade 2>/dev/null | grep -c '^Inst ' || true)
fi

# Docker's own packages come from Docker's apt repository, which Ubuntu's automatic security updates
# leave alone unless it was added to them, so say what is installed and whether an upgrade waits.
docker_engine=$(dpkg-query -W -f '${Version}' docker-ce 2>/dev/null || true)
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
LIVEPATCH="$livepatch" PENDING="$pending" OUT="$out" \
DOCKER_ENGINE="$docker_engine" DOCKER_WAITING="$docker_waiting" DOCKER_AUTO="$docker_auto" python3 -I - <<'PY'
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
    "docker": {
        "engine": env["DOCKER_ENGINE"] or None,
        "upgrades_waiting": env["DOCKER_WAITING"].split(),
        "updated_automatically": env["DOCKER_AUTO"] == "true",
    },
}
tmp = env["OUT"] + ".tmp"
with open(tmp, "w") as handle:
    json.dump(state, handle, indent=1)
os.replace(tmp, env["OUT"])
PY
