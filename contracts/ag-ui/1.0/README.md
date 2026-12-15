# AG-UI 1.0 frozen sources

The source revision is `54e41f736aa7abd148573cd134049ec8237027b2` of the MIT-licensed [official repository](https://github.com/ag-ui-protocol/ag-ui/tree/54e41f736aa7abd148573cd134049ec8237027b2).

| Local file or directory | Upstream path |
| --- | --- |
| `schema.json` | `spec/1.0/schema.json` |
| `proto-freeze.txt` | `spec/1.0/proto-freeze.txt` |
| `proto/*.proto` | `sdks/typescript/packages/proto/src/proto/` |
| `canonical-fixtures/json/` | `spec/1.0/fixtures/` |
| `canonical-fixtures/bytes/` | `sdks/typescript/packages/proto/__tests__/__fixtures__/bytes/` |
| `canonical-fixtures/conformance/` | `spec/1.0/conformance/` |
| `LICENSE` | `LICENSE` |

`schema.sha256` is the lowercase hex digest of the exact upstream file bytes including the final newline. `SHA256SUMS` lists every vendored upstream file. The JSON document root validates an event. Use the `#RunAgentInput` anchor to validate a request.

Each official binary is an unframed `ag_ui.Event`. The corresponding JSON is `canonical-fixtures/json/<Anchor>/valid/<case>.json` for `canonical-fixtures/bytes/<Anchor>__<case>.json.bin`. The official code generator derives the three Protobuf definitions from the Schema and the append-only field number registry. Durable metadata has its own proto, version and media type.

On successful GitHub runs, each `durable-wire-<language>` artifact includes generated bindings and `wire-conformance.json`. The report records the tested commit, the fixture name, and SHA-256 of the original and re-encoded bytes for all 98 Events. The comparison checks decoded fields, including presence and oneofs. Protobuf permits equivalent map orders on the wire. The backend producer's separate test checks its exact bytes against the upstream encoder corpus.

Regenerate this directory with `python3 contracts/codegen/freeze_agui.py <upstream-checkout>`. The checkout must contain the pinned commit. Generate the descriptor set with `sh contracts/codegen/generate-descriptor.sh`; it is a machine-readable projection of the four .proto sources including standard Protobuf imports. A protocol upgrade changes the pin, schema digest, fixtures and compatibility review together.

The upstream transport contracts specify HTTP negotiation, LF and the big-endian uint32 frame length. [SSE](https://docs.ag-ui.com/spec/1.0/basic/transports/http-sse) · [Protobuf](https://docs.ag-ui.com/spec/1.0/basic/transports/http-protobuf)
