"""Build the locked WASI crate and package it as a Navidrome plugin."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

root = Path(__file__).resolve().parent
target = root / "target"
wasm = target / "wasm32-wasip1" / "release" / "melo_listening.wasm"
cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")).resolve()
rustflags = [
    f"--remap-path-prefix={root.parent}=/src",
    f"--remap-path-prefix={cargo_home}=/cargo",
]
subprocess.run(
    ["cargo", "build", "--locked", "--release", "--target", "wasm32-wasip1",
     "--target-dir", str(target)],
    cwd=root,
    env=os.environ | {"CARGO_ENCODED_RUSTFLAGS": "\x1f".join(rustflags)},
    check=True,
)
package = target / "melo-listening.ndp"
with TemporaryDirectory(dir=target) as directory:
    temporary = Path(directory) / package.name
    with ZipFile(temporary, "w") as archive:
        for name, source in (("manifest.json", root / "manifest.json"), ("plugin.wasm", wasm)):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, source.read_bytes())
    os.replace(temporary, package)
print(package.relative_to(root.parent))
