# Transport vectors

The standard JSON and Protobuf payload are the upstream `RunStartedEvent/valid/minimal.json` and its committed unframed bytes. `standard.bin` adds only the 4-byte frame length. `durable.bin` was encoded independently using protoc, the same canonical event bytes and the pinned envelope. All four files use the same event. Durable cursor 9007199254740993 exercises 64-bit precision across the JavaScript boundary. Decode either Durable sample to the complete record in `expected.json`; decode either standard sample to its `event`.

For network segmentation, concatenate two copies of either binary fixture, and deliver byte by byte or in one chunk. The decoder must emit two frames. Omit the last byte and close after delivering the first frame to exercise truncated transport. Neither case establishes that the run reached a terminal state.
