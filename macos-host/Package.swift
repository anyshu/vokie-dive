// swift-tools-version: 5.10
import Foundation
import PackageDescription

let packageRootURL = URL(fileURLWithPath: #filePath).deletingLastPathComponent()

let infoPlistPath = packageRootURL
    .appendingPathComponent("Info.plist")
    .path

let livenetLibDir = packageRootURL
    .deletingLastPathComponent()
    .appendingPathComponent("native/livenet/target/release")
    .path

let package = Package(
    name: "SkydiveHost",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .executable(name: "SkydiveHost", targets: ["SkydiveHost"])
    ],
    targets: [
        .target(
            name: "CLiveNet",
            path: "Sources/CLiveNet",
            linkerSettings: [
                .unsafeFlags(["\(livenetLibDir)/liblivenet.a"]),
                .linkedLibrary("z"),
            ]
        ),
        .target(
            name: "FlashCUAEngine",
            dependencies: ["CLiveNet"],
            path: "Sources/FlashCUAEngine",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("Carbon"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CoreImage"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("QuartzCore"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("VideoToolbox"),
            ]
        ),
        .executableTarget(
            name: "SkydiveHost",
            dependencies: ["FlashCUAEngine"],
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
                .linkedFramework("WebKit"),
                .unsafeFlags([
                    "-Xlinker", "-sectcreate",
                    "-Xlinker", "__TEXT",
                    "-Xlinker", "__info_plist",
                    "-Xlinker", infoPlistPath,
                ]),
            ]
        )
    ]
)
