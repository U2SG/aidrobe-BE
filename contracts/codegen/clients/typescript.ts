import assert from "node:assert/strict";
import { readFileSync, readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fromBinary, toBinary } from "@bufbuild/protobuf";
import { EventSchema } from "./generated/events_pb";
import { DurableEventFrameSchema } from "./generated/envelope_pb";

const root = process.argv[2];
const wire = join(root, "fixtures/wire");
const golden = JSON.parse(readFileSync(join(wire, "expected.json"), "utf8"));
const unframe = (bytes: Buffer) => {
  assert.equal(bytes.readUInt32BE(), bytes.length - 4);
  return bytes.subarray(4);
};
const standard = unframe(readFileSync(join(wire, "standard.bin")));
const envelope = fromBinary(DurableEventFrameSchema, unframe(readFileSync(join(wire, "durable.bin"))));
assert.equal(envelope.envelopeVersion, 1);
assert.equal(envelope.seqId.toString(), golden.seq_id);
assert.equal(envelope.schemaDigest, golden.schema_digest);
assert.equal(envelope.runId, golden.run_id);
assert.equal(envelope.threadId, golden.thread_id);
assert.deepEqual(Buffer.from(envelope.aguiEventProtobuf), standard);
const inner = fromBinary(EventSchema, standard);
assert.equal(inner.event.case, "runStarted");
if (inner.event.case === "runStarted") assert.equal(inner.event.value.runId, golden.event.runId);

const corpus = join(root, "ag-ui/1.0/canonical-fixtures");
const files = readdirSync(join(corpus, "bytes")).filter(p => p.endsWith(".bin"));
assert.equal(files.length, 98);
for (const file of files) {
  const [anchor, name] = file.slice(0, -4).split("__");
  const example = JSON.parse(readFileSync(join(corpus, "json", anchor, "valid", name), "utf8"));
  const event = fromBinary(EventSchema, readFileSync(join(corpus, "bytes", file)));
  const kind = event.event.case?.replace(/([A-Z])/g, "_$1").toUpperCase();
  assert.equal(kind, example.type, file);
  writeFileSync(join(process.argv[3], file), toBinary(EventSchema, event));
}
