#!/usr/bin/env bash
# Known advisories in what this site runs: the pinned Python packages, and the container images
# production uses (ours, MariaDB, Redis, swag). It reports and changes nothing; images still reach
# production only on a deploy. Run by the weekly dependency routine after the stack is built:
#
#   ./.github/scripts/security-scan.sh > /somewhere/outside/the/repository
#
# The repository is public: the report goes to the owner, never into a commit, issue or pull request.
set -uo pipefail
cd "$(dirname "$0")/../.."

# The scanner is a download that runs as root, so it is pinned by checksum. Move both together.
TRIVY_VERSION=0.77.0
TRIVY_SHA256=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
tools="${SECURITY_SCAN_TOOLS:-/tmp/security-scan-tools}"
mkdir -p "$tools"
failed=0

echo "== Python packages (requirements.txt) =="
if ! python3 -m pip_audit --version >/dev/null 2>&1; then
    python3 -m pip install --quiet --target "$tools/pip-audit" pip-audit >&2 || failed=1
    export PYTHONPATH="$tools/pip-audit${PYTHONPATH:+:$PYTHONPATH}"
fi
# Exit 1 means advisories were found, which is a finding and not a failure of the scan.
python3 -m pip_audit --requirement requirements.txt --no-deps --disable-pip --desc off
[ $? -gt 1 ] && failed=1

trivy="$tools/trivy"
if [ ! -x "$trivy" ]; then
    archive="$tools/trivy.tgz"
    curl --silent --show-error --fail --location --max-time 300 --output "$archive" \
        "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz" &&
        echo "${TRIVY_SHA256}  ${archive}" | sha256sum --check --quiet &&
        tar --extract --gzip --file "$archive" --directory "$tools" trivy
fi
if [ ! -x "$trivy" ]; then
    echo "The image scanner could not be fetched or failed its checksum; images were NOT scanned." >&2
    exit 1
fi

# What production runs: our image, the database and Redis as compose names them, and the swag pin
# (compose only names swag when NGINX_IMAGE is set, as it is in production).
swag=$(sed -n 's/.*NGINX_IMAGE:+:\${NGINX_TAG:-\([0-9][0-9.]*\)}.*/\1/p' docker-compose.yaml | head -n 1)
images=$(docker compose config --images 2>/dev/null | grep -v '^nginx:' | sort -u)
[ -n "$swag" ] && images="$images lscr.io/linuxserver/swag:$swag"
[ -z "$images" ] && { echo "docker compose named no images; is the stack built?" >&2; exit 1; }

cat >"$tools/one-line-each.py" <<'PY'
import json, sys

try:
    report = json.load(sys.stdin)
except ValueError:
    sys.exit("the scanner gave no report")
found = 0
for result in report.get("Results") or []:
    for row in result.get("Vulnerabilities") or []:
        found += 1
        print(
            f"{row.get('Severity', '?'):8} {row.get('PkgName')} {row.get('InstalledVersion')}"
            f" -> {row.get('FixedVersion')}  {row.get('VulnerabilityID')}  ({result.get('Type')})"
        )
print(f"{found} found")
PY

for image in $images; do
    echo
    echo "== $image: HIGH and CRITICAL with a fix available =="
    "$trivy" image --quiet --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --timeout 15m \
        --format json "$image" | python3 -I "$tools/one-line-each.py" || failed=1
done
exit "$failed"
