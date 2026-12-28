#!/bin/bash
# Builds the native shell of CodeGraph.app: its executable, Info.plist and icon.
#
#     desktop/build-shell.sh /absolute/path/CodeGraph.app
#
# Everything else in the bundle is left as it is. Bundling the server and signing
# the app are separate steps, and signing has to come last.

set -euo pipefail

app="${1:-}"
if [[ $# -ne 1 || "$app" != /*.app ]]; then
    echo "Usage: $0 /absolute/path/CodeGraph.app" >&2
    exit 64
fi

source_directory="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

target="arm64-apple-macos$(plutil -extract LSMinimumSystemVersion raw "$source_directory/Info.plist")"
plutil -lint -s "$source_directory/Info.plist"

swiftc -O -swift-version 6 -parse-as-library -target "$target" \
    -module-cache-path "$work/modules" \
    -o "$work/CodeGraph" "$source_directory/CodeGraph.swift"

# The icon: a small call graph on the dashboard's green.
cat >"$work/icon.swift" <<'SWIFT'
import AppKit

func color(_ hex: Int, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(
        srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255,
        blue: CGFloat(hex & 255) / 255, alpha: alpha)
}

// Drawn on a 1024-point canvas with the margins of a macOS icon.
func drawIcon() {
    let tile = NSBezierPath(
        roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824), xRadius: 186, yRadius: 186)
    NSGraphicsContext.saveGraphicsState()
    let shadow = NSShadow()
    shadow.shadowColor = color(0x000000, 0.3)
    shadow.shadowOffset = NSSize(width: 0, height: -10)
    shadow.shadowBlurRadius = 24
    shadow.set()
    color(0x174F3D).setFill()
    tile.fill()
    NSGraphicsContext.restoreGraphicsState()
    NSGradient(starting: color(0x2C7D61), ending: color(0x0F3A2C))!.draw(in: tile, angle: -90)

    let root = NSPoint(x: 330, y: 512)
    let upper = NSPoint(x: 560, y: 706)
    let lower = NSPoint(x: 560, y: 318)
    let leaf = NSPoint(x: 734, y: 512)
    let edges = NSBezierPath()
    for (start, end) in [(root, upper), (root, lower), (upper, leaf), (lower, leaf)] {
        edges.move(to: start)
        edges.curve(
            to: end, controlPoint1: NSPoint(x: (start.x + end.x) / 2, y: start.y),
            controlPoint2: NSPoint(x: (start.x + end.x) / 2, y: end.y))
    }
    edges.lineWidth = 30
    edges.lineCapStyle = .round
    color(0xDCEBDD, 0.6).setStroke()
    edges.stroke()

    for (center, radius, fill) in [
        (root, 92.0, 0xF5F6F1), (upper, 66.0, 0x9BD0A0), (lower, 66.0, 0x9BD0A0),
        (leaf, 78.0, 0xE8C46A),
    ] {
        color(fill).setFill()
        NSBezierPath(
            ovalIn: NSRect(
                x: center.x - radius, y: center.y - radius, width: radius * 2, height: radius * 2)
        ).fill()
    }
}

let directory = URL(fileURLWithPath: CommandLine.arguments[1])
for points in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let pixels = points * scale
        let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
            samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        let resize = NSAffineTransform()
        resize.scale(by: CGFloat(pixels) / 1024)
        resize.concat()
        drawIcon()
        let suffix = scale == 2 ? "@2x" : ""
        try bitmap.representation(using: .png, properties: [:])!
            .write(to: directory.appendingPathComponent("icon_\(points)x\(points)\(suffix).png"))
    }
}
SWIFT
mkdir "$work/AppIcon.iconset"
swiftc -module-cache-path "$work/modules" -o "$work/icon" "$work/icon.swift"
"$work/icon" "$work/AppIcon.iconset"
iconutil --convert icns --output "$work/AppIcon.icns" "$work/AppIcon.iconset"

mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
install -m 755 "$work/CodeGraph" "$app/Contents/MacOS/CodeGraph"
install -m 644 "$source_directory/Info.plist" "$app/Contents/Info.plist"
install -m 644 "$work/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
echo "Built the shell of $app"
