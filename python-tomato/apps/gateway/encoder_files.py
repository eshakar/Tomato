"""Downloads the sentence encoder: python -m apps.gateway.encoder_files [folder]

Run by scripts/setup.ps1, by CI and while the image is built, never while serving. The revision
and the checksums are pinned, so everybody gets the same bytes or an error.
"""

import hashlib
import sys
from pathlib import Path

import httpx

REPOSITORY = "sentence-transformers/all-MiniLM-L6-v2"  # Apache-2.0
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
FILES = {
    "onnx/model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
}
DEFAULT_FOLDER = Path(__file__).resolve().parent.parent.parent / "encoder"


def is_intact(path: Path, digest: str) -> bool:
    if not path.exists():
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == digest


def download(folder: Path) -> None:
    for name, digest in FILES.items():
        target = folder / Path(name).name
        if is_intact(target, digest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(".partial")
        url = f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/{name}"
        with (
            httpx.stream("GET", url, follow_redirects=True, timeout=60) as reply,
            partial.open("wb") as file,
        ):
            reply.raise_for_status()
            for chunk in reply.iter_bytes():
                file.write(chunk)
        if not is_intact(partial, digest):
            partial.unlink()
            raise SystemExit(f"{name} does not match its checksum")
        partial.replace(target)
    print(f"Sentence encoder ready in {folder}")


if __name__ == "__main__":
    download(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FOLDER)
