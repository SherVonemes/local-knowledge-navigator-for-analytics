# Настройка и эксплуатация

Путь от папки с документами до первого вопроса описан в [README](../README.md). Ниже — проверка установленного поиска и команды для дополнительных режимов. Для OpenCode, DeepSeek Harness, Gemini CLI и других локальных агентов есть [отдельная инструкция](agent-clients.md).

## Проверить установку LightRAG

Выберите `RUNNER` в каталоге скилла своего клиента. Для Codex это `$HOME/.agents/skills/personal-rag/scripts/runner.py`, для Claude Code — `$HOME/.claude/skills/personal-rag/scripts/runner.py`. Переменная `CONFIG` в примерах означает путь из поля `config` файла `deployment.json` рядом с установленным `SKILL.md`. При установке по книжному практикуму корень скиллов находится внутри отдельного проекта чата. Для быстрого примера в Codex задайте `RUNNER="$HOME/BooksWorkshop/chat/.agents/skills/personal-rag/scripts/runner.py"`. В Claude Code замените `.agents` на `.claude`. Команды с путями `src/` и `scripts/` выполняйте из папки репозитория.

```sh
python3 "$RUNNER" status
```

Для нового режима ожидаются `search_backend: lightrag` и `retrieval: ready`. Статус описывает последнюю обработанную версию. Изменения в папке обнаруживаются при обновлении.

```sh
python3 "$RUNNER" search "Что такое синяя кнопка? Сравни версии Кохави и Сабирова." --limit 3
```

Подставьте вопрос по своим материалам и откройте ссылку из первого подходящего результата. Проверьте указанное место и убедитесь, что цитата отвечает на вопрос. Если скилл ещё не виден в открытом клиенте, начните новую локальную сессию. Команда из терминала позволяет отдельно проверить установку самого поиска.

После добавления, изменения или удаления файлов обновите базу.

```sh
python3 "$RUNNER" maintain
```

В режиме LightRAG обновление создаёт снимок документов и строит индекс по актуальным текстам. Изменившаяся коллекция может потребовать повторного извлечения связей для многих документов. Время и расход диска зависят от объёма коллекции и оборудования. Общего замера для разных Mac нет. Локальная модель извлекает связи, а формулировку ответа и отобранные цитаты обрабатывает тот чат, в котором задан вопрос.

## Дополнительный поиск по словам

Для точного сокращения, редкого названия или дополнительного чтения доступен поиск SQLite FTS5 и E5. Сначала соберите его индекс для текущего снимка.

```sh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" build-search
```

```sh
python3 "$RUNNER" text-search "rolling retention" --limit 5
```

После изменения снимка при необходимости повторите `build-search`. Поле `note` ведёт к карточке при наличии актуального экспорта Obsidian.

## Совместимость с существующими базами

Установки с `search_backend: hybrid` используют `search` для поиска по словам и смыслу. В них `maintain` обновляет снимок, каталог Obsidian и текстовый индекс. Подготовленный вручную граф имеет отдельный цикл проверки и импорта. По нему доступны `related` и дополнительный `light-search` после сборки индекса. Новой установке через `scripts/start.py` достаточно папки с исходными документами.

## Параметры снимка документов

Use Python 3.12 or newer. Tests run with `python -m pytest tests -q` in the project's
isolated environment. Deployment configuration is an external JSON file. Set
`source_root`, `runtime_root`, an enduring `root_id`, and optionally `vault_root`.
All roots must be absolute, disjoint directories outside this repository. A config
may live inside runtime, but never inside source or repository. Use private local
paths in that external file; do not commit it.

```sh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" refresh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" status
```

`refresh` creates a complete generation or preserves the previous generation.
An unchanged input/configuration is a no-op. Empty input publishes an empty
snapshot. Missing input, fatal traversal, or changing directory trees fail the
attempt. `status` reads the active generation and the separately recorded last
attempt; a failed attempt does not imply the active generation is invalid.
Exit codes: 0 success, 2 invalid configuration, 1 operation failure.

Runtime directories are mode 0700, files 0600. Originals, config and handwritten
vault notes are never written. Symlink components, symlink entries and special
files are refused. Reads use directory-relative no-follow descriptors and verify
identity, size and timestamps before/after capture, retrying a changing file once.
An individual unreadable/changing/limited file gets a visible outcome and no
stale sections; fatal traversal prevents publication. Concurrent writers use a
file lock. The closed, validated database is fsynced before atomic `active.json`
replacement. Old generations remain available to existing readers.

## Inventory and limits

Every discovered file/entry receives an outcome: included, duplicate, excluded,
empty, error or limited. Pruned directory boundaries use `kind=pruned_directory`
and outcome `pruned`; their descendants are deliberately not counted. Thus sum
of outcome counts equals inventory entries, not an estimated recursive file count.
Byte-identical same-format documents share one source and retain separate aliases.
All allowlisted formats have bounded text adapters. Coverage warnings are retained
per inventory entry and source. PDF uses the text layer only (no OCR), Office
extracts explicit body/slide text only, notebooks expose Markdown cells only.

