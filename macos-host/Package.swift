// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "SkydiveHost",
    platforms: [
        .macOS("27.0")
    ],
    products: [
        .executable(name: "SkydiveHost", targets: ["SkydiveHost"])
    ],
    targets: [
        .executableTarget(
            name: "SkydiveHost",
            path: "Sources/SkydiveHost",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("Speech"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("Vision"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CoreMedia"),
            ]
        )
    ]
)
