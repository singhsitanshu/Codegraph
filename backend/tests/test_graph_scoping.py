"""Unit coverage for repository-scoped, micro-batched Neo4j writes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from unittest.mock import call as expected_call
from uuid import uuid4

import pytest
from neo4j import Driver

from app.agent.code_queries import (
    CALLERS_QUERY,
    REPOSITORY_TOKEN_QUERY,
    fetch_repository_total_tokens,
)
from app.graph.queries import GRAPH_QUERY, NODE_CODE_QUERY
from app.graph.writer import (
    DEFAULT_BATCH_SIZE,
    DELETE_FILES_QUERY,
    DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    DELETE_OUTGOING_CALLS_QUERY,
    DELETE_REPOSITORY_QUERY,
    DELETE_STALE_FUNCTIONS_QUERY,
    FETCH_EXISTING_DEFINITIONS_QUERY,
    FETCH_FILE_SYMBOLS_QUERY,
    MERGE_CALLS_QUERY,
    MERGE_EXTERNAL_CALLS_QUERY,
    MERGE_FILES_QUERY,
    MERGE_FUNCTIONS_QUERY,
    MERGE_REPOSITORY_TOKENS_QUERY,
    RepositoryGraphWriter,
)
from app.ingestion import ingestion_progress
from app.ingestion.batching import chunk_data
from app.ingestion.graph_ingestion import (
    apply_repository_changes,
    rebuild_repository_graph,
    rebuild_repository_graph_with_progress,
)
from app.parsing.entity_identity import generate_function_entity_id
from app.parsing.parse_results import IdentifiedFile, IdentifiedFunction
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from app.parsing.symbols.records import encode_symbols


REPO = "owner/repository-a"


def _mock_driver(existing_definitions=None, existing_files=None):
    transaction = MagicMock()
    transaction.run = AsyncMock()
    transaction.run.return_value.consume = AsyncMock()
    session = MagicMock()

    async def execute_write(callback):
        await callback(transaction)

    session.execute_write = AsyncMock(side_effect=execute_write)
    session.attach_mock(transaction.run, "transaction_run")
    stored = {
        FETCH_EXISTING_DEFINITIONS_QUERY: existing_definitions or [],
        FETCH_FILE_SYMBOLS_QUERY: existing_files or [],
    }

    async def run(query, **_):
        if query == DELETE_REPOSITORY_QUERY:
            return MagicMock(consume=AsyncMock())
        return MagicMock(data=AsyncMock(return_value=stored[query]))

    session.run = AsyncMock(side_effect=run)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context
    return driver, session, transaction


async def _fake_embeddings(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2, 0.3] for _ in texts]


def _parse(file_path: str, source: str, repository: str = REPO) -> IdentifiedFile:
    parsed_source = asyncio.run(
        CodeParser().parse_file(file_path, source.encode("utf-8"))
    )
    return identify_parsed_source(
        parsed_source,
        repository=repository,
        file_path=file_path,
    )


def _identified_file(
    file_path: str,
    function_names: tuple[str, ...] = (),
    repository: str = REPO,
) -> IdentifiedFile:
    """Build writer input directly, without running the parser."""

    return IdentifiedFile(
        repository=repository,
        file_path=file_path,
        language="python",
        functions=tuple(
            IdentifiedFunction(
                name=name,
                qualified_name=name,
                signature="()",
                definition_discriminator="signature:();occurrence:1",
                start_line=1,
                end_line=1,
                start_column=0,
                end_column=0,
                raw_code="",
                calls=(),
                entity_id=generate_function_entity_id(
                    repository,
                    file_path,
                    "python",
                    name,
                    "signature:();occurrence:1",
                ),
            )
            for name in function_names
        ),
    )


def _run_ingestion(driver, ingestion):
    with (
        patch("app.graph.writer.get_neo4j_driver", return_value=driver),
        patch(
            "app.ingestion.graph_ingestion.generate_embeddings",
            side_effect=_fake_embeddings,
        ) as embed_batch,
        patch(
            "app.ingestion.graph_ingestion.run_leiden_clustering",
            new=AsyncMock(),
        ) as cluster_graph,
        patch(
            "app.ingestion.graph_ingestion.label_and_store_communities",
            new=AsyncMock(),
        ) as label_communities,
    ):
        asyncio.run(ingestion)
    return embed_batch, cluster_graph, label_communities


def _rebuild(driver, files, repo_name=REPO, total_repo_tokens=50):
    return _run_ingestion(
        driver,
        rebuild_repository_graph(files, repo_name, total_repo_tokens),
    )


def _apply_changes(driver, changed_files, deleted_file_paths=()):
    return _run_ingestion(
        driver,
        apply_repository_changes(changed_files, REPO, list(deleted_file_paths)),
    )


def _batches(transaction, query):
    return [
        item
        for call in transaction.run.await_args_list
        if call.args[0] == query
        for item in call.kwargs["batch"]
    ]


def _functions_by_name(transaction):
    functions: dict[str, list[dict]] = {}
    for function in _batches(transaction, MERGE_FUNCTIONS_QUERY):
        functions.setdefault(function["qualified_name"], []).append(function)
    return functions


def test_graph_read_starts_from_repository_scoped_files() -> None:
    assert "MATCH (file:File {repo_name: $repo_name})" in GRAPH_QUERY
    assert "Function {repo_name: $repo_name}" in GRAPH_QUERY
    assert "(m {repo_name: $repo_name})" in GRAPH_QUERY
    assert "IN_COMMUNITY" in GRAPH_QUERY
    assert "n_community.name AS n_community_name" in GRAPH_QUERY
    assert "\nMATCH (n)\n" not in GRAPH_QUERY


def test_callers_match_both_names_within_the_repository(live_neo4j: Driver) -> None:
    repo_name = f"test/callers-{uuid4()}"
    other_repo = f"{repo_name}-other"
    with live_neo4j.session() as session:
        try:
            session.run(
                """
                CREATE (caller:Function {repo_name: $repo, name: 'caller',
                                        file_path: 'caller.py'}),
                       (target:Function {repo_name: $repo, name: 'run',
                                        qualified_name: 'Worker.run', file_path: 'worker.py'}),
                       (external:ExternalFunction {repo_name: $repo, name: 'run',
                                                  is_external: true}),
                       (same_name:Function {repo_name: $repo, name: 'prepare',
                                           qualified_name: 'prepare', file_path: 'worker.py'}),
                       (external_caller:Function {repo_name: $repo, name: 'external_caller',
                                                 file_path: 'external.py'}),
                       (other_caller:Function {repo_name: $other_repo, name: 'other_caller'}),
                       (other_target:Function {repo_name: $other_repo, name: 'run',
                                              qualified_name: 'Worker.run'}),
                       (caller)-[:CALLS]->(target),
                       (caller)-[:CALLS]->(same_name),
                       (external_caller)-[:CALLS]->(external),
                       (other_caller)-[:CALLS]->(target),
                       (caller)-[:CALLS]->(other_target),
                       (other_caller)-[:CALLS]->(other_target)
                """,
                repo=repo_name,
                other_repo=other_repo,
            ).consume()

            worker_row = {
                "caller": "caller",
                "file_paths": ["caller.py"],
                "target": "Worker.run",
                "target_file": "worker.py",
                "target_is_external": False,
            }
            expected_rows = {
                "run": [
                    worker_row,
                    {
                        "caller": "external_caller",
                        "file_paths": ["external.py"],
                        "target": "run",
                        "target_file": None,
                        "target_is_external": True,
                    },
                ],
                "Worker.run": [worker_row],
                "prepare": [dict(worker_row, target="prepare")],
            }
            for func_name, rows in expected_rows.items():
                assert session.run(
                    CALLERS_QUERY, repo_name=repo_name, func_name=func_name
                ).data() == rows
        finally:
            session.run(
                "MATCH (n) WHERE n.repo_name IN $repos DETACH DELETE n",
                repos=[repo_name, other_repo],
            ).consume()


def test_function_write_merges_by_entity_id_not_simple_name() -> None:
    assert (
        "MERGE (fn:Function {entity_id: func.entity_id, repo_name: $repo_name})"
        in MERGE_FUNCTIONS_QUERY
    )
    assert "name: func.name" not in MERGE_FUNCTIONS_QUERY
    assert "fn.raw_code = func.raw_code" in MERGE_FUNCTIONS_QUERY
    assert "fn.qualified_name = func.qualified_name" in MERGE_FUNCTIONS_QUERY
    assert "entity_id: call.caller_id" in MERGE_CALLS_QUERY
    assert "entity_id: call.target_id" in MERGE_CALLS_QUERY
    assert "entity_id: call.caller_id" in MERGE_EXTERNAL_CALLS_QUERY


def test_function_batch_has_list_contents_and_short_repr() -> None:
    _, session, transaction = _mock_driver()
    records = [{"entity_id": "sample-function", "embedding": [0.125, 0.25]}]

    asyncio.run(RepositoryGraphWriter(session, REPO).write_functions(records))

    batch = transaction.run.await_args.kwargs["batch"]
    assert isinstance(batch, list)
    assert batch == records
    assert repr(batch) == "<1 records>"


def test_node_code_read_uses_graph_id_and_repository_scope() -> None:
    assert "elementId(function) = $node_id" in NODE_CODE_QUERY
    assert "repo_name: $repo_name" in NODE_CODE_QUERY
    assert "function.raw_code AS code" in NODE_CODE_QUERY


def test_chunk_data_uses_bounded_slices() -> None:
    records = list(range(1029))
    chunks = list(chunk_data(records, DEFAULT_BATCH_SIZE))

    assert [len(chunk) for chunk in chunks] == [512, 512, 5]
    assert [item for chunk in chunks for item in chunk] == records


def test_three_pass_write_receives_repository_scope() -> None:
    driver, session, transaction = _mock_driver()
    parsed_file = _parse(
        "src/example.py",
        "def example():\n    external_call()\n",
    )
    entity_id = parsed_file.functions[0].entity_id

    embed_batch, cluster_graph, label_communities = _rebuild(
        driver,
        [parsed_file],
    )

    assert [
        call.args[0]
        for call in session.mock_calls
        if call[0] in {"run", "transaction_run"}
    ] == [
        DELETE_REPOSITORY_QUERY,
        MERGE_REPOSITORY_TOKENS_QUERY,
        MERGE_FILES_QUERY,
        MERGE_FUNCTIONS_QUERY,
        MERGE_EXTERNAL_CALLS_QUERY,
    ]
    session.run.assert_awaited_once_with(DELETE_REPOSITORY_QUERY, repo_name=REPO)
    assert "$repo_name" in DELETE_REPOSITORY_QUERY
    assert transaction.run.await_args_list[1].kwargs["batch"] == [
        {"path": "src/example.py", "symbols": encode_symbols(parsed_file.symbols)}
    ]
    assert transaction.run.await_args_list[2].kwargs["batch"] == [
        {
            "entity_id": entity_id,
            "name": "example",
            "qualified_name": "example",
            "file_path": "src/example.py",
            "language": "python",
            "signature": "()",
            "definition_discriminator": "signature:();occurrence:1",
            "start_line": 1,
            "end_line": 2,
            "start_column": 0,
            "end_column": 19,
            "raw_code": "def example():\n    external_call()",
            "ambiguous_calls": [],
            "embedding": [0.1, 0.2, 0.3],
        }
    ]
    assert transaction.run.await_args_list[3].kwargs["batch"] == [
        {
            "caller_id": entity_id,
            "target_name": "external_call",
            "call_count": 1,
            "file_path": "src/example.py",
        }
    ]
    for call in transaction.run.await_args_list:
        assert call.kwargs["repo_name"] == REPO
        assert "$repo_name" in call.args[0]
    embed_batch.assert_awaited_once_with(
        ["Function: example\nFile: src/example.py"]
    )
    cluster_graph.assert_awaited_once_with(REPO)
    label_communities.assert_awaited_once_with(REPO)


def test_same_named_definitions_remain_separate_functions() -> None:
    driver, _, transaction = _mock_driver()
    parsed_data = [
        _parse(
            "src/a.py",
            "def helper():\n    pass\n\n"
            "def main():\n    helper()\n\n"
            "class Alpha:\n    def run(self):\n        pass\n",
        ),
        _parse(
            "src/b.py",
            "def helper():\n    pass\n\n"
            "class Beta:\n    def run(self):\n        helper()\n",
        ),
    ]

    _rebuild(driver, parsed_data)

    functions = _functions_by_name(transaction)
    persisted = _batches(transaction, MERGE_FUNCTIONS_QUERY)
    assert len({function["entity_id"] for function in persisted}) == 5
    assert [function["file_path"] for function in functions["helper"]] == [
        "src/a.py",
        "src/b.py",
    ]
    assert {function["name"] for function in persisted} == {
        "helper",
        "main",
        "run",
    }
    assert set(functions) == {"helper", "main", "Alpha.run", "Beta.run"}

    a_helper, b_helper = functions["helper"]
    calls = _batches(transaction, MERGE_CALLS_QUERY)
    assert sorted(
        (call["caller_id"], call["target_id"], call["resolution"])
        for call in calls
    ) == sorted(
        [
            (functions["main"][0]["entity_id"], a_helper["entity_id"], "lexical_scope"),
            (functions["Beta.run"][0]["entity_id"], b_helper["entity_id"], "lexical_scope"),
        ]
    )


def test_call_resolution_needs_scope_or_import_not_just_a_name() -> None:
    driver, _, transaction = _mock_driver()
    parsed_data = [
        _parse(
            "src/service.py",
            "from src.utils import util\n\n"
            "if util:\n"
            "    def either():\n"
            "        pass\n"
            "else:\n"
            "    def either():\n"
            "        return 1\n\n"
            "class Service:\n"
            "    def validate(self):\n"
            "        self.check()\n"
            "        self.check()\n"
            "        util()\n"
            "        shared()\n"
            "        either()\n"
            "    def check(self):\n"
            "        pass\n",
        ),
        _parse("src/utils.py", "def util():\n    pass\n"),
        _parse("src/one.py", "def shared():\n    pass\n"),
    ]

    _rebuild(driver, parsed_data)

    functions = _functions_by_name(transaction)
    validate = functions["Service.validate"][0]
    calls = {
        call["target_id"]: call
        for call in _batches(transaction, MERGE_CALLS_QUERY)
    }
    check_call = calls[functions["Service.check"][0]["entity_id"]]
    util_call = calls[functions["util"][0]["entity_id"]]
    assert (check_call["resolution"], check_call["call_count"]) == (
        "lexical_scope",
        2,
    )
    assert util_call["resolution"] == "import"
    assert all(
        call["target_id"] not in {f["entity_id"] for f in functions["shared"]}
        for call in calls.values()
    )
    assert validate["ambiguous_calls"] == ["either"]
    # src/one.py defines the only shared(), but service.py never imports it.
    external = _batches(transaction, MERGE_EXTERNAL_CALLS_QUERY)
    assert [call["target_name"] for call in external] == ["shared"]


def test_typescript_declaration_only_overloads_are_not_persisted() -> None:
    driver, _, transaction = _mock_driver()
    parsed_file = _parse(
        "src/format.ts",
        "function format(value: string): string;\n"
        "function format(value: number): string;\n"
        "function format(value: any): string { return String(value); }\n",
    )
    assert len(parsed_file.functions) == 1

    _rebuild(driver, [parsed_file])

    persisted = _batches(transaction, MERGE_FUNCTIONS_QUERY)
    assert [function["signature"] for function in persisted] == ["(value: any)"]


def test_writer_persists_entity_ids_from_the_cg002a_utility() -> None:
    driver, _, transaction = _mock_driver()
    parsed_file = _parse("src/example.py", "def example():\n    pass\n")

    _rebuild(driver, [parsed_file])

    assert _batches(transaction, MERGE_FUNCTIONS_QUERY)[0]["entity_id"] == (
        generate_function_entity_id(
            REPO,
            "src/example.py",
            "python",
            "example",
            "signature:();occurrence:1",
        )
    )


def test_entity_id_scoped_to_another_repository_is_rejected() -> None:
    driver, session, _ = _mock_driver()
    parsed_file = _parse(
        "src/example.py",
        "def example():\n    pass\n",
        repository="someone/else",
    )

    with pytest.raises(ValueError, match="identified for repository"):
        _rebuild(driver, [parsed_file])
    session.run.assert_not_awaited()
    session.execute_write.assert_not_awaited()


def test_large_repository_uses_one_transaction_per_micro_batch() -> None:
    driver, session, transaction = _mock_driver()
    parsed_data = [
        _identified_file(
            f"src/file_{index}.py",
            (f"function_{index}",),
            repository="owner/large-repository",
        )
        for index in range(1029)
    ]

    embed_batch, cluster_graph, label_communities = _rebuild(
        driver,
        parsed_data,
        repo_name="owner/large-repository",
    )

    session.run.assert_awaited_once_with(
        DELETE_REPOSITORY_QUERY, repo_name="owner/large-repository"
    )
    # One token baseline, three file chunks, three function chunks, no calls.
    assert session.execute_write.await_count == 7
    batch_calls = [
        call
        for call in transaction.run.await_args_list
        if "batch" in call.kwargs
    ]
    assert [len(call.kwargs["batch"]) for call in batch_calls] == [
        512,
        512,
        5,
        512,
        512,
        5,
    ]
    # Embedding requests are batched separately (up to 512 distinct inputs).
    assert [
        len(call.args[0]) for call in embed_batch.await_args_list
    ] == [512, 512, 5]
    cluster_graph.assert_awaited_once_with("owner/large-repository")
    label_communities.assert_awaited_once_with("owner/large-repository")


def test_functions_sharing_one_embedding_input_still_write_in_bounded_batches() -> None:
    driver, _, transaction = _mock_driver()
    count = DEFAULT_BATCH_SIZE + 88
    parsed_file = _parse("src/example.py", "def same():\n    pass\n" * count)

    embed_batch, _, _ = _rebuild(driver, [parsed_file])

    assert [len(call.args[0]) for call in embed_batch.await_args_list] == [1]
    batches = [
        call.kwargs["batch"]
        for call in transaction.run.await_args_list
        if call.args[0] == MERGE_FUNCTIONS_QUERY
    ]
    assert [len(batch) for batch in batches] == [DEFAULT_BATCH_SIZE, 88]
    assert [
        function["entity_id"] for batch in batches for function in batch
    ] == [function.entity_id for function in parsed_file.functions]


def test_incremental_write_replaces_only_affected_files() -> None:
    other_file = _parse("src/other.py", "def shared():\n    pass\n")
    (shared,) = other_file.functions
    existing_id = shared.entity_id
    driver, session, transaction = _mock_driver(
        [
            {
                "entity_id": existing_id,
                "file_path": "src/other.py",
                "start_line": shared.start_line,
                "start_column": shared.start_column,
            }
        ],
        [{"path": "src/other.py", "symbols": encode_symbols(other_file.symbols)}],
    )
    parsed_file = _parse(
        "src/a.py", "from src.other import shared\ndef caller():\n    shared()\n"
    )
    caller_id = parsed_file.functions[0].entity_id

    _apply_changes(
        driver,
        [parsed_file],
        deleted_file_paths=["src/gone.py", "src/a.py"],
    )

    assert session.run.await_args_list == [
        expected_call(query, repo_name=REPO, paths=["src/a.py", "src/gone.py"])
        for query in (FETCH_EXISTING_DEFINITIONS_QUERY, FETCH_FILE_SYMBOLS_QUERY)
    ]
    runs = transaction.run.await_args_list
    assert [call.args[0] for call in runs] == [
        DELETE_FILES_QUERY,
        DELETE_STALE_FUNCTIONS_QUERY,
        DELETE_OUTGOING_CALLS_QUERY,
        MERGE_FILES_QUERY,
        MERGE_FUNCTIONS_QUERY,
        MERGE_CALLS_QUERY,
        DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    ]
    assert runs[0].kwargs["paths"] == ["src/gone.py"]
    assert runs[1].kwargs["paths"] == ["src/a.py", "src/gone.py"]
    assert runs[1].kwargs["entity_ids"] == [caller_id]
    assert runs[2].kwargs["paths"] == ["src/a.py"]
    assert runs[5].kwargs["batch"] == [
        {
            "caller_id": caller_id,
            "target_id": existing_id,
            "resolution": "import",
            "call_count": 1,
            "file_path": "src/a.py",
        }
    ]


@pytest.mark.parametrize("stored", [None, "{not json", "[]"])
def test_unreadable_stored_symbols_are_skipped(
    stored: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    driver, _, transaction = _mock_driver([], [{"path": "src/other.py", "symbols": stored}])
    changed = _parse("src/a.py", "from src.other import shared\ndef caller():\n    shared()\n")

    _apply_changes(driver, [changed], deleted_file_paths=[])

    queries = [call.args[0] for call in transaction.run.await_args_list]
    assert MERGE_EXTERNAL_CALLS_QUERY in queries and MERGE_CALLS_QUERY not in queries
    assert "1 of 1 stored files" in caplog.text


def test_incremental_cleanup_queries_stay_repository_scoped() -> None:
    for query in (
        FETCH_EXISTING_DEFINITIONS_QUERY,
        FETCH_FILE_SYMBOLS_QUERY,
        DELETE_FILES_QUERY,
        DELETE_STALE_FUNCTIONS_QUERY,
        DELETE_OUTGOING_CALLS_QUERY,
        DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    ):
        assert "{repo_name: $repo_name}" in query
    assert "fn.entity_id IS NULL" in DELETE_STALE_FUNCTIONS_QUERY


def test_external_targets_are_not_function_definitions() -> None:
    assert (
        "MERGE (target:ExternalFunction {name: call.target_name, "
        "repo_name: $repo_name})"
    ) in MERGE_EXTERNAL_CALLS_QUERY
    assert "target:Function" not in MERGE_EXTERNAL_CALLS_QUERY
    assert "target.is_external = true" in MERGE_EXTERNAL_CALLS_QUERY


def test_repository_replacement_includes_community_and_external_nodes() -> None:
    assert "node:Community" in DELETE_REPOSITORY_QUERY
    assert "node:Repository" in DELETE_REPOSITORY_QUERY
    assert "node:ExternalFunction" in DELETE_REPOSITORY_QUERY


def test_full_ingestion_stores_repository_token_baseline() -> None:
    driver, _, transaction = _mock_driver()
    parsed_data = [
        _identified_file("src/example.py", repository="owner/repository"),
        _identified_file("src/helper.py", repository="owner/repository"),
    ]

    _rebuild(
        driver,
        parsed_data,
        repo_name="owner/repository",
        total_repo_tokens=50,
    )

    metadata_call = next(
        call
        for call in transaction.run.await_args_list
        if call.args[0] == MERGE_REPOSITORY_TOKENS_QUERY
    )
    assert metadata_call.kwargs == {
        "repo_name": "owner/repository",
        "total_tokens": 50,
        "tokenizer_model": "gpt-4o",
    }
    assert "MERGE (repository)-[:CONTAINS]->(f)" in MERGE_FILES_QUERY


def test_repository_token_baseline_read_is_scoped() -> None:
    result = MagicMock()
    result.single = AsyncMock(return_value={"total_tokens": 12_345})
    session = MagicMock()
    session.run = AsyncMock(return_value=result)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context

    with patch("app.agent.code_queries.get_neo4j_driver", return_value=driver):
        total = asyncio.run(
            fetch_repository_total_tokens("owner/repository")
        )

    assert total == 12_345
    session.run.assert_awaited_once_with(
        REPOSITORY_TOKEN_QUERY,
        repo_name="owner/repository",
    )


def test_incremental_write_keeps_repository_token_baseline() -> None:
    driver, _, transaction = _mock_driver()
    parsed_file = _parse("src/a.py", "def a():\n    pass\n")

    _apply_changes(driver, [parsed_file])

    assert MERGE_REPOSITORY_TOKENS_QUERY not in [
        call.args[0] for call in transaction.run.await_args_list
    ]


def _progress_values(driver, parsed_data, **kwargs) -> list[int]:
    async def collect() -> list[int]:
        return [
            update.progress
            async for update in rebuild_repository_graph_with_progress(
                parsed_data, REPO, total_repo_tokens=50, **kwargs
            )
        ]

    with (
        patch("app.graph.writer.get_neo4j_driver", return_value=driver),
        patch(
            "app.ingestion.graph_ingestion.generate_embeddings",
            side_effect=_fake_embeddings,
        ),
        patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
        patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
    ):
        return asyncio.run(collect())


def test_database_progress_fills_its_stages_on_the_ingestion_scale() -> None:
    driver, _, _ = _mock_driver()
    parsed_data = [
        _parse(
            "src/app.py",
            "def first():\n    second()\n    remote()\n\n"
            "def second():\n    pass\n",
        )
    ]

    progress = _progress_values(driver, parsed_data, batch_size=1)

    assert progress == [86, 90, 91, 93, 94, 95, 96, 97, 98, 99]
    assert progress[0] > ingestion_progress.DATABASE_STARTED
    assert progress[-1] < ingestion_progress.COMPLETE


def test_database_progress_skips_empty_passes_without_dividing_by_zero() -> None:
    driver, _, _ = _mock_driver()

    progress = _progress_values(driver, [_identified_file("src/empty.py")])

    assert progress == [86, 90, 94, 97, 98, 99]


def test_ingestion_progress_stages_are_ordered() -> None:
    stage_bounds = [
        ingestion_progress.DOWNLOAD_STARTED,
        ingestion_progress.DOWNLOADED,
        ingestion_progress.PARSING.start,
        ingestion_progress.PARSING.end,
        ingestion_progress.DATABASE_STARTED,
        ingestion_progress.FILES_STARTED,
        ingestion_progress.FUNCTIONS.start,
        ingestion_progress.FUNCTIONS.end,
        ingestion_progress.DEPENDENCIES.start,
        ingestion_progress.DEPENDENCIES.end,
        ingestion_progress.COMMUNITY_DETECTION_STARTED,
        ingestion_progress.COMMUNITY_LABELING_STARTED,
        ingestion_progress.COMMITTING,
        ingestion_progress.COMPLETE,
    ]

    assert stage_bounds == sorted(stage_bounds)
    assert stage_bounds[-1] == 100
    assert ingestion_progress.PARSING.at(1, 3) == 40
    assert ingestion_progress.PARSING.at(0, 0) == ingestion_progress.PARSING.end
