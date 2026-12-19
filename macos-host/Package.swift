// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "SkydiveHost",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .executable(name: "SkydiveHost", targets: ["SkydiveHost"])
    ],
    targets: [
        .executableTarget(
            name: "SkydiveHost",
            path: "Sources/SkydiveHost",
            linkerSettings: [
                .linkedFramework("Accelerate"),
                .linkedFramework("AppKit"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("AudioToolbox"),
                .linkedFramework("Network"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("Speech"),
                .linkedFramework("Vision"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("ScriptingBridge"),
            ]
        )
    ]
)
