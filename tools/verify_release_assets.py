"""Check a firmware build directory is exactly the release of one version.

Usage: python3 tools/verify_release_assets.py <dir> <version>
"""

import hashlib
import json
import sys
from pathlib import Path

FLASH_LAYOUT = [
    ("bootloader.bin", "0x0"),
    ("partitions.bin", "0x8000"),
    ("boot_app0.bin", "0xe000"),
    ("minipar-fw-v{version}.bin", "0x10000"),
]
# PR builds add their release preview; it is never uploaded to a release.
OPTIONAL_FILES = {"release-preview.md"}


def fail(message):
    print(f"::error::{message}", file=sys.stderr)
    sys.exit(1)


def main(directory, version):
    root = Path(directory)
    app = f"minipar-fw-v{version}.bin"
    expected = [(name.format(version=version), offset) for name, offset in FLASH_LAYOUT]

    files = {p.name for p in root.iterdir()} - OPTIONAL_FILES
    wanted = {name for name, _ in expected} | {"manifest.json"}
    if files != wanted:
        fail(f"files {sorted(files)} are not {sorted(wanted)}")

    manifest = json.loads((root / "manifest.json").read_text())
    for key, value in (("name", "minipar"), ("chip", "esp32c3"), ("version", version)):
        if manifest.get(key) != value:
            fail(f"manifest {key} is {manifest.get(key)!r}, expected {value!r}")
    if manifest.get("ota") != {"file": app}:
        fail(f"manifest ota is {manifest.get('ota')!r}")

    actual = [(entry["file"], entry["offset"]) for entry in manifest.get("flash", [])]
    if actual != expected:
        fail(f"flash layout {actual} is not {expected}")

    for entry in manifest["flash"]:
        data = (root / entry["file"]).read_bytes()
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            fail(f"{entry['file']} does not match its manifest size or sha256")

    identity = f'"device_firmware":"{version}"'.encode()
    if identity not in (root / app).read_bytes():
        fail(f"{app} does not embed {identity.decode()}")

    print(f"release assets match v{version}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        fail(__doc__)
    main(sys.argv[1], sys.argv[2])
