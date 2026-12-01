"""Download the pinned local instruction model for native LightRAG indexing."""
import argparse
import hashlib
import os
from pathlib import Path
import sys

from huggingface_hub import snapshot_download

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from corpus import load_config, private_dir, write_json
from light_local_model import FILES, MODEL_ID, REVISION, files_ready, model_spec


WEIGHTS_SHA256 = "dd924a11b4c220f385b51ffa522daea7c9f3d850e31b162bb5661df483c6d3ee"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    config = load_config(parser.parse_args().config)
    os.umask(0o077)
    private_dir(config.runtime_root)
    manifest = config.runtime_root / "graph-model.json"
    if manifest.exists():
        model_spec(config)
        print("Local graph model already configured.")
        return
    path = snapshot_download(MODEL_ID, revision=REVISION, allow_patterns=list(FILES),
                             cache_dir=str(config.runtime_root / "graph-model-cache"),
                             token=False)
    if not files_ready(Path(path)):
        raise SystemExit("Incomplete graph model download. Run this command again.")
    with (Path(path) / "model.safetensors").open("rb") as weights:
        if hashlib.file_digest(weights, "sha256").hexdigest() != WEIGHTS_SHA256:
            raise SystemExit("Downloaded graph model weights failed the integrity check.")
    write_json(manifest, {"model_id": MODEL_ID, "revision": REVISION, "path": path})
    print("Local graph model ready.")


if __name__ == "__main__":
    main()
