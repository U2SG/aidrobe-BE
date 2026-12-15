// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "WireFixture",
    dependencies: [.package(url: "https://github.com/apple/swift-protobuf", exact: "1.29.0")],
    targets: [.executableTarget(name: "WireFixture", dependencies: [
        .product(name: "SwiftProtobuf", package: "swift-protobuf")
    ])]
)
