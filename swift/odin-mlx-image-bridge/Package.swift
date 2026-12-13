// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "odin-mlx-image-bridge",
    platforms: [.macOS(.v26)],
    products: [
        .executable(name: "odin-mlx-inpaint", targets: ["OdinMLXInpaint"]),
        .executable(name: "odin-mlx-colorize", targets: ["OdinMLXColorize"]),
    ],
    dependencies: [
        .package(url: "https://github.com/xocialize/mlx-lama-swift", branch: "main"),
        .package(url: "https://github.com/xocialize/mlx-ddcolor-swift", branch: "main"),
    ],
    targets: [
        .executableTarget(
            name: "OdinMLXInpaint",
            dependencies: [
                .product(name: "LaMa", package: "mlx-lama-swift"),
                .product(name: "MIGAN", package: "mlx-lama-swift"),
            ]
        ),
        .executableTarget(
            name: "OdinMLXColorize",
            dependencies: [
                .product(name: "DDColor", package: "mlx-ddcolor-swift"),
            ]
        ),
    ]
)
