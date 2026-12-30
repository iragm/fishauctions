#! /usr/bin/env bash
set -euo pipefail

UPGRADE_DEPS=''

usage() {
  cat << EOF >&2
Usage: $0 [OPTIONS]
Options:
-u, --upgrade  Upgrade all dependencies to the latest version
               DEFAULT: Without setting this flag, only new dependencies are added
-h, --help     Show this message and exit
EOF
}

process_args() {
    while test $# -gt 0
    do
      case "$1" in
          --upgrade | -u) UPGRADE_DEPS='--upgrade'
              ;;
          --help | -h) usage;
              exit 0
              ;;
          *) usage;
              exit 1;
              ;;
      esac
      shift
  done
}

process_args "$@"

docker compose up -d

# Latest pip: pip-tools 7.7 needs pip 26 (pip<25 broke pip-compile)
docker exec -u root django python -m pip install --upgrade --no-cache-dir pip setuptools wheel

# Run pip-compile inside the container as root to avoid permission issues.
# --generate-hashes: with a hash on every line pip refuses anything that isn't the file that was
# resolved here, so a package swapped on the index fails the build instead of being installed.
# --allow-unsafe pins setuptools and pip too; hash mode refuses a requirement left unpinned.
docker exec -u root django pip-compile --generate-hashes --allow-unsafe ./requirements.in $UPGRADE_DEPS
docker exec -u root django pip-compile --generate-hashes --allow-unsafe ./requirements-test.in $UPGRADE_DEPS
