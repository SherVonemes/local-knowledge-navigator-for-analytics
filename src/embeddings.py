"""Pinned E5 inference; no downloads and no network-capable inference process."""
import json
import os
from pathlib import Path

from corpus import RefreshError, digest
from worker import network_denied_here

PREPROCESSING = 'e5-prefix-normalized-384-title32-chunk384-overlap48-numeric65-v2'


def model_spec(config):
    try:
        spec = json.loads((config.runtime_root / 'model.json').read_text())
        if spec['model_id'] != 'intfloat/multilingual-e5-small' or len(spec['revision']) != 40:
            raise ValueError()
        return spec
    except (OSError, ValueError, KeyError):
        raise RefreshError('setup_needed') from None


def identity(config):
    spec = model_spec(config)
    return digest(json.dumps([spec['model_id'], spec['revision'], PREPROCESSING]).encode())


class Embedder:
    def __init__(self, config):
        if not network_denied_here():
            raise RefreshError('network_denial_required')
        spec = model_spec(config)
        if not Path(spec['path']).is_dir():
            raise RefreshError('setup_needed')
        for name in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY', 'DO_NOT_TRACK'):
            os.environ[name] = '1'
        os.environ['TOKENIZERS_PARALLELISM'] = 'false'
        import torch
        from sentence_transformers import SentenceTransformer
        torch.set_num_threads(int(spec.get('threads', 4)))
        self.device = spec.get('device', 'cpu')
        self.batch_size = int(spec.get('batch_size', 32))
        self.model = SentenceTransformer(spec['path'], device=self.device,
                                         local_files_only=True, trust_remote_code=False)
        self.tokenizer = self.model.tokenizer
        # Tokenization itself is intentionally allowed above the model ceiling;
        # every final representation is budgeted before encode.
        self.model.max_seq_length = 512
        self.tokenizer.model_max_length = 10**9
        if self.model.get_embedding_dimension() != 384:
            raise RefreshError('invalid_model_dimension')

    def count(self, text):
        return len(self.tokenizer(text, add_special_tokens=True, truncation=False)['input_ids'])

    def encode(self, texts):
        if any(self.count(text) > 512 for text in texts):
            raise RefreshError('token_budget_exceeded')
        return self.model.encode(texts, batch_size=self.batch_size, normalize_embeddings=True,
                                 show_progress_bar=False, convert_to_numpy=True)

    def title(self, title):
        offsets = self.tokenizer(title, add_special_tokens=False, return_offsets_mapping=True)['offset_mapping']
        return title[:offsets[31][1]] if len(offsets) > 32 else title
