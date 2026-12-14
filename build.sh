#!/bin/bash
# Build the host in the supplied directory. The guests only need a browser.
set -euo pipefail
if [[ $# != 1 || -z "$1" ]]; then
    echo "Usage: $0 OUTPUT_DIRECTORY" >&2
    exit 2
fi

src=$(cd -- "$(dirname -- "$0")" && pwd -P)
mkdir -p -- "$1"
out=$(cd -- "$1" && pwd -P)
app_name='Mac Room Audio'
bundle_id='local.macroomaudio.demo'
dest="$out/$app_name.app"
if [[ -e "$dest" || -L "$dest" ]]; then
    old_id=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$dest/Contents/Info.plist" 2>/dev/null || true)
    if [[ -L "$dest" || "$old_id" != "$bundle_id" ]]; then
        echo "A different app already exists at $dest. Choose another output directory." >&2
        exit 1
    fi
fi

tmp=$(mktemp -d "$out/.mac-room-build.XXXXXXXX")
cleanup() {
    if [[ -e "$tmp/previous.app" && ! -e "$dest" ]]; then mv "$tmp/previous.app" "$dest"; fi
    /usr/bin/find "$tmp" -depth -delete
}
trap cleanup EXIT
app="$tmp/$app_name.app"
bin="$app/Contents/MacOS"
res="$app/Contents/Resources"
mkdir -p "$bin" "$res"

plist() {
    local target=$1 ident=$2 executable=$3 label=$4 type=$5
    cat > "$target" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
    <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
    <key>CFBundleIdentifier</key><string>$ident</string>
    <key>CFBundleExecutable</key><string>$executable</string>
    <key>CFBundleName</key><string>$label</string>
    <key>CFBundleDisplayName</key><string>$label</string>
    <key>CFBundlePackageType</key><string>$type</string>
    <key>CFBundleShortVersionString</key><string>1.1</string>
    <key>CFBundleVersion</key><string>2</string>
    <key>LSMinimumSystemVersion</key><string>14.4</string>
    <key>NSMicrophoneUsageDescription</key><string>Measure the arrival times of the three speakers at your listening position.</string>
    <key>NSAudioCaptureUsageDescription</key><string>Share audio from the selected app with the connected speakers.</string>
    <key>NSLocalNetworkUsageDescription</key><string>Let the other speakers connect to this room on your local network.</string>
</dict></plist>
PLIST
}
plist "$app/Contents/Info.plist" "$bundle_id" RoomHost "$app_name" APPL
plist "$tmp/capture.plist" "$bundle_id.capture" AudioCapture "Mac Room Audio Capture" BNDL
/usr/bin/plutil -lint -s "$app/Contents/Info.plist" "$tmp/capture.plist"
xcrun clang -arch arm64 -arch x86_64 -mmacosx-version-min=14.4 -O2 -fobjc-arc -Wall -Wextra \
    "$src/Capture.m" -framework Foundation -framework CoreAudio \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$tmp/capture.plist" -o "$bin/AudioCapture"
for arch in arm64 x86_64; do
    xcrun swiftc -O -target "$arch-apple-macosx14.4" "$src/Host.swift" -o "$tmp/host-$arch"
done
xcrun lipo -create "$tmp/host-arm64" "$tmp/host-x86_64" -output "$bin/RoomHost"
cp "$src/room.py" "$src/room_tls.py" "$src/measure_room.py" "$src/seat_timing.py" "$src/index.html" "$res/"
# Build a local ad-hoc bundle without reading any signing credentials.
identity="-"
/usr/bin/codesign --force --sign "$identity" --timestamp=none --identifier "$bundle_id.capture" "$bin/AudioCapture"
/usr/bin/codesign --force --sign "$identity" --timestamp=none --identifier "$bundle_id" "$app"
/usr/bin/codesign --verify --deep --strict "$app"

if [[ -e "$dest" ]]; then mv -- "$dest" "$tmp/previous.app"; fi
mv -- "$app" "$dest"
echo "$dest"
