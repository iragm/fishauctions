---
name: dependency-update
description: The weekly upgrade of every pinned package, in this repository (landed on staging) and in the app repository (its own weekly PR, driven green). Use when running as the dependency routine, or when asked to update packages.
---

# Weekly dependency update

## This repository

1. Branch `claude/deps-<date>` from `origin/staging`. In a cloud session, wait for `logs/.stack-ready`.
2. `./.github/scripts/update-packages.sh --upgrade`. Never edit `requirements.txt` by hand; every
   line carries hashes, so a hand edit fails the build.
3. Vendored JS and CSS: for each version in `download_vendor_resources.sh`, look up the newest
   release in the same minor series (`https://registry.npmjs.org/<package>`), move the version, run
   `./download_vendor_resources.sh --update-hashes`, and read the diff of `vendor.sha256`: only the
   files you meant to move may change. A run without the flag must then pass. A new minor or major
   is a change to the site, not upkeep: leave it and say so. jQuery isn't moved here.
4. GitHub Actions: for each `uses:` in `.github/workflows/`, `git ls-remote --tags` its repository
   and move to the newest major. CI on the branch is the test. Never touch `deploy-production.yml`
   or `deploy-path-guard.yml` here.
5. The swag pin in `docker-compose.yaml` (the `${NGINX_TAG:-x.y.z}` after `NGINX_IMAGE:+`): a
   swag version tag gets weekly rebuilds with Alpine's nginx fixes only until swag's next release,
   so move it to the newest `x.y.z` swag has released (list `ghcr.io/v2/linuxserver/swag/tags`,
   anonymous token). Pull that tag, check `nginx -v`, and run `nginx -t` in it on the rendered
   `nginx.prod.conf.template` (`sed s@__SITE_DOMAIN__@example.com@g`, mounted at
   `/config/nginx/site-confs/default.conf`, with `nginx_fishauctions.conf` at
   `/etc/nginx/nginx_fishauctions.conf`, on the stack's network; strip the `listen [::]` lines
   in a cloud session, which has no IPv6). A failing `nginx -t` holds the pin back; say why.
   The mariadb and redis series pins don't move here: MariaDB can never go back down.
6. If nothing changed, delete the branch and skip to step 9.
7. Land it exactly as the `staging-flow` skill says. When an upgrade breaks something, fix the code
   for the new version if the fix is small and clear. Otherwise hold that one package back in
   `requirements.in` (`pkg<N`, with a comment saying why and what would lift it), recompile, and say
   so at the end.
8. End with the notable upgrades (majors, anything security-related) and anything held back.
9. The advisory scan, every week, upgrades or not, from `origin/staging` with the stack built:
   `./.github/scripts/security-scan.sh > /tmp/scan.txt`. It lists the advisories that the upgrade
   could not clear (often because no fixed release exists yet) and the fixable HIGH and CRITICAL
   ones in the images production runs. It changes nothing: images reach production on a deploy.
   - **The repository is public.** Nothing from the report goes in a commit, branch name, pull
     request, issue or feature request, not even a package name next to the word "vulnerable".
     State lives in `/mnt/project-files/routines/security-scan.md`: last week's findings and the
     ones already judged, each with its reason.
   - Judge only what is new since that file. For each: is the affected code reachable here (is the
     package imported, is the function used, does the image run that binary on a request)? A Go
     `stdlib` finding in a database image is its entrypoint helper, which runs once at start.
   - Reachable with a fix: land the fix the normal way, described as an ordinary upgrade. Reachable
     with no fix: tell the owner in the thread, with what it affects and what would contain it.
     Fixed in a newer base image only: tell the owner a deploy would pick it up. Not reachable:
     record why in the state file and say nothing.
   - The scanner's own pin (`TRIVY_VERSION` and its checksum in the script) moves here too, when
     a newer release has been out for at least two weeks.

## The app repository (iragm/fishauctions-app)

Its own workflow does the upgrade every Monday at 06:23 UTC: it verifies the result (Dart checks,
Android build, iOS build) and opens or refreshes one PR from `automation/dependency-update` into
`main`. It has no staging branch, and a cloud session can't build iOS, so the PR stays the way in.

1. Find that PR. Subscribe to it.
2. Its body says the tier. `safe` or `failed`, or red CI: the PR body has the reverted constraint
   diff and the failing step; fix the app for the new version on that branch (a merge commit, never
   a force-push), following that repository's `CLAUDE.md`, and drive CI green. Its CI is the test:
   Flutter isn't installed in the cloud session.
3. `enable_pr_auto_merge` (merge method `merge`), so it merges once green, as any app PR does (the
   `staging-flow` skill). Merging releases nothing; the owner runs the release workflows.
