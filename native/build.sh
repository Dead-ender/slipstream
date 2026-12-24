#!/bin/bash
# Builds build/Slipstream.app. Needs only the Xcode Command Line Tools.
# Signing is ad hoc, so macOS may ask for permissions again after a rebuild.
set -euo pipefail
cd "$(dirname "$0")/.."
app=build/Slipstream.app
bin="$app/Contents/MacOS/Slipstream"
if [ -x "$bin" ] && [ -z "$(find native -newer "$bin" -type f)" ]; then
  echo "$PWD/$app (up to date)"
  exit
fi
mkdir -p "$app/Contents/MacOS"
cp native/Info.plist "$app/Contents/Info.plist"
swiftc -O -swift-version 5 -target "$(uname -m)-apple-macos15.0" \
  native/*.swift -o "$bin"
codesign --force --sign - "$app"
echo "$PWD/$app"
