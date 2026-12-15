// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "VoiceOSDaemon",
    platforms: [.macOS(.v15)],
    products: [.executable(name: "voiceos-daemon", targets: ["VoiceOSDaemon"])],
    dependencies: [
        .package(url: "https://github.com/FluidInference/FluidAudio.git", from: "0.12.4"),
    ],
    targets: [
        .executableTarget(
            name: "VoiceOSDaemon",
            dependencies: [.product(name: "FluidAudio", package: "FluidAudio")],
            path: "Sources/VoiceOSDaemon",
            swiftSettings: [.swiftLanguageMode(.v6)],
            linkerSettings: [
                // Embed Info.plist so TCC (microphone, automation) has usage strings for this CLI binary.
                .unsafeFlags(["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                              "-Xlinker", "__info_plist", "-Xlinker", "Info.plist"])
            ]
        )
    ],
    cxxLanguageStandard: .cxx17
)
