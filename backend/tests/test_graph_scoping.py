"""Unit coverage for repository-scoped, micro-batched Neo4j writes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from unittest.mock import call as expected_call
from uuid import uuid4

import pytest
from neo4j import AsyncGraphDatabase, Driver

from app.agent.code_queries import CALLERS_QUERY
from app.config import settings
from app.graph.queries import FILE_SOURCE_QUERY, GRAPH_QUERY, NODE_CODE_QUERY
from app.graph.writer import (
    CLEAR_EMBEDDINGS_QUERY,
    DEFAULT_BATCH_SIZE,
    DELETE_FILES_QUERY,
    DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    DELETE_OUTGOING_CALLS_QUERY,
    DELETE_REPOSITORY_QUERY,
    DELETE_STALE_FUNCTIONS_QUERY,
    DELETE_STALE_VARIABLES_QUERY,
    FETCH_CLUSTERED_STRUCTURE_QUERY,
    FETCH_EXISTING_DEFINITIONS_QUERY,
    FETCH_FILE_PATHS_QUERY,
    FETCH_FILE_SYMBOLS_QUERY,
    HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY,
    INVALIDATE_COMMUNITIES_QUERY,
    MERGE_CALLS_QUERY,
    MERGE_EXTERNAL_CALLS_QUERY,
    MERGE_FILES_QUERY,
    MERGE_FUNCTIONS_QUERY,
    MERGE_REPOSITORY_TOKENS_QUERY,
    MERGE_VARIABLES_QUERY,
    SET_COMMUNITIES_CURRENT_QUERY,
    STORE_SYMBOL_CHECKS_QUERY,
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
from app.parsing.symbols.records import STORED_FORMAT, encode_symbols


REPO = "owner/repository-a"


def _mock_driver(
    existing_definitions=(),
    existing_files=(),
    *,
    communities_current=None,
    clustered_functions=(),
    has_functions_without_embedding=False,
):
    transaction = MagicMock()
    write_result = MagicMock(consume=AsyncMock())

    async def write(query, **parameters):
        nonlocal communities_current
        if query == INVALIDATE_COMMUNITIES_QUERY:
            was_current = communities_current is True
            communities_current = False
            return MagicMock(single=AsyncMock(return_value={"was_current": was_current}))
        if query == SET_COMMUNITIES_CURRENT_QUERY:
            communities_current = parameters["current"]
        return write_result

    transaction.run = AsyncMock(side_effect=write)
    session = MagicMock()

    async def execute_write(callback):
        return await callback(transaction)

    session.execute_write = AsyncMock(side_effect=execute_write)
    session.attach_mock(transaction.run, "transaction_run")

    async def run(query, *, repo_name, paths=(), symbols_format=None):
        if query in (DELETE_REPOSITORY_QUERY, CLEAR_EMBEDDINGS_QUERY):
            return MagicMock(consume=AsyncMock())
        assert repo_name == REPO
        if query == HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY:
            rows = [{"found": has_functions_without_embedding}]
        elif query == FETCH_EXISTING_DEFINITIONS_QUERY:
            rows = [row for row in existing_definitions if row["file_path"] in paths]
        elif query == FETCH_FILE_PATHS_QUERY:
            rows = []
            for file in existing_files:
                if file["path"] in paths:
                    continue
                checked = file.get("symbols_checked_format", STORED_FORMAT)
                rows.append({
                    "path": file["path"],
                    "readable": checked == symbols_format and file["symbols"] is not None,
                    "unchecked_symbols": file["symbols"] if checked is None else None,
                })
        elif query == FETCH_FILE_SYMBOLS_QUERY:
            rows = [file for file in existing_files if file["path"] in paths]
        else:
            assert query == FETCH_CLUSTERED_STRUCTURE_QUERY
            rows = [row for row in clustered_functions if row["file_path"] in paths]
        return MagicMock(data=AsyncMock(return_value=rows))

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
        source_text="",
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


def _run_ingestion(driver, ingestion, *, label_side_effect=None):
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
            new=AsyncMock(side_effect=label_side_effect),
        ) as label_communities,
    ):
        asyncio.run(ingestion)
    return embed_batch, cluster_graph, label_communities


def _rebuild(driver, files, repo_name=REPO, total_repo_tokens=50):
    return _run_ingestion(
        driver,
        rebuild_repository_graph(files, repo_name, total_repo_tokens),
    )


def _apply_changes(driver, changed_files, deleted_file_paths=(), *, label_side_effect=None):
    return _run_ingestion(
        driver,
        apply_repository_changes(changed_files, REPO, list(deleted_file_paths)),
        label_side_effect=label_side_effect,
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
                       (undefined:ExternalFunction {repo_name: $repo, name: 'fetch',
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
                       (external_caller)-[:CALLS]->(undefined),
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
                # Callers of the external "run" are only possible callers.
                "run": [worker_row],
                "fetch": [
                    {
                        "caller": "external_caller",
                        "file_paths": ["external.py"],
                        "target": "fetch",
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
    assert "elementId(definition) = $node_id" in NODE_CODE_QUERY
    assert "repo_name: $repo_name" in NODE_CODE_QUERY
    assert "definition.raw_code AS code" in NODE_CODE_QUERY


def test_file_source_is_stored_and_read_within_one_repository() -> None:
    assert "f.source_text = file.source_text" in MERGE_FILES_QUERY
    assert "MATCH (file:File {repo_name: $repo_name})" in FILE_SOURCE_QUERY
    assert "elementId(file) = $node_id" in FILE_SOURCE_QUERY


def test_chunk_data_uses_bounded_slices() -> None:
    records = list(range(1029))
    chunks = list(chunk_data(records, DEFAULT_BATCH_SIZE))

    assert [len(chunk) for chunk in chunks] == [512, 512, 5]
    assert [item for chunk in chunks for item in chunk] == records


def test_three_pass_write_receives_repository_scope(paid_api: None) -> None:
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
        SET_COMMUNITIES_CURRENT_QUERY,
        DELETE_REPOSITORY_QUERY,
        MERGE_REPOSITORY_TOKENS_QUERY,
        MERGE_FILES_QUERY,
        MERGE_FUNCTIONS_QUERY,
        MERGE_EXTERNAL_CALLS_QUERY,
        SET_COMMUNITIES_CURRENT_QUERY,
    ]
    session.run.assert_awaited_once_with(DELETE_REPOSITORY_QUERY, repo_name=REPO)
    assert "$repo_name" in DELETE_REPOSITORY_QUERY
    assert _batches(transaction, MERGE_FILES_QUERY) == [
        {
            "path": "src/example.py",
            "source_text": "def example():\n    external_call()\n",
            "symbols": encode_symbols(parsed_file.symbols),
            "symbols_checked_format": STORED_FORMAT,
        }
    ]
    assert _batches(transaction, MERGE_FUNCTIONS_QUERY) == [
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
    assert _batches(transaction, MERGE_EXTERNAL_CALLS_QUERY) == [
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


def test_large_repository_uses_one_transaction_per_micro_batch(paid_api: None) -> None:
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
    # Two community flag writes, one token baseline, three file chunks, three
    # function chunks, no calls. The delete commits its own batches.
    assert session.execute_write.await_count == 9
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


def test_functions_sharing_one_embedding_input_still_write_in_bounded_batches(
    paid_api: None,
) -> None:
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
        expected_call(CLEAR_EMBEDDINGS_QUERY, repo_name=REPO),
        expected_call(
            FETCH_FILE_PATHS_QUERY,
            repo_name=REPO,
            paths=["src/a.py", "src/gone.py"],
            symbols_format=STORED_FORMAT,
        ),
        expected_call(FETCH_FILE_SYMBOLS_QUERY, repo_name=REPO, paths=["src/other.py"]),
        expected_call(FETCH_EXISTING_DEFINITIONS_QUERY, repo_name=REPO, paths=["src/other.py"]),
    ]
    runs = transaction.run.await_args_list
    assert [call.args[0] for call in runs] == [
        INVALIDATE_COMMUNITIES_QUERY,
        DELETE_FILES_QUERY,
        DELETE_STALE_FUNCTIONS_QUERY,
        DELETE_STALE_VARIABLES_QUERY,
        DELETE_OUTGOING_CALLS_QUERY,
        MERGE_FILES_QUERY,
        MERGE_FUNCTIONS_QUERY,
        MERGE_CALLS_QUERY,
        DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
        SET_COMMUNITIES_CURRENT_QUERY,
    ]
    assert runs[1].kwargs["paths"] == ["src/gone.py"]
    assert runs[2].kwargs["paths"] == ["src/a.py", "src/gone.py"]
    assert runs[2].kwargs["entity_ids"] == [caller_id]
    assert runs[3].kwargs["paths"] == ["src/a.py", "src/gone.py"]
    assert runs[4].kwargs["paths"] == ["src/a.py"]
    assert all(call.kwargs["repo_name"] == REPO for call in runs)
    assert [
        (file["path"], file["source_text"]) for file in _batches(transaction, MERGE_FILES_QUERY)
    ] == [("src/a.py", "from src.other import shared\ndef caller():\n    shared()\n")]
    assert _batches(transaction, MERGE_CALLS_QUERY) == [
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
    driver, _, transaction = _mock_driver(
        existing_files=[{
            "path": "src/other.py", "symbols": stored, "symbols_checked_format": None,
        }],
    )
    changed = _parse("src/a.py", "from src.other import shared\ndef caller():\n    shared()\n")

    _apply_changes(driver, [changed], deleted_file_paths=[])

    queries = [call.args[0] for call in transaction.run.await_args_list]
    assert MERGE_EXTERNAL_CALLS_QUERY in queries and MERGE_CALLS_QUERY not in queries
    assert "1 stored files" in caplog.text


def _stored_file_records(*files: IdentifiedFile):
    return [{"path": file.file_path, "symbols": encode_symbols(file.symbols)} for file in files]


def _stored_definitions(*files: IdentifiedFile):
    return [
        {
            "entity_id": function.entity_id,
            "file_path": file.file_path,
            "start_line": function.start_line,
            "start_column": function.start_column,
        }
        for file in files
        for function in file.functions
    ]


@pytest.mark.parametrize("others_lack_embeddings", [False, True])
def test_a_paid_update_never_leaves_some_functions_without_embeddings(
    paid_api: None, others_lack_embeddings: bool
) -> None:
    driver, session, transaction = _mock_driver(
        has_functions_without_embedding=others_lack_embeddings
    )

    embed, _, _ = _apply_changes(driver, [_parse("a.py", "def f(): pass\n")])

    session.run.assert_any_await(
        HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY, repo_name=REPO, paths=["a.py"]
    )
    cleared = expected_call(CLEAR_EMBEDDINGS_QUERY, repo_name=REPO)
    (written,) = _batches(transaction, MERGE_FUNCTIONS_QUERY)
    assert (cleared in session.run.await_args_list) is others_lack_embeddings
    assert ("embedding" not in written) is others_lack_embeddings
    assert embed.await_count == (0 if others_lack_embeddings else 1)


def test_incremental_calls_load_transitive_dependencies_only() -> None:
    entry = _parse("pkg/__init__.py", "from .impl import run\n")
    target = _parse("pkg/impl.py", "def run(): pass\n")
    unused = _parse("unused.py", "def unused(): pass\n")
    caller = _parse("app.py", "from pkg import run\ndef caller():\n    run()\n")
    driver, session, transaction = _mock_driver(
        _stored_definitions(target, unused), _stored_file_records(entry, target, unused)
    )

    _apply_changes(driver, [caller])

    assert session.run.await_args_list[2:] == [
        expected_call(query, repo_name=REPO, paths=[file.file_path])
        for file in (entry, target)
        for query in (FETCH_FILE_SYMBOLS_QUERY, FETCH_EXISTING_DEFINITIONS_QUERY)
    ]
    assert [call["target_id"] for call in _batches(transaction, MERGE_CALLS_QUERY)] == [
        target.functions[0].entity_id
    ]


def test_unchecked_symbols_do_not_make_a_valid_import_ambiguous() -> None:
    target = _parse("dep.ts", "export function run() {}")
    caller = _parse("app.ts", "import {run} from './dep'; function caller() { run(); }")
    driver, session, transaction = _mock_driver(
        _stored_definitions(target),
        [
            {"path": "dep.js", "symbols": "[2,broken", "symbols_checked_format": None},
            {**_stored_file_records(target)[0], "symbols_checked_format": None},
        ],
    )

    _apply_changes(driver, [caller])

    assert _batches(transaction, STORE_SYMBOL_CHECKS_QUERY) == [
        {"path": "dep.js", "format": -STORED_FORMAT},
        {"path": "dep.ts", "format": STORED_FORMAT},
    ]
    assert [call["target_id"] for call in _batches(transaction, MERGE_CALLS_QUERY)] == [
        target.functions[0].entity_id
    ]
    assert session.run.await_args_list[-1] == expected_call(
        FETCH_EXISTING_DEFINITIONS_QUERY, repo_name=REPO, paths=["dep.ts"]
    )


@pytest.mark.parametrize(
    ("path", "source", "target_path", "target_source"),
    [
        ("caller.go", "package p\nfunc caller() { work() }", "target.GO", "package p\nfunc work() {}"),
        (
            "Caller.java", "package p; class Caller extends Helper { void caller() { work(); } }",
            "Helper.JAVA", "package p; class Helper { void work() {} }",
        ),
    ],
)
def test_incremental_resolution_loads_package_language_files(
    path: str, source: str, target_path: str, target_source: str
) -> None:
    caller = _parse(path, source)
    target = _parse(target_path, target_source)
    unused = _parse("unused.py", "def unused(): pass")
    driver, session, transaction = _mock_driver(
        _stored_definitions(target, unused), _stored_file_records(target, unused)
    )

    _apply_changes(driver, [caller])

    assert session.run.await_args_list[2:] == [
        expected_call(query, repo_name=REPO, paths=[target_path])
        for query in (FETCH_FILE_SYMBOLS_QUERY, FETCH_EXISTING_DEFINITIONS_QUERY)
    ]
    assert [call["target_id"] for call in _batches(transaction, MERGE_CALLS_QUERY)] == [
        target.functions[0].entity_id
    ]


def _clustered_functions(file: IdentifiedFile, **targets_by_name):
    return [
        {
            "entity_id": function.entity_id,
            "qualified_name": function.qualified_name,
            "file_path": file.file_path,
            "targets": targets_by_name.get(function.name, []),
        }
        for function in file.functions
    ]


def _community_flag_writes(transaction) -> list[bool]:
    return [
        call.kwargs.get("current", False) for call in transaction.run.await_args_list
        if call.args[0] in (INVALIDATE_COMMUNITIES_QUERY, SET_COMMUNITIES_CURRENT_QUERY)
    ]


@pytest.mark.parametrize(("extra_line", "call_count"), [("    # comment\n", 1), ("    remote()\n", 2)])
def test_unchanged_call_targets_skip_communities_and_write_updated_records(
    extra_line: str, call_count: int
) -> None:
    before = _parse("app.py", "def caller():\n    remote()\n")
    after = _parse("app.py", f"# header\ndef caller():\n    remote()\n{extra_line}    pass\n")
    driver, session, transaction = _mock_driver(
        communities_current=True,
        clustered_functions=_clustered_functions(before, caller=[[False, "remote"]]),
    )

    _, cluster, label = _apply_changes(driver, [after])

    cluster.assert_not_awaited()
    label.assert_not_awaited()
    assert session.run.await_args_list[-1] == expected_call(
        FETCH_CLUSTERED_STRUCTURE_QUERY, repo_name=REPO, paths=["app.py"]
    )
    assert _community_flag_writes(transaction) == [False, True]
    (written_file,) = _batches(transaction, MERGE_FILES_QUERY)
    assert written_file["symbols"] == encode_symbols(after.symbols)
    assert written_file["symbols"] != encode_symbols(before.symbols)
    assert written_file["source_text"] == after.source_text
    (written_function,) = _batches(transaction, MERGE_FUNCTIONS_QUERY)
    assert written_function["entity_id"] == before.functions[0].entity_id
    assert written_function["raw_code"] == after.functions[0].raw_code
    assert (written_function["start_line"], written_function["end_line"]) == (2, 5)
    (written_call,) = _batches(transaction, MERGE_EXTERNAL_CALLS_QUERY)
    assert written_call["call_count"] == call_count


@pytest.mark.parametrize(
    "source",
    [
        "def caller():\n    remote()\n    extra()\ndef sibling(): pass\n",
        "def caller():\n    remote()\n",
        "def renamed():\n    remote()\ndef sibling(): pass\n",
        "def caller():\n    other()\ndef sibling(): pass\n",
        None,
    ],
    ids=["added-call", "removed-function", "renamed-function", "changed-target", "deleted-file"],
)
def test_changed_structure_rebuilds_communities(source: str | None) -> None:
    before = _parse("app.py", "def caller():\n    remote()\ndef sibling(): pass\n")
    driver, _, transaction = _mock_driver(
        communities_current=True,
        clustered_functions=_clustered_functions(before, caller=[[False, "remote"]]),
    )
    changed, deleted = ([], ["app.py"]) if source is None else ([_parse("app.py", source)], [])

    _, cluster, label = _apply_changes(driver, changed, deleted_file_paths=deleted)

    cluster.assert_awaited_once_with(REPO)
    label.assert_awaited_once_with(REPO)
    assert _community_flag_writes(transaction) == [False, True]
    assert transaction.run.await_args_list[0] == expected_call(
        INVALIDATE_COMMUNITIES_QUERY, repo_name=REPO
    )


@pytest.mark.parametrize("current", [False, None], ids=["false", "missing"])
def test_outdated_communities_require_a_full_pass(current: bool | None) -> None:
    file = _parse("app.py", "def caller(): pass\n")
    driver, session, transaction = _mock_driver(
        communities_current=current, clustered_functions=_clustered_functions(file)
    )

    _, cluster, label = _apply_changes(driver, [file])

    cluster.assert_awaited_once_with(REPO)
    label.assert_awaited_once_with(REPO)
    assert _community_flag_writes(transaction) == [False, True]
    assert expected_call(
        FETCH_CLUSTERED_STRUCTURE_QUERY, repo_name=REPO, paths=["app.py"]
    ) not in session.run.await_args_list


@pytest.mark.parametrize("cancel", [False, True], ids=["labeling-error", "canceled-labeling"])
def test_failed_labeling_leaves_communities_outdated_for_retry(cancel: bool) -> None:
    before = _parse("app.py", "def caller(): pass\n")
    after = _parse("app.py", "def caller():\n    remote()\n")
    clustered = _clustered_functions(before)
    driver, _, transaction = _mock_driver(communities_current=True, clustered_functions=clustered)

    async def fail_labeling(repo_name: str) -> None:
        assert repo_name == REPO
        assert _community_flag_writes(transaction) == [False]
        clustered[:] = _clustered_functions(after, caller=[[False, "remote"]])
        if cancel:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        raise RuntimeError("labeling failed")

    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        _apply_changes(driver, [after], label_side_effect=fail_labeling)

    assert _community_flag_writes(transaction) == [False]
    _, cluster, label = _apply_changes(driver, [after])

    cluster.assert_awaited_once_with(REPO)
    label.assert_awaited_once_with(REPO)
    assert _community_flag_writes(transaction) == [False, False, True]


def test_failed_call_rewrite_invalidates_communities_even_on_the_skip_path() -> None:
    file = _parse("app.py", "def caller():\n    remote()\n")
    driver, _, transaction = _mock_driver(
        communities_current=True,
        clustered_functions=_clustered_functions(file, caller=[[False, "remote"]]),
    )
    write = transaction.run.side_effect

    async def fail_call_write(query, **parameters):
        if query == MERGE_EXTERNAL_CALLS_QUERY:
            raise RuntimeError("call write failed")
        return await write(query, **parameters)

    transaction.run.side_effect = fail_call_write
    with pytest.raises(RuntimeError, match="call write failed"):
        _apply_changes(driver, [file])

    assert _community_flag_writes(transaction) == [False]
    transaction.run.side_effect = write
    _, cluster, label = _apply_changes(driver, [file])

    cluster.assert_awaited_once_with(REPO)
    label.assert_awaited_once_with(REPO)
    assert _community_flag_writes(transaction) == [False, False, True]


def test_variable_edit_skips_communities_and_replaces_variables() -> None:
    functions = "def caller():\n    remote()\n"
    before = _parse("app.py", "OLD = 1\nLIMIT = 1\n" + functions)
    after = _parse("app.py", "LIMIT = 2\nNEW = 3\n" + functions)
    driver, session, transaction = _mock_driver(
        communities_current=True,
        clustered_functions=_clustered_functions(before, caller=[[False, "remote"]]),
    )

    _, cluster, label = _apply_changes(driver, [after])

    cluster.assert_not_awaited()
    label.assert_not_awaited()
    assert _community_flag_writes(transaction) == [False, True]
    assert [v["raw_code"] for v in _batches(transaction, MERGE_VARIABLES_QUERY)] == [
        "LIMIT = 2", "NEW = 3",
    ]
    (stale,) = [
        call.kwargs for call in transaction.run.await_args_list
        if call.args[0] == DELETE_STALE_VARIABLES_QUERY
    ]
    assert stale["paths"] == ["app.py"]
    assert stale["entity_ids"] == [variable.entity_id for variable in after.variables]
    assert before.variables[1].entity_id in stale["entity_ids"]


@pytest.mark.parametrize("query", [DELETE_STALE_VARIABLES_QUERY, MERGE_VARIABLES_QUERY])
def test_failed_variable_write_leaves_communities_outdated(query: str) -> None:
    file = _parse("app.py", "LIMIT = 1\n")
    driver, _, transaction = _mock_driver(communities_current=True)
    write = transaction.run.side_effect

    async def fail_variable_write(run_query, **parameters):
        if run_query == query:
            raise RuntimeError("variable write failed")
        return await write(run_query, **parameters)

    transaction.run.side_effect = fail_variable_write
    with pytest.raises(RuntimeError, match="variable write failed"):
        _apply_changes(driver, [file])

    assert _community_flag_writes(transaction) == [False]


def test_full_rebuild_marks_communities_current_after_labeling() -> None:
    driver, _, transaction = _mock_driver(communities_current=True)
    file = _parse("app.py", "def caller(): pass\n")

    async def label(repo_name: str) -> None:
        assert repo_name == REPO
        assert _community_flag_writes(transaction) == [False]

    _run_ingestion(
        driver, rebuild_repository_graph([file], REPO, 50), label_side_effect=label,
    )

    assert transaction.run.await_args_list[-1] == expected_call(
        SET_COMMUNITIES_CURRENT_QUERY, repo_name=REPO, current=True
    )


def test_repository_reuses_communities_for_a_constant_edit_in_neo4j(live_neo4j) -> None:
    repo_name = f"integration/community-skip-{uuid4().hex}"
    source = "from helper import work\ndef caller():\n    work()\n    remote()\n"
    before = _parse("app.py", "OLD = 1\n" + source, repo_name)
    after = _parse("app.py", "NEW = 2\n" + source, repo_name)
    target = _parse("helper.py", "def work(): pass\n", repo_name)

    async def ingest() -> None:
        async with AsyncGraphDatabase.driver(
            settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD)
        ) as driver:
            with (
                patch("app.graph.writer.get_neo4j_driver", return_value=driver),
                patch("app.ingestion.graph_ingestion.generate_embeddings", side_effect=_fake_embeddings),
                patch("app.ingestion.graph_ingestion.run_leiden_clustering", new_callable=AsyncMock) as cluster,
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new_callable=AsyncMock) as label,
            ):
                await rebuild_repository_graph([before, target], repo_name, 50)
                await apply_repository_changes([after], repo_name, [])
                cluster.assert_awaited_once_with(repo_name)
                label.assert_awaited_once_with(repo_name)

    with live_neo4j.session() as session:
        try:
            asyncio.run(ingest())
            row = session.run(
                "MATCH (r:Repository {repo_name: $repo_name}), "
                "(f:Function {repo_name: $repo_name, name: 'caller'})-[:CALLS]->(target) "
                "RETURN r.communities_current AS current, f.start_line AS line, "
                "collect(target.name) AS callees",
                repo_name=repo_name,
            ).single(strict=True)
            assert row["current"] is True
            assert row["line"] == 3
            assert set(row["callees"]) == {"work", "remote"}
            assert session.run(
                "MATCH (:File {repo_name: $repo_name})-[:DECLARES]->(v:Variable) "
                "RETURN v.raw_code AS code",
                repo_name=repo_name,
            ).value() == ["NEW = 2"]
        finally:
            session.run(DELETE_REPOSITORY_QUERY, repo_name=repo_name).consume()


def test_incremental_cleanup_queries_stay_repository_scoped() -> None:
    for query in (
        CLEAR_EMBEDDINGS_QUERY,
        HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY,
        INVALIDATE_COMMUNITIES_QUERY,
        FETCH_CLUSTERED_STRUCTURE_QUERY,
        FETCH_EXISTING_DEFINITIONS_QUERY,
        FETCH_FILE_PATHS_QUERY,
        FETCH_FILE_SYMBOLS_QUERY,
        DELETE_FILES_QUERY,
        DELETE_STALE_FUNCTIONS_QUERY,
        DELETE_STALE_VARIABLES_QUERY,
        DELETE_OUTGOING_CALLS_QUERY,
        DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
        SET_COMMUNITIES_CURRENT_QUERY,
        STORE_SYMBOL_CHECKS_QUERY,
    ):
        assert "{repo_name: $repo_name" in query
    assert "target.repo_name = $repo_name" in FETCH_CLUSTERED_STRUCTURE_QUERY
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
    assert "node:Variable" in DELETE_REPOSITORY_QUERY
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

    assert progress == [86, 87, 87, 88, 88, 88, 89, 97, 98, 99]
    assert progress[0] > ingestion_progress.DATABASE_STARTED
    assert progress[-1] < ingestion_progress.COMPLETE


def test_database_progress_skips_empty_passes_without_dividing_by_zero() -> None:
    driver, _, _ = _mock_driver()

    progress = _progress_values(driver, [_identified_file("src/empty.py")])

    assert progress == [86, 87, 88, 97, 98, 99]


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
        ingestion_progress.LOCAL_EMBEDDING.start,
        ingestion_progress.LOCAL_EMBEDDING.end,
        ingestion_progress.COMMUNITY_DETECTION_STARTED,
        ingestion_progress.COMMUNITY_LABELING_STARTED,
        ingestion_progress.COMMITTING,
        ingestion_progress.COMPLETE,
    ]

    assert stage_bounds == sorted(stage_bounds)
    assert stage_bounds[-1] == 100
    assert ingestion_progress.PARSING.at(1, 3) == 40
    assert ingestion_progress.PARSING.at(0, 0) == ingestion_progress.PARSING.end


def test_variables_are_batched_without_embeddings_and_identified_by_scope(paid_api: None) -> None:
    driver, _, transaction = _mock_driver()
    source = "value = 1\nvalue = 2\nclass C:\n    value = 3\n"
    parsed = _parse("config.py", source)
    other = _parse("config.py", source, repository="another/repo")
    async def rebuild():
        async for _ in rebuild_repository_graph_with_progress(
            [parsed], REPO, total_repo_tokens=20, batch_size=2
        ):
            pass

    embed, _, _ = _run_ingestion(driver, rebuild())
    embed.assert_not_awaited()
    runs = [
        call.kwargs for call in transaction.run.await_args_list
        if call.args[0] == MERGE_VARIABLES_QUERY
    ]
    assert [len(run["batch"]) for run in runs] == [2, 1]
    assert repr(runs[0]["batch"]) == "<2 records>"
    assert all(run["repo_name"] == REPO for run in runs)
    records = _batches(transaction, MERGE_VARIABLES_QUERY)
    assert [v["qualified_name"] for v in records] == ["value", "value", "C.value"]
    assert all("embedding" not in v for v in records)
    ids = {v["entity_id"] for v in records}
    assert len(ids) == 3
    assert ids.isdisjoint(v.entity_id for v in other.variables)
