// swift-tools-version: 6.0
import PackageDescription

// Patterns of independent and dependent awaits, written one after the other as a developer would, for swift-async to
// transform. `LatencyBench` times them against the delay server of `latency/delay_server.py`, see `latency/run.py`
let package = Package(
    name: "LatencyWorkloads",
    platforms: [.macOS(.v14)],
    targets: [
        .target(name: "Workloads"),
        .executableTarget(name: "LatencyBench", dependencies: ["Workloads"]),
    ]
)
