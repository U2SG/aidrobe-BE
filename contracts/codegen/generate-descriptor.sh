#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
# Descriptor data, not generated Python with a compiler-specific runtime guard.
protoc -I contracts/ag-ui/1.0/proto -I contracts/durable-profile \
  --include_imports --descriptor_set_out=contracts/durable-profile/wire-descriptors.pb \
  types.proto patch.proto events.proto envelope.proto
