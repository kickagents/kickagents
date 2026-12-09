#!/usr/bin/env bash
# Build kickagents.app on this Mac from macos/KickagentsApp.swift (no Xcode, no Apple
# Developer account: an app built locally is not quarantined, so macOS opens it normally).
#
#   bin/build-macos-app.sh [DEST]    default DEST: ~/Applications
#
# Needs the Command Line Tools (swiftc), which kickagents needs anyway for python3.
# The app watches and controls the bot in this folder; the bot keeps running without it.
set -euo pipefail
cd "$(dirname "$0")/.."
app_dir="$(pwd -P)"
dest="${1:-$HOME/Applications}"
app="$dest/kickagents.app"
version="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' agentbot/__init__.py)"

if [[ "$(uname -s)" != "Darwin" ]]; then echo "macOS only." >&2; exit 1; fi
if ! command -v swiftc >/dev/null 2>&1; then
  echo "swiftc not found: install Apple's Command Line Tools (xcode-select --install)." >&2
  exit 1
fi

build="$(mktemp -d)"
trap 'rm -rf "$build"' EXIT
mkdir -p "$build/kickagents.app/Contents/MacOS" "$build/kickagents.app/Contents/Resources"

cache="${TMPDIR:-/tmp}/kickagents-swift-cache"
mkdir -p "$cache"
CLANG_MODULE_CACHE_PATH="$cache" swiftc -O -parse-as-library -target "$(uname -m)-apple-macos13.0" \
  -o "$build/kickagents.app/Contents/MacOS/kickagents" macos/KickagentsApp.swift

# app icon from the bot avatar (best effort: the app works without it)
if [[ -f assets/bot-avatar.jpg ]] && command -v iconutil >/dev/null 2>&1; then
  set_dir="$build/AppIcon.iconset"
  mkdir -p "$set_dir"
  for s in 16 32 128 256 512; do
    sips -s format png -z "$s" "$s" assets/bot-avatar.jpg --out "$set_dir/icon_${s}x${s}.png" >/dev/null 2>&1 || true
    d=$((s * 2))
    sips -s format png -z "$d" "$d" assets/bot-avatar.jpg --out "$set_dir/icon_${s}x${s}@2x.png" >/dev/null 2>&1 || true
  done
  iconutil -c icns "$set_dir" -o "$build/kickagents.app/Contents/Resources/AppIcon.icns" 2>/dev/null || true
fi

cat > "$build/kickagents.app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>kickagents</string>
  <key>CFBundleIdentifier</key><string>com.kickagents.app</string>
  <key>CFBundleName</key><string>kickagents</string>
  <key>CFBundleDisplayName</key><string>kickagents</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${version}</string>
  <key>CFBundleVersion</key><string>${version}</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>KickagentsDir</key><string>${app_dir}</string>
</dict>
</plist>
PLIST

codesign --force --sign - "$build/kickagents.app" >/dev/null 2>&1 || true   # ad-hoc, local only

mkdir -p "$dest"
if [[ -d "$app" ]]; then
  pkill -f "$app/Contents/MacOS/kickagents" 2>/dev/null || true
  rm -rf "$app"
fi
mv "$build/kickagents.app" "$app"
echo "$app"
