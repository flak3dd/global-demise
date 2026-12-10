import Foundation

/// Arbitrary JSON value used for dynamic backend payloads (`profile`, `event.data`, GX10 `details`).
enum JSONValue: Codable, Hashable, Sendable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let b = try? container.decode(Bool.self) {
            self = .bool(b)
        } else if let i = try? container.decode(Int.self) {
            self = .number(Double(i))
        } else if let d = try? container.decode(Double.self) {
            self = .number(d)
        } else if let s = try? container.decode(String.self) {
            self = .string(s)
        } else if let obj = try? container.decode([String: JSONValue].self) {
            self = .object(obj)
        } else if let arr = try? container.decode([JSONValue].self) {
            self = .array(arr)
        } else {
            self = .null
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let s): try container.encode(s)
        case .number(let n): try container.encode(n)
        case .bool(let b): try container.encode(b)
        case .object(let o): try container.encode(o)
        case .array(let a): try container.encode(a)
        case .null: try container.encodeNil()
        }
    }

    var stringValue: String? {
        switch self {
        case .string(let s): return s
        case .number(let d): return String(d)
        case .bool(let b): return b ? "true" : "false"
        default: return nil
        }
    }

    var doubleValue: Double? {
        switch self {
        case .number(let d): return d
        case .string(let s): return Double(s)
        default: return nil
        }
    }

    var displayString: String {
        switch self {
        case .string(let s):
            return s
        case .number(let d):
            let nf = NumberFormatter()
            nf.numberStyle = .decimal
            if d.rounded() == d && abs(d) < 1_000_000_000 {
                nf.maximumFractionDigits = 0
            } else {
                nf.maximumFractionDigits = abs(d) >= 100 ? 2 : 4
            }
            return nf.string(from: NSNumber(value: d)) ?? String(format: "%.2f", d)
        case .bool(let b):
            return b ? "true" : "false"
        case .null:
            return "—"
        case .array(let a):
            return a.isEmpty ? "[]" : "[\(a.map(\.displayString).joined(separator: ", "))]"
        case .object(let o):
            let pairs = o.keys.sorted().prefix(4).map { "\($0): \(o[$0]?.displayString ?? "—")" }
            return "{\(pairs.joined(separator: ", "))}"
        }
    }
}
