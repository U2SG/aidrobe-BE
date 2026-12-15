"""Copy the pinned release's licensed bytes from an existing official Git checkout."""

import argparse
import hashlib
import subprocess
from pathlib import Path

COMMIT = "54e41f736aa7abd148573cd134049ec8237027b2"
ROOT = Path(__file__).resolve().parents[1] / "ag-ui" / "1.0"
SOURCES = {
    "spec/1.0/schema.json": "schema.json",
    "spec/1.0/proto-freeze.txt": "proto-freeze.txt",
    "spec/1.0/fixtures/": "canonical-fixtures/json/",
    "spec/1.0/conformance/": "canonical-fixtures/conformance/",
    "sdks/typescript/packages/proto/__tests__/__fixtures__/bytes/": "canonical-fixtures/bytes/",
    "sdks/typescript/packages/proto/src/proto/": "proto/",
    "LICENSE": "LICENSE",
}


def freeze(checkout: Path) -> None:
    git = ["git", "--no-lazy-fetch", "-C", str(checkout)]
    listing = subprocess.check_output(
        [*git, "ls-tree", "-r", "--format=%(objectname)%x09%(path)", COMMIT,
         *(name.rstrip("/") for name in SOURCES)], encoding="utf-8",
    ).splitlines()
    entries = [line.split("\t", 1) for line in listing]
    digest_lines = []
    for oid, name in entries:
        data = subprocess.check_output([*git, "cat-file", "blob", oid])
        for source, dest in SOURCES.items():
            if name == source or (source.endswith("/") and name.startswith(source)):
                path = ROOT / (dest + name[len(source):])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                digest_lines.append(f"{hashlib.sha256(data).hexdigest()}  {path.relative_to(ROOT)}\n")
                break
    (ROOT / "SHA256SUMS").write_text("".join(sorted(digest_lines, key=lambda s: s[66:])), encoding="utf-8")
    digest = hashlib.sha256((ROOT / "schema.json").read_bytes()).hexdigest()
    (ROOT / "schema.sha256").write_text(digest + "\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream_checkout", type=Path)
    freeze(parser.parse_args().upstream_checkout)
