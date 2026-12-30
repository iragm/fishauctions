#!/bin/bash
# Fetch the vendored JS and CSS this site serves itself instead of from a CDN. Run it when setting
# the project up, or to update a library.
#
# Every file fetched is checked against vendor.sha256, so a CDN that starts serving something else
# under the same version fails here instead of reaching a browser. After changing a version below on
# purpose, run with --update-hashes and commit vendor.sha256 with the files.

set -e  # Exit on error

echo "Downloading self-hosted vendor resources..."
echo "======================================================================"

# Navigate to project root
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

# Create directories if they don't exist
mkdir -p auctions/static/js/vendor
mkdir -p auctions/static/css/vendor
mkdir -p auctions/static/fonts

echo ""
echo "1. Downloading jQuery 3.5.1..."
curl --fail -L -o auctions/static/js/vendor/jquery.min.js \
  "https://ajax.googleapis.com/ajax/libs/jquery/3.5.1/jquery.min.js"
echo "✓ jquery.min.js downloaded"

echo ""
echo "2. Downloading Bootstrap 5.3.9 bundle (includes Popper)..."
curl --fail -L -o auctions/static/js/vendor/bootstrap.bundle.min.js \
  "https://cdn.jsdelivr.net/npm/bootstrap@5.3.9/dist/js/bootstrap.bundle.min.js"
echo "✓ bootstrap.bundle.min.js downloaded"

echo ""
echo "3. Downloading Bootstrap Darkly theme CSS..."
curl --fail -L -o auctions/static/css/vendor/bootstrap.min.css \
  "https://cdn.jsdelivr.net/npm/bootswatch@5.3.8/dist/darkly/bootstrap.min.css"
echo "✓ bootstrap.min.css downloaded"

echo ""
echo "4. Downloading Bootstrap Icons CSS..."
curl --fail -L -o auctions/static/css/vendor/bootstrap-icons.min.css \
  "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css"
echo "✓ bootstrap-icons.min.css downloaded"

echo ""
echo "5. Downloading Bootstrap Icons fonts..."
curl --fail -L -o auctions/static/fonts/bootstrap-icons.woff2 \
  "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff2"
echo "✓ bootstrap-icons.woff2 downloaded"

curl --fail -L -o auctions/static/fonts/bootstrap-icons.woff \
  "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff"
echo "✓ bootstrap-icons.woff downloaded"

echo ""
echo "6. Updating font paths in Bootstrap Icons CSS..."
# Update the @font-face URLs to point to self-hosted fonts
if [[ "$OSTYPE" == "darwin"* ]]; then
  # macOS
  sed -i '' 's|url("./fonts/bootstrap-icons.woff2")|url("/static/fonts/bootstrap-icons.woff2")|g' auctions/static/css/vendor/bootstrap-icons.min.css
  sed -i '' 's|url("./fonts/bootstrap-icons.woff")|url("/static/fonts/bootstrap-icons.woff")|g' auctions/static/css/vendor/bootstrap-icons.min.css
else
  # Linux
  sed -i 's|url("./fonts/bootstrap-icons.woff2")|url("/static/fonts/bootstrap-icons.woff2")|g' auctions/static/css/vendor/bootstrap-icons.min.css
  sed -i 's|url("./fonts/bootstrap-icons.woff")|url("/static/fonts/bootstrap-icons.woff")|g' auctions/static/css/vendor/bootstrap-icons.min.css
fi
echo "✓ Font paths updated"

echo ""
echo "7. Downloading Select2 4.0.13..."
curl --fail -L -o auctions/static/css/vendor/select2.min.css \
  "https://cdnjs.cloudflare.com/ajax/libs/select2/4.0.13/css/select2.min.css"
echo "✓ select2.min.css downloaded"

curl --fail -L -o auctions/static/js/vendor/select2.min.js \
  "https://cdnjs.cloudflare.com/ajax/libs/select2/4.0.13/js/select2.min.js"
