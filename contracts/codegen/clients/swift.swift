import Foundation
import SwiftProtobuf

func readFrame(_ url: URL) throws -> Data {
    let data = try Data(contentsOf: url)
    precondition(data.count >= 4)
    let length = data.prefix(4).reduce(0) { ($0 << 8) + Int($1) }
    precondition(data.count - 4 == length)
    return Data(data.dropFirst(4))
}

let contracts = URL(fileURLWithPath: CommandLine.arguments[1])
let output = URL(fileURLWithPath: CommandLine.arguments[2])
let wire = contracts.appendingPathComponent("fixtures/wire")
let raw = try readFrame(wire.appendingPathComponent("standard.bin"))
let outer = try EnvelopeWire(serializedBytes: readFrame(wire.appendingPathComponent("durable.bin")))
let fields = try JSONSerialization.jsonObject(with: outer.jsonUTF8Data()) as! [String: Any]
let digest = try String(contentsOf: contracts.appendingPathComponent("ag-ui/1.0/schema.sha256"), encoding: .utf8)
precondition(fields["schemaDigest"] as? String == digest.trimmingCharacters(in: .whitespacesAndNewlines))
precondition(fields["envelopeVersion"] as? Int == 1 && fields["seqId"] as? String == "9007199254740993")
precondition(fields["threadId"] as? String == "t1" && fields["runId"] as? String == "r1")
precondition(Data(base64Encoded: fields["aguiEventProtobuf"] as! String) == raw)

let files = try FileManager.default.contentsOfDirectory(
    at: contracts.appendingPathComponent("ag-ui/1.0/canonical-fixtures/bytes"),
    includingPropertiesForKeys: nil
).filter { $0.pathExtension == "bin" }
precondition(files.count == 98)
for file in files {
    let event = try StandardWire(serializedBytes: Data(contentsOf: file))
    let value = try JSONSerialization.jsonObject(with: event.jsonUTF8Data()) as! [String: Any]
    let expected = file.lastPathComponent.components(separatedBy: "Event__")[0].lowercased()
    precondition(value.count == 1 && value.keys.first!.lowercased() == expected, file.lastPathComponent)
    try event.serializedData().write(to: output.appendingPathComponent(file.lastPathComponent))
}