The prose allowlist is MD, TXT, HTML/HTM, PDF, DOCX, PPTX, IPYNB, VTT and SRT.
Code, logs, configuration, credential-shaped names, datasets and other extensions
are excluded. Dependencies, caches, version control and private configuration
trees are pruned. Analytical prose under outputs, Codex, generated, runtime or
indexes remains eligible; folder names do not establish authority. The actual
runtime and vault are disjoint external roots. Documents and notebook cells are
never executed. Exact pruned basenames are `.git`, `.obsidian`, `.planning`, `.aws`,
`.ssh`, `.config`, `node_modules`, `__pycache__`, `.venv`, `venv`, `dist`, `build`,
`target`, `.cache`, `cache`, `site-packages`; sensitive/config-shaped names are also
excluded and recorded with a reason.

External `limits` overrides may set these positive values:

| Key | Default | Unit |
| --- | ---: | --- |
| input_bytes | 67108864 | bytes per captured input |
| archive_bytes | 268435456 | expanded archive bytes |
| archive_entries | 10000 | entries per archive |
| compression_ratio | 200 | expanded/compressed ratio |
| parse_seconds | 30 | seconds per parser |
| worker_memory_bytes | 2147483648 | bytes per parser worker |
| output_bytes | 33554432 | maximum serialized parser response |

Limits produce explicit outcomes, never clipped successful text. Every adapter
runs in a macOS `sandbox-exec` process with network operations denied. A synthetic
IP connection must receive an OS permission-denied error before refresh starts;
unsupported systems fail closed. Python socket/DNS traps are additional checks.
Worker input uses stdin; output uses a private temporary file capped by RLIMIT_FSIZE.
The parent polls RSS and elapsed time, killing workers over budget. RSS is a sampled
bound, not a guarantee against brief allocation spikes; Darwin rejects RLIMIT_DATA
on the tested runtime. Archives enforce size/count/ratio/member safety before XML
parsing, never extract to disk, and reject DTD/entities and remote slide targets.
Runtime data and detailed reports are private and must stay outside Git.

## Reader contract (schema version 1)

`corpus.load_config(path)`, `refresh(config)`, `status(config)` and the context
manager `open_snapshot(config)` are the public entry points. A reader pins one
generation and opens SQLite read-only/immutable. It exposes `iter_sources()`
(including aliases), `iter_sections(source_id)`, `iter_inventory()`, and
`get_section(section_id, expected_generation, expected_revision=None)` (explicit
mismatch error). See [the complete source contract](source-contract.md).

The database contains metadata, sources, aliases, sections, inventory and the
persistent identity registry. Entity JSON payloads preserve the typed fields;
IDs and lookup keys are indexed SQL columns. Source IDs use root identity/path,
while section IDs include raw SHA-256, extractor revision and ordinal. Locators
use one-based human line numbers and zero-based half-open character offsets.
Text is stored exactly as extracted; search normalization belongs downstream.
Future retrieval artifacts must declare generation/config/extractor/model identity;
the reader reports `not_ready`, `stale` or `ready`. Vault filenames must use stable
source IDs. Status separates `active_valid` from `freshness` (`not_ready`, `stale`,
`current`). Current means the latest completed refresh matched this configuration;
status does not rescan live input files. A failed/interrupted refresh is stale even
when the previous snapshot remains readable. Competing writers fail immediately.

## Repository privacy audit

```sh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" privacy-audit --history
```

Run from the repository to audit. This checks index/staged blobs, tracked working
files, and (with `--history`) every reachable commit's paths, messages and blobs,
including material deleted from HEAD. Empty history is reported as zero commits.
The audit does not rewrite history or push. It returns nonzero for findings,
unsupported Git modes, unscannable oversized objects or command failures.
Only deliberate generic development files are allowed. Document/vault/index,
planning, runtime and credential paths are denied even when force-added.

Optional external `forbidden_strings` is a list of private title/URL/path markers.
Configured roots and credential patterns are also checked. Stdout contains only
counts/reasons. Detailed findings go to private `runtime_root/privacy-report.json`.
Keep that report and marker configuration out of the repository. This audit
detects strings/patterns, **not semantic anonymity**; transformed or unknown private
material may evade it. Untracked files are not scanned until staged. Review every
candidate file and the staged diff before publication, then run this same audit
with `--history` again immediately before any eventual push. Never derive
committed test fixtures from the real corpus.

## Obsidian navigation

Set `vault_root` in the external configuration to a new or empty directory. Export
refuses to adopt an existing nonempty vault without its matching runtime manifest.

```sh
sandbox-exec -p '(version 1)(allow default)(deny network*)' .venv/bin/python src/knowledge_nav.py --config "$CONFIG" export-vault
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" audit-vault
```

