// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "VoiceOSDaemon",
    platforms: [.macOS(.v15)],
    products: [.executable(name: "voiceos-daemon", targets: ["VoiceOSDaemon"])],
    targets: [
        .executableTarget(
            name: "VoiceOSDaemon",
            path: "Sources/VoiceOSDaemon",
            swiftSettings: [.swiftLanguageMode(.v6)],
            linkerSettings: [
                // Embed Info.plist so TCC (microphone, automation) has usage strings for this CLI binary.
                .unsafeFlags(["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                              "-Xlinker", "__info_plist", "-Xlinker", "Info.plist"])
            ]
        )
    ]
)
