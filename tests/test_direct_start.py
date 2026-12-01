"""Fresh workspaces route to LightRAG before installing anything into a client."""
import json
from pathlib import Path
import subprocess
import sys

from corpus import load_config
from test_cli import CLI


def test_new_workspace_and_an_existing_binding(tmp_path):
    source = tmp_path / 'input'
    source.mkdir()
    workspace = tmp_path / 'workspace'
    setup = [sys.executable, str(Path(CLI).parents[1] / 'scripts/start.py'),
             '--workspace', str(workspace), '--client', 'claude',
             '--skills-dir', str(tmp_path / 'skills'), '--source']
    empty = subprocess.run([*setup, str(source)], capture_output=True, text=True)
    assert empty.returncode == 1 and 'No readable documents' in empty.stderr
    config_path = workspace / 'config.json'
    config = load_config(config_path)
    assert config.search_backend == 'lightrag' and config.vault_root is None
    assert not (tmp_path / 'skills').exists()
    response = subprocess.run([sys.executable, str(CLI), '--config', str(config_path),
                               'search', 'Where is the definition?'], capture_output=True, text=True)
    assert json.loads(response.stdout)['reason'] == 'light_setup_needed'

    other = tmp_path / 'other'
    other.mkdir()
    retry = subprocess.run([*setup, str(other)], capture_output=True, text=True)
    assert retry.returncode == 1 and 'different setup' in retry.stderr
    assert load_config(config_path).source_root == source


def test_mixed_search_can_cite_a_definition_and_calculation_from_one_chunk():
    from light_direct import _select_quotes

    definition = ((3, 140), ('a', 0, 60), 'one', 'definition')
    calculation = ((2, 140), ('b', 0, 70), 'one', 'calculation')
    unrelated = ((0, 140), ('c', 0, 70), 'one', 'unrelated appendix')
    comparison = ((2, 140), ('d', 0, 70), 'two', 'comparison')
    groups = [[definition, calculation, unrelated], [definition, comparison]]

    assert list(_select_quotes(groups)) == [
        ('one', 'definition'), ('two', 'comparison'), ('one', 'calculation')
    ]
