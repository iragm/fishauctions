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
PIP_AUDIT_VERSION=2.10.1
# A fresh private directory every run: a cached scanner would outlive a pin bump, and a fixed path in
# /tmp is somewhere another user could leave a binary for this script to run.
tools=$(mktemp -d)
trap 'rm -rf "$tools"' EXIT
failed=0

echo "== Python packages (requirements.txt) =="
python3 -m pip install --quiet --target "$tools/pip-audit" "pip-audit==${PIP_AUDIT_VERSION}" >&2
# pip-audit exits 1 both for "advisories found" and for "could not ask", so the report is read, not
# the exit status: no parseable answer is a failed scan, never a clean one.
{ PYTHONPATH="$tools/pip-audit" python3 -m pip_audit --requirement requirements.txt --no-deps --disable-pip \
    --format json 2>"$tools/pip-audit.err" || true; } | python3 -I -c '
import json, sys

try:
    rows = json.load(sys.stdin)["dependencies"]
except (ValueError, KeyError, TypeError):
    sys.exit("pip-audit gave no report; Python packages were NOT checked")
found = 0
for row in rows:
    for vuln in row.get("vulns") or []:
        found += 1
        fixed = ", ".join(vuln.get("fix_versions") or []) or "no fixed release yet"
        print(row.get("name"), row.get("version"), "->", fixed, "", vuln.get("id"))
print(f"{found} found in {len(rows)} packages")
' || { failed=1; tail -n 5 "$tools/pip-audit.err" >&2; }

trivy="$tools/trivy"
archive="$tools/trivy.tgz"
curl --silent --show-error --fail --location --max-time 300 --output "$archive" \
    "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz" &&
    echo "${TRIVY_SHA256}  ${archive}" | sha256sum --check --quiet &&
    tar --extract --gzip --file "$archive" --directory "$tools" trivy
if [ ! -x "$trivy" ]; then
    echo "The image scanner could not be fetched or failed its checksum; images were NOT scanned." >&2
    exit 1
fi

# What production runs: our image, the database and Redis as compose names them, and the swag pin
# (compose only names swag when NGINX_IMAGE is set, as it is in production). These are the images on
# this machine, as built and pulled today; how old production's own are is in site_health (os.docker).
if ! images=$(docker compose config --images | grep -v '^nginx:' | sort -u) || [ -z "$images" ]; then
    echo "docker compose named no images (is there a .env, and is the stack built?); images were NOT scanned." >&2
    exit 1
fi
swag=$(sed -n 's/.*NGINX_IMAGE:+:\${NGINX_TAG:-\([0-9][0-9.]*\)}.*/\1/p' docker-compose.yaml | head -n 1)
if [ -n "$swag" ]; then
    images="$images lscr.io/linuxserver/swag:$swag"
else
    echo "The swag pin was not found in docker-compose.yaml; swag was NOT scanned." >&2
    failed=1
fi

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
