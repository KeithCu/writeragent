#!/usr/bin/env bash
# macOS CI: download the LibreOffice DMG that Homebrew's libreoffice cask
# points to, verify it against TDF's detached GPG signature (key fingerprint
# C2839ECAD9408FBE9531C3E9F434A1EFAFEEAEA3, vendored next to this script),
# and install LibreOffice.app into /Applications.
#
# Signature verification is used instead of a pinned SHA-256 because TDF can
# re-spin a release under the same file name (for example, the 26.8.3 re-spin
# of 2026-11-28), leaving mirrors serving two different files and causing any
# pinned hash to fail on half of them.
#
# To regenerate tdf-libreoffice-build-key.asc if TDF rotates its signing key:
# fetch from keyserver.ubuntu.com, verify the fingerprint, then run:
#   gpg --export --export-options export-minimal --armor C2839ECAD9408FBE9531C3E9F434A1EFAFEEAEA3
#
# Any install failure must stop this step here, not surface later in typ (GHA 46200092291).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp="${RUNNER_TEMP:-/tmp}/wa-lo-mac"
rm -rf "$tmp"
mkdir -p "$tmp/gnupg" "$tmp/mnt"
chmod 700 "$tmp/gnupg"

url=$(brew info --cask --json=v2 libreoffice | python3 -c 'import json,sys; print(json.load(sys.stdin)["casks"][0]["url"])')
dmg="$tmp/$(basename "$url")"

mirror=$(curl -fsSL --retry 3 -o "$dmg" -w '%{url_effective}' "$url")
# The redirector picks a mirror per request, so fetch the signature from the
# same mirror that served the DMG.
curl -fsSL --retry 3 -o "$dmg.asc" "$mirror.asc"

gpg --batch --homedir "$tmp/gnupg" --import "$here/tdf-libreoffice-build-key.asc"
gpg --batch --homedir "$tmp/gnupg" --verify "$dmg.asc" "$dmg"

hdiutil attach -nobrowse -readonly -mountpoint "$tmp/mnt" "$dmg"
trap 'hdiutil detach "$tmp/mnt" >/dev/null 2>&1 || true' EXIT
ditto "$tmp/mnt/LibreOffice.app" /Applications/LibreOffice.app
hdiutil detach "$tmp/mnt"
test -x /Applications/LibreOffice.app/Contents/MacOS/soffice

echo "/Applications/LibreOffice.app/Contents/MacOS" >> "$GITHUB_PATH"

# Diagnostics only: || true here does not apply to the install steps above.
# officehelper.py is in Contents/Resources (not the framework python3).
# Dump the app layout so a future UNO bootstrap miss is diagnosable.
APP="/Applications/LibreOffice.app"
echo "=== LibreOffice macOS Python layout ==="
"$APP/Contents/MacOS/soffice" --version || true
ls -l "$APP/Contents/Resources/python" \
  "$APP/Contents/Resources/officehelper.py" \
  "$APP/Contents/Resources/uno.py" 2>&1 || true
find "$APP/Contents" \( -name officehelper.py -o -name uno.py -o -name pyuno.so \) 2>/dev/null | head -20 || true
if [ -x "$APP/Contents/Resources/python" ]; then
  "$APP/Contents/Resources/python" -c \
    "import officehelper, uno; print('wrapper officehelper', officehelper.__file__); print('wrapper uno', uno.__file__)" \
    || echo "Resources/python wrapper could not import officehelper/uno"
else
  echo "Contents/Resources/python wrapper missing"
fi
