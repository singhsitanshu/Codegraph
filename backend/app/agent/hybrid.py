"""One search over names, exact text and meaning that returns source code.

A batch of queries is looked up together. Exact names and literal matches are
ranked jointly. Queries those leave open are matched by their words together with
local embeddings, or by paid embeddings when those are enabled, and the best
matches are opened within a budget: small definitions whole, large ones as
excerpts around what matched. Everything else is named by location only, so the
model can choose what to read next.

All source goes through ``SourceReading``, which charges it to the question,
cites it and leaves out what was already shown.
"""

from collections import Counter
from collections.abc import Iterable
from contextvars import ContextVar

from app.agent.search_candidates import (
    NAME_IN_PHRASE,
    SIMILAR,
    SIMILAR_TO_NAME,
    STRONG,
    Plan,
    Search,
    choose,
    find_candidates,
    is_test_path,
    rank_by_calls,
)
from app.agent.search_result import Result, within
from app.agent.search_sources import Sources, load_sources
from app.agent.search_text import parse_queries, words
from app.agent.source_reading import SourceReading
from app.config import settings
from app.embeddings import local
from app.embeddings.generation import generate_embeddings


graph_ranking: ContextVar[bool] = ContextVar("graph_ranking", default=True)
"""Whether CALLS edges affect ranking and are offered as related definitions.

Benchmarks turn this off, for the tasks started from their own context, to
measure what the graph adds to text search.
"""

RESULT_BUDGET = 2_000
"""Most tokens of one result, by the count of ``app.tokens``."""
MIN_ALLOWANCE = 200
MAX_SECONDARY_TOKENS = 450
MAX_LOCATIONS = 5
MAX_USES = 3
MAX_RELATED = 6


def _open(result: Result, plan: Plan) -> None:
    # Small definitions leave what they do not need to the larger ones.
    first = sorted(plan.first, key=result.size)
    for index, item in enumerate(first):
        share = result.remaining // (len(first) - index)
        result.open(item, min(result.remaining, max(share, MIN_ALLOWANCE)))
    result.open_values()
    for item in plan.then:
        result.open(item, min(result.remaining, MAX_SECONDARY_TOKENS), whole_only=True)
    result.open_values()


def _joined(items: Iterable[str], limit: int) -> str:
    listed = list(items)
    more = len(listed) - len(listed[:limit])
    text = "; ".join(listed[:limit])
    return f"{text}; and {more} more" if more else text


def _describe_rest(search: Search, result: Result) -> list[str]:
    """Say, for each query, what matched but was not opened."""

    lines = []
    tests: set[str] = set()
    listed: set[int] = set()
    for query, text in enumerate(search.queries):
        ranked = search.ranked(query)
        tests.update(item.file_path for item in ranked if not search.usable(item))
        usable = [item for item in ranked if search.usable(item)]
        if not usable:
            only_tests = " outside tests" if ranked else ""
            lines.append(f'Nothing matches "{text}"{only_tests}.')
            if ranked:
                lines.append(
                    f"In tests: {_joined((item.location for item in ranked), MAX_LOCATIONS)}"
                )
            continue
        best = max(item.signals[query] for item in usable)
        if best < STRONG or best in (SIMILAR, SIMILAR_TO_NAME):
            lines.append(f'"{text}" has no exact match; these are the closest.')
        rest = [
            item
            for item in usable
            if id(item) not in result.opened
            and id(item) not in listed
            and not (item.kind == "lines" and best >= NAME_IN_PHRASE)
            and not (item.record and result.is_location_shown(item.record))
        ]
        listed.update(id(item) for item in rest[:MAX_LOCATIONS])
        if rest:
            files = "; more files contain it" if query in search.more_files else ""
            limit = MAX_USES if best >= NAME_IN_PHRASE else MAX_LOCATIONS
            lines.append(
                f'Also matching "{text}", not opened: '
                f"{_joined((item.location for item in rest), limit)}{files}"
            )
    if tests and not search.include_tests:
        lines.append(f"Matches in {len(tests)} test files are left out (include_tests).")
    return lines


def _related(search: Search, result: Result, sources: Sources) -> list[str]:
    """Name the unopened functions that the opened ones call."""

    opened = {
        item.node_id
        for item in search.candidates.values()
        if id(item) in result.opened and item.record is not None
    }
    wanted = set().union(*(words(query) for query in search.queries))
    calls = Counter(
        record["node_id"] for record in sources.called if record["caller_id"] in opened
    )
    targets = {
        record["node_id"]: record
        for record in sources.called
        if record["node_id"] in calls
        and not is_test_path(record["file_path"])
        and not result.is_location_shown(record)
    }
    ordered = sorted(
        targets.values(),
        key=lambda record: (
            -len(words(record["name"]) & wanted),
            -calls[record["node_id"]],
            record["file_path"],
            record["start_line"],
        ),
    )
    if not ordered:
        return []
    places = (
        f"{item['name']} ({item['file_path']}:{item['start_line']})" for item in ordered
    )
    return [f"Called by this code, not opened: {_joined(places, MAX_RELATED)}"]


def _clean_path(path: str | None) -> str | None:
    cleaned = (path or "").strip().removeprefix("./").strip("/")
    return None if cleaned in ("", ".") else cleaned


async def search_code(
    repo_name: str,
    queries: list[str],
    source_reading: SourceReading,
    *,
    path: str | None = None,
    include_tests: bool = False,
) -> str:
    """Search one repository for names, exact text and phrases, and open the best matches.

    ``path`` limits the search to a file or directory. Test files are only
    counted unless ``include_tests`` is set or ``path`` is one of them.
    """

    kept, terms = parse_queries(queries)
    if not kept:
        return "Give at least one name, exact text or phrase to search for."
    path = _clean_path(path)
    if path is not None and (is_test_path(path) or is_test_path(f"{path}/file")):
        include_tests = True
    search = Search(repo_name, kept, terms, path, include_tests)
    await find_candidates(
        search,
        generate_embeddings if settings.ENABLE_PAID_API else None,
        local.get_local_embedder if settings.use_local_embeddings else None,
    )
    if graph_ranking.get():
        await rank_by_calls(search)
    plan = choose(search)
    sources = await load_sources(
        search, plan, max_called=MAX_RELATED if graph_ranking.get() else 0
    )

    result = Result(search, sources, source_reading)
    _open(result, plan)
    notes = [
        *search.notes,
        *_describe_rest(search, result),
        *_related(search, result, sources),
    ]
    if path is not None and not search.candidates:
        notes.append(f"Only {path} was searched.")
    skipped = len(dict.fromkeys(" ".join(query.split()) for query in queries)) - len(kept)
    if skipped > 0:
        notes.append(f"{skipped} more queries were not searched; send them separately.")
    # Joined texts can take slightly more tokens than they take apart.
    kept_notes = within(notes, RESULT_BUDGET - result.used - 20)
    return "\n\n".join([*result.blocks, "\n".join(kept_notes)]).strip()
