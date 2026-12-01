"""Provision the pinned embedding model once, before offline indexing."""
import argparse
import os
from pathlib import Path
import sys

from huggingface_hub import snapshot_download

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from corpus import load_config, private_dir, write_json
from embeddings import model_spec


MODEL_ID = "intfloat/multilingual-e5-small"
REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
FILES = ["model.safetensors", "1_Pooling/config.json", "config.json",
         "modules.json", "sentence_bert_config.json", "sentencepiece.bpe.model",
         "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    config = load_config(parser.parse_args().config)
    os.umask(0o077)
    private_dir(config.runtime_root)
    manifest = config.runtime_root / "model.json"
    if manifest.exists():
        spec = model_spec(config)
        if not all((Path(spec["path"]) / name).is_file() for name in FILES):
            raise SystemExit("The existing model is incomplete. Check the path in model.json.")
        print("Local model already configured.")
        return
    model_path = snapshot_download(MODEL_ID, revision=REVISION, allow_patterns=FILES,
                                   cache_dir=str(config.runtime_root / "model-cache"),
                                   token=False)
    if not all((Path(model_path) / name).is_file() for name in FILES):
        raise SystemExit("Incomplete model download. Run this command again.")
    write_json(manifest, {"model_id": MODEL_ID, "revision": REVISION, "path": model_path})
    print("Local model ready.")


if __name__ == "__main__":
    main()