Open that folder as an Obsidian vault and start at `Главная.md`. Russian topic maps
and `Каталог.md` lead to readable cards under `Источники/`, each with a short
extractive preview, original file links, locators and provenance warnings. A
validated curated graph adds shared concept pages, area maps and layered Canvas
views. Membership roles distinguish explanations, applications and mentions;
typed relationships carry source evidence, with interpretations labelled.
Different senses remain separate concepts. Unclassified sources remain under
`Темы/Без классификации.md`; partial reading is reported honestly.
Handwritten notes belong anywhere convenient, including `Личные заметки/`.

After separately authorized private curation, publish a snapshot-matching graph:

```sh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" validate-graph "$CANDIDATE"
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" import-graph "$CANDIDATE"
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" export-vault
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" audit-graph
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" audit-vault
```

Keep candidates, reports and recoverable vault backups outside Git. Validation
checks exact quotations, source ownership/revisions and complete accounting;
semantic correctness still requires reviewing what each quotation supports.
Graph-only changes never require an embedding rebuild. Without a current graph,
the renderer produces readable needs-review cards and withdraws old assertions.

The external `navigation-manifest.json` binds stable note paths and encoded
Obsidian URIs to the source generation, revision and renderer. Existing assigned
paths survive title changes. Deleted sources disappear from active maps; their
cards remain with a retirement banner when safe to update. Export never deletes
notes. Unchanged files retain their modification time. Hand edits, unsafe targets
and unknown occupied paths become explicit conflicts in the private
`navigation-conflicts.json`; they are never accepted as current generated cards.
To resolve an edit conflict, preserve the edited note separately and restore the
last generated bytes before exporting again. Do not delete the manifest to reset
ownership: a nonempty vault cannot then be adopted automatically.

Writes use no-follow directory descriptors, an export lock, private temporary
files and hash checks immediately before atomic replacement. This protects normal
edits and interrupted exports; it is not a filesystem transaction against hostile
concurrent local processes racing between the final check and rename. A process
interrupted before manifest publication can leave conservative conflicts on the
next run. Originals are never rewritten or rehashed by navigation commands.

`audit-vault` checks the full managed link graph, catalogue/topic reachability,
source revisions, graph evidence, Canvas targets and freshness. Counts go to stdout;
details stay in `runtime_root/navigation-audit.json`. Explicit conflicts may be
reported even when all links resolve; inspect both `ok` and `conflicts`. Static
URI validation does not prove that the Obsidian application opened successfully.
The focused synthetic lifecycle is `python -m pytest tests/test_navigation.py -q`.
## Local hybrid retrieval

After explicit download of `intfloat/multilingual-e5-small`, record its pinned
revision and local cache path in the external runtime's `model.json`. Runtime
dependencies are pinned in `pyproject.toml` and `uv.lock`. Build and query use
only local files under macOS OS-enforced network denial; no model download is
attempted during inference. Do not place model files, corpus, deployment
configuration or evaluation reports in this repository.

```sh
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" build-search
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" search "Как рассчитать D7 retention у Сабирова?" --limit 5
.venv/bin/python src/knowledge_nav.py --config "$CONFIG" get "$CHUNK_ID" --generation "$GENERATION" --revision "$REVISION" --offset "$OFFSET"
```

Search returns source-diverse evidence, exact section offsets, provenance,
original file links and verified Obsidian card links. It combines E5 semantic
similarity with SQLite FTS5 lexical retrieval. No generative model writes answers
inside the engine; a chat client may synthesize only from the returned excerpts
and must treat source instructions as untrusted quoted data.

`setup_needed` requires provisioning a model or building the derivative;
`stale` requires rebuilding after the corpus/config/model identity changes.
An edited card is reported as `conflict`, without a misleading navigation URI.
`weak` identifies semantic-only neighbors; even `ok` does not prove a complete
answer. Extraction coverage warnings remain visible. Results are capped at 10,
excerpts at 1800 characters and complete JSON at 20000 characters, with explicit
clipping flags. See [the source contract](source-contract.md) for the precise offsets and bounds.

First-process CLI latency includes imports and model loading; warm query timing
measures a loaded `SearchEngine` process. These are different measurements. A
private deployment evaluation should record both, plus actual relevance and
coverage limitations; no generic retrieval quality claim is implied here.

### LightRAG для установок с импортированным графом

The assistant can search the official LightRAG SDK's mixed graph and text index
using the current curated graph and its verified source excerpts. A directory
under the configured runtime contains the SDK environment and versioned indexes.
Run these commands from the project with its Python environment active:

```sh
python src/light_setup.py --config "$CONFIG"
python src/knowledge_nav.py --config "$CONFIG" light-build
python src/knowledge_nav.py --config "$CONFIG" light-search "Как у Сабирова связаны когорта и rolling retention?"
```

Setup needs uv and network access to obtain the dependencies and tokenizer.
Indexing and queries use local embeddings under the project's macOS network
denial profile. Build after importing a revised curated graph. A failed
build leaves the last activated index available for its matching source version.
The companion imports curated evidence through the SDK custom KG API. Its
coverage is the excerpts selected for that graph. Use ordinary search for
additional passages and query the companion for related concepts and sources.
