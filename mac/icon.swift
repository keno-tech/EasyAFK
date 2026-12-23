// Draw the dashboard logo as a Mac app icon. Usage: swift icon.swift OUTPUT.iconset
import AppKit

let folder = URL(fileURLWithPath: CommandLine.arguments[1])

func color(_ hex: Int) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255,
            blue: CGFloat(hex & 255) / 255, alpha: 1)
}

func draw(_ size: Int) throws {
    let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size, bitsPerSample: 8,
                                  samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                  colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
    let scale = NSAffineTransform()
    scale.scale(by: CGFloat(size) / 1024)
    scale.concat()
    // Apple's icon grid: an 824-point tile on a 1024-point canvas.
    let tile = NSBezierPath(roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824), xRadius: 185, yRadius: 185)
    NSGradient(starting: color(0x222a33), ending: color(0x0c0f13))!.draw(in: tile, angle: -90)
    // The three bars of #i-logo in dashboard/index.html, on its 24-unit grid with y pointing down.
    let bars: [[(CGFloat, CGFloat)]] = [[(6, 2), (23, 2), (20, 7), (3, 7)], [(3, 10), (18, 10), (15, 15), (0, 15)],
                                        [(6, 18), (20, 18), (17, 23), (3, 23)]]
    color(0x65e5c0).setFill()
    for bar in bars {
        let path = NSBezierPath()
        for (index, point) in bar.enumerated() {
            let place = NSPoint(x: 512 + (point.0 - 11.5) * 21, y: 512 - (point.1 - 12.5) * 21)
            if index == 0 { path.move(to: place) } else { path.line(to: place) }
        }
        path.close()
        path.fill()
    }
    NSGraphicsContext.current?.flushGraphics()
    for (points, suffix) in [(size, ""), (size / 2, "@2x")] where [16, 32, 128, 256, 512].contains(points) {
        let file = folder.appendingPathComponent("icon_\(points)x\(points)\(suffix).png")
        try bitmap.representation(using: .png, properties: [:])!.write(to: file)
    }
}

for size in [16, 32, 64, 128, 256, 512, 1024] { try draw(size) }
