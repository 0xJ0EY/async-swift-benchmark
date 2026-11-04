import Foundation
import Workloads

// Times a workload: `LatencyBench <workload> <latency ms> <iterations> <warm-up> <port>`, and prints the time of each
// measured iteration as JSON, `{"durations_s": [...]}`. Top-level code, so swift-async doesn't rewrite the timing itself
let arguments = CommandLine.arguments
guard arguments.count == 6, let latency = Int(arguments[2]), let iterations = Int(arguments[3]),
      let warmup = Int(arguments[4]), let port = Int(arguments[5]) else {
    FileHandle.standardError.write(Data("usage: LatencyBench <workload> <latency ms> <iterations> <warm-up> <port>\n".utf8))
    exit(2)
}

let services = Services(base: "http://127.0.0.1:\(port)", latencyMs: latency)
let cache = Cache()
let index = Index()

let workloads: [String: () async throws -> Int] = [
    "dashboard": { try await dashboard(services) },
    "profile": { try await profile(services) },
    "chain": { try await chain(services) },
    "cached": { await cached(cache, index) },
]

guard let workload = workloads[arguments[1]] else {
    FileHandle.standardError.write(Data("unknown workload \(arguments[1]), one of \(workloads.keys.sorted())\n".utf8))
    exit(2)
}

// A cached workload takes nanoseconds, so it's repeated to take long enough to time
let repetitions = arguments[1] == "cached" ? 10_000 : 1
let clock = ContinuousClock()
var durations: [Double] = []
var checksum = 0

for index in 0 ..< warmup + iterations {
    let start = clock.now
    for _ in 0 ..< repetitions { checksum &+= try await workload() }
    let elapsed = clock.now - start

    if index >= warmup {
        durations.append(Double(elapsed.components.seconds) + Double(elapsed.components.attoseconds) / 1e18)
    }
}

let output: [String: Any] = ["durations_s": durations, "repetitions": repetitions, "checksum": checksum]
print(String(data: try JSONSerialization.data(withJSONObject: output), encoding: .utf8)!)
