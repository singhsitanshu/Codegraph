# Build contracts

`app/guardrails/model.py` is the shared vocabulary. Function signatures:

| Module | Provides |
| --- | --- |
| `languages/{python,golang,javascript,java}.py` | `ADAPTER: LanguageAdapter` |
| `snapshot.py` | `GitRepository(path)`: `resolve(ref) -> sha`, `tree(ref) -> dict[path, blob_sha]`, `read_blob(sha) -> bytes`, `renames(base, head) -> dict[old_path, new_path]`, `first_parent(since, until) -> list[(commit, parent)]`, `merge_base(a, b)`. Reads git objects; never touches the working tree. |
| `graph.py` | `GraphBuilder(repo, adapters=None)`: `build(ref) -> ImportGraph`. Facts cached per blob. |
| `rules.py` | `load_ruleset(text) -> RuleSet` (raises `RuleError` with a plain message), `dump_ruleset(ruleset) -> str`, `PathMatcher` |
| `check.py` | `evaluate(ruleset, graph) -> tuple[Violation, ...]`, `check(ruleset, base, head, renames) -> CheckResult` |
| `suggest.py` | `suggest(graph, history=()) -> tuple[Suggestion, ...]` |
| `report.py` | text, markdown and JSON rendering |
| `cli.py`, `__main__.py` | `python -m app.guardrails suggest|check` |
| `benchmarks/guardrails/replay.py` | history replay using exactly `check` |

Rule file, `.codegraph/architecture.yml`:

```yaml
version: 1
exclude: ["**/testdata/**"]        # added to the built-in test/vendor defaults
modules:
  models: ["models/**"]
  services: ["services/**"]
rules:
  - id: models-below-services
    from: [models]                 # or "*"
    to: [services]
    reason: Models are the persistence layer and know nothing of services.
    allowed: []                    # only with from: "*"
    except:
      - {from: "models/a.go", to: "services/x/**", reason: "Known debt"}
    type_imports: allow            # or forbid
  - id: layers
    layers: [cmd, routers, services, models]   # highest first; lower may not import higher
```

`layers` expands to one `Rule` per lower/higher pair, id `layers:models->services`.
Globs: `**` crosses directories, `*` does not, and `models/**` also matches the
directory `models` itself, because Go targets are directories.
