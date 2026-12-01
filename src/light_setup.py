"""Install the optional SDK into its own runtime using the project's Python."""
import argparse
import os
from pathlib import Path
import site
import subprocess
import sys

from corpus import load_config, private_dir


def install(config):
    root = config.runtime_root / 'lightrag'
    private_dir(root)
    env = root / 'venv'
    python = env / 'bin' / 'python'
    if not python.is_file():
        subprocess.run(['uv', 'venv', '--python', sys.executable, str(env)], check=True)
    subprocess.run(['uv', 'pip', 'install', '--python', str(python),
                    'lightrag-hku==1.5.8', 'snowballstemmer==3.0.1'], check=True)
    # Share the already configured, local E5 stack without modifying its environment.
    target = subprocess.check_output([str(python), '-c',
                                      'import sysconfig;print(sysconfig.get_path("purelib"))'],
                                     text=True).strip()
    (Path(target) / 'base_model.pth').write_text(site.getsitepackages()[0] + '\n')
    subprocess.run([str(python), '-c', 'import tiktoken; tiktoken.get_encoding("o200k_base")'],
                   cwd=root, env={**os.environ, 'TIKTOKEN_CACHE_DIR': str(root / 'tokenizer')}, check=True)


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    args.add_argument('--config', required=True)
    os.umask(0o077)
    install(load_config(args.parse_args().config))
