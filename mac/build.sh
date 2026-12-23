#!/bin/bash
# Build EasyAFK.app for this checkout. Usage: mac/build.sh [FOLDER], default /Applications.
set -euo pipefail
folder=$(cd "${1:-/Applications}" && pwd)
cd "$(dirname "$0")"
repo=$(cd .. && pwd)
app="$folder/EasyAFK.app"
id=com.keno-tech.easyafk

plist() { /usr/libexec/PlistBuddy -c "$1" "${2:-$new}/Contents/Info.plist"; }

if [[ -e "$app" ]] && [[ $(defaults read "$app/Contents/Info" CFBundleIdentifier 2>/dev/null) != "$id" ]]; then
    echo "$app is a different app. Move it first." >&2
    exit 1
fi
work=$(mktemp -d)
next="$folder/.EasyAFK.app.new"
trap 'rm -rf "$work" "$next"' EXIT
new="$work/EasyAFK.app"

osacompile -o "$new" main.applescript
install -m 755 start.sh "$new/Contents/Resources/start.sh"
printf '%s\n' "$repo" > "$new/Contents/Resources/repo-path"

mkdir "$work/EasyAFK.iconset"
swift icon.swift "$work/EasyAFK.iconset"
iconutil -c icns -o "$new/Contents/Resources/EasyAFK.icns" "$work/EasyAFK.iconset"
# The stock script icon wins unless its asset catalog is removed.
rm -f "$new/Contents/Resources/Assets.car" "$new/Contents/Resources/applet.icns"
plist "Delete :CFBundleIconName" 2>/dev/null || true
plist "Set :CFBundleIconFile EasyAFK"
plist "Set :CFBundleIdentifier $id" 2>/dev/null || plist "Add :CFBundleIdentifier string $id"

# The sign-in window and saved accounts are a separate program with its own identity.
signin="$new/Contents/Resources/EasyAFK Sign-in.app"
mkdir -p "$signin/Contents/MacOS" "$signin/Contents/Resources"
swiftc -swift-version 5 -O -target "$(uname -m)-apple-macosx14.0" -o "$signin/Contents/MacOS/EasyAFK Sign-in" signin/*.swift
cp "$new/Contents/Resources/EasyAFK.icns" "$signin/Contents/Resources/"
for entry in "CFBundleIdentifier string $id.signin" "CFBundleName string EasyAFK Sign-in" \
    "CFBundleExecutable string EasyAFK Sign-in" "CFBundlePackageType string APPL" "CFBundleIconFile string EasyAFK" \
    "CFBundleShortVersionString string 1.0" "LSMinimumSystemVersion string 14.0" "NSHighResolutionCapable bool true"; do
    plist "Add :$entry" "$signin" >/dev/null
done

codesign --force --sign - "$signin"
codesign --force --sign - "$new"
codesign --verify --strict --deep "$new"
# Copy first, so a failed copy leaves the old app working.
rm -rf "$next"
ditto "$new" "$next"
rm -rf "$app"
mv "$next" "$app"
echo "Built $app for $repo"
