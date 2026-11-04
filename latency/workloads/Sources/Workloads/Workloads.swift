import Foundation

// The services of a page behind the delay server, where each request takes as long as the latency it asks for, `?ms=10`
public struct Services: Sendable {
    let base: String
    let latencyMs: Int
    let session: URLSession

    public init(base: String, latencyMs: Int) {
        self.base = base
        self.latencyMs = latencyMs

        // Enough connections that requests at the same time don't wait for one
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpMaximumConnectionsPerHost = 16
        self.session = URLSession(configuration: configuration)
    }

    // The URL is built from a string, as swift-async takes a method of a library, `base.appending(path:)`, to change its
    // receiver, also when it's a constant of a value type, which keeps the requests in order
    func get(_ path: String) async throws -> Data {
        guard let url = URL(string: "\(base)/\(path)?ms=\(latencyMs)") else { throw URLError(.badURL) }

        let (data, response) = try await session.data(from: url)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }

        return data
    }
}

// Three requests that don't depend on each other: 3 latencies one after the other, 1 when they overlap
public func dashboard(_ services: Services) async throws -> Int {
    let user = try await services.get("user")
    let orders = try await services.get("orders")
    let recommendations = try await services.get("recommendations")

    return user.count + orders.count + recommendations.count
}

// The orders of a user need the user, the recommendations don't: 3 latencies, 2 when the recommendations overlap
public func profile(_ services: Services) async throws -> Int {
    let user = try await services.get("user")
    let orders = try await services.get("orders/\(user.count)")
    let recommendations = try await services.get("recommendations")

    return orders.count + recommendations.count
}

// A request that needs the one before it, which can't overlap: 2 latencies either way
public func chain(_ services: Services) async throws -> Int {
    let user = try await services.get("user")
    let orders = try await services.get("orders/\(user.count)")

    return orders.count
}

// A value of a cache, of an actor in memory, where there is nothing to wait for
public actor Cache {
    private var values: [String: Int] = [:]

    public init() {}

    public func value(for key: String) -> Int {
        if let value = values[key] { return value }

        let value = key.unicodeScalars.reduce(0) { $0 &* 31 &+ Int($1.value) }
        values[key] = value
        return value
    }
}

// The same in another actor, as two of the same type may be the same one, which keeps their calls in order
public actor Index {
    private var values: [String: Int] = [:]

    public init() {}

    public func value(for key: String) -> Int {
        if let value = values[key] { return value }

        let value = key.unicodeScalars.reduce(7) { $0 &* 33 &+ Int($1.value) }
        values[key] = value
        return value
    }
}

// Values of two caches, which only cost what running them as child tasks does, as nothing waits
public func cached(_ cache: Cache, _ index: Index) async -> Int {
    let a = await cache.value(for: "user")
    let b = await index.value(for: "orders")

    return a &+ b
}