echo "✓ select2.min.js downloaded"

echo ""
echo "8. Downloading Select2 Bootstrap theme..."
curl --fail -L -o auctions/static/css/vendor/select2-bootstrap.min.css \
  "https://cdnjs.cloudflare.com/ajax/libs/select2-bootstrap-theme/0.1.0-beta.10/select2-bootstrap.min.css"
echo "✓ select2-bootstrap.min.css downloaded"

echo ""
echo "9. Downloading Chart.js 2.9.4..."
curl --fail -L -o auctions/static/js/vendor/Chart.min.js \
  "https://cdn.jsdelivr.net/npm/chart.js@2.9.4/dist/Chart.min.js"
echo "✓ Chart.min.js downloaded"

echo ""
echo "10. Downloading ZXing 0.21.3..."
# Barcode decoding for browsers without a native BarcodeDetector -- which means every iPhone.
# Loaded on demand by camera_scanner.js, so it costs nothing on pages with no camera scanner.
curl --fail -L -o auctions/static/js/vendor/zxing.min.js \
  "https://cdn.jsdelivr.net/npm/@zxing/library@0.21.3/umd/index.min.js"
echo "✓ zxing.min.js downloaded"

echo ""
echo "11. Downloading Barlow Condensed Bold (SIL Open Font License)..."
# The number on a printed bidder paddle (auctions/views/paddles.py). WeasyPrint reads it from disk, so
# it is never served to a browser; the container's own fonts have digits too wide to read across a room.
BARLOW="https://cdn.jsdelivr.net/gh/google/fonts@60824dce48f7dd28fe7d65559f2da1f6e04e585b/ofl/barlowcondensed"
curl --fail -L -o auctions/static/fonts/BarlowCondensed-Bold.ttf "$BARLOW/BarlowCondensed-Bold.ttf"
curl --fail -L -o auctions/static/fonts/BarlowCondensed-OFL.txt "$BARLOW/OFL.txt"
echo "✓ BarlowCondensed-Bold.ttf downloaded"

# Popper is in the Bootstrap bundle above, so it is not fetched separately.

echo ""
echo "12. Checking every file against vendor.sha256..."
# Sortable, htmx and chart.funnel were vendored by hand and are checked too, so an edit to any
# vendored file shows.
VENDORED=$(find auctions/static/js/vendor auctions/static/css/vendor auctions/static/fonts \
  auctions/static/js/htmx.min.js auctions/static/js/chart.funnel.min.js -type f | LC_ALL=C sort)
if [ "${1:-}" = "--update-hashes" ]; then
  # shellcheck disable=SC2086
  sha256sum $VENDORED > vendor.sha256
  echo "✓ vendor.sha256 rewritten; review the diff before committing"
elif [ "$(echo "$VENDORED" | wc -l)" != "$(wc -l < vendor.sha256)" ]; then
  echo "The vendored files on disk are not the ones vendor.sha256 lists; a file was added or removed." >&2
  exit 1
elif ! sha256sum --check --quiet vendor.sha256; then
  echo "A vendored file is not what vendor.sha256 expects. If you changed a version above, re-run" >&2
  echo "with --update-hashes; otherwise the CDN served something new under an old version: stop." >&2
  exit 1
else
  echo "✓ all vendored files match"
fi

echo ""
echo "======================================================================"
echo "All resources downloaded successfully!"
echo ""
echo "Next steps:"
echo "1. Run: docker exec -it django python3 manage.py collectstatic --no-input"
echo "2. Run: docker compose restart web nginx"
echo "3. Test the application with self-hosted resources"
echo ""
echo "Downloaded files:"
ls -lh auctions/static/js/vendor/
ls -lh auctions/static/css/vendor/
ls -lh auctions/static/fonts/bootstrap-icons.* 2>/dev/null || true
echo ""
echo "Total size:"
du -sh auctions/static/js/vendor/
du -sh auctions/static/css/vendor/
du -sh auctions/static/fonts/ 2>/dev/null || true
