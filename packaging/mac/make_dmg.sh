#!/bin/bash
# Put the Mac app in a disk image, next to a shortcut to Applications.
# Run from the repository root, after PyInstaller:
#     packaging/mac/make_dmg.sh Goodreads-to-StoryGraph-Mac.dmg
set -euo pipefail

NAME="Goodreads to StoryGraph"
OUTPUT="dist/installers/$1"

staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
cp -R "dist/$NAME.app" "$staging/"
ln -s /Applications "$staging/Applications"

mkdir -p dist/installers
# hdiutil sometimes reports "Resource busy" while macOS is indexing the files
for attempt in 1 2 3 4 5; do
    if hdiutil create -volname "$NAME" -srcfolder "$staging" -format UDZO -ov "$OUTPUT"; then
        exit 0
    fi
    echo "Attempt $attempt failed" >&2
    sleep 5
done
exit 1
