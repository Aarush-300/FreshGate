"""Install pinned CPU inference assets used when the remote evidence judge is unavailable."""
from pathlib import Path
import hashlib
import sys
import shutil
import tempfile
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.local_judge import MODEL_DIR, MODEL_REVISION


def main():
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    base = f"https://huggingface.co/Xenova/nli-deberta-v3-xsmall/resolve/{MODEL_REVISION}"
    manifest = {
        "tokenizer.json": "a86f883318afa11c8c10466f1bf4efaeb6ded28a52cbe57217a8fa0d0a2a87df",
        "onnx/model_quantized.onnx": "3fac2500c45c75af42c7711de0d1b93d59577456100208be0dc1f9e8811946b6",
    }
    for name, digest in manifest.items():
        target = MODEL_DIR / Path(name).name
        if target.exists():
            with target.open("rb") as cached:
                if hashlib.file_digest(cached, "sha256").hexdigest() == digest:
                    continue
        with tempfile.NamedTemporaryFile(dir=MODEL_DIR, delete=False) as tmp:
            part = Path(tmp.name)
        try:
            with urllib.request.urlopen(f"{base}/{name}", timeout=90) as response, part.open("wb") as out:
                shutil.copyfileobj(response, out)
            with part.open("rb") as cached:
                if hashlib.file_digest(cached, "sha256").hexdigest() != digest:
                    raise ValueError(f"Unexpected checksum for {name}")
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
        print(f"Installed {target.name}")


if __name__ == "__main__":
    main()
