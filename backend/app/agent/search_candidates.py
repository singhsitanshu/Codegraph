"""Find what a batch of queries points at, and choose what to open.

Exact names and literal matches are ranked jointly. Matches that ignore case, and
matches by meaning or by single words, help only the queries those leave open.
"""

import asyncio
import logging
import math
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAIError

from app.agent import code_queries
from app.agent.inheritance import class_names, find_inherited_member
from app.agent.search_text import (
    TEST_PATHS,
    Term,
    class_pattern,
    line_pattern,
    mapping_entry_pattern,
    only_names,
    word_stems,
)
from app.agent.source_reading import CHARACTERS_PER_TOKEN
from app.embeddings.local import LocalEmbedder, LocalEmbeddingError
from app.parsing.symbols.records import decode_symbols


logger = logging.getLogger(__name__)

Embed = Callable[[list[str]], Awaitable[list[list[float]]]]
GetLocalEmbedder = Callable[[], Awaitable[LocalEmbedder | None]]

MAX_NAME_MATCHES = 40
MAX_CLASS_FILES = 8
MAX_LITERAL_FILES = 15
MAX_LITERAL_LINES = 30
SIMILAR_FUNCTIONS = 15
LOCALLY_SIMILAR_FUNCTIONS = 60
"""Read more of these, because path and test files are filtered afterwards."""
MAX_SIMILAR_CANDIDATES = 6
RANK_OFFSET = 60
"""Softens the lead of a first place when two rankings are joined."""
MIN_WORDS_FOUND = 0.5
"""Smallest share of a query's words that a function must contain."""
MAX_SHORTLIST = 14
MAX_RANKED_FUNCTIONS = 80
MAX_OPENED_NAMESAKES = 3
"""More same-named definitions than this are listed instead of opened."""

# How strongly a query points at a candidate.
EXACT_NAME = 100.0
SAME_LETTERS = 95.0
NAME_IN_PHRASE = 92.0
MAPPING_ENTRY = 90.0
LITERAL_TEXT = 70.0
PARTIAL_NAME = 60.0
LITERAL_NAME = 55.0
SIMILAR = 52.0
UNOWNED_NAME = 50.0
USE_OF_NAME = 45.0
SIMILAR_TO_NAME = 38.0
LOOSE_TEXT = 35.0
STRONG = 50.0
"""A query with a match at least this good is not looked up more loosely."""

# How much a word counts for where it is found, times how rare it is.
WORD_IN_NAME = 3.0
WORD_IN_PATH = 1.5
WORD_IN_CODE = 1.0

ALSO_MATCHED = 10.0
CALL_LINK = 4.0
LOOSE_LINES_PENALTY = 10.0
TEST_PENALTY = 60.0


@dataclass(slots=True, eq=False)
class Candidate:
    """A definition, class or group of lines that at least one query points at."""

    kind: str
    """The kind of a definition, or ``"class"`` or ``"lines"``."""
    name: str
    file_path: str
    start_line: int
    end_line: int
    is_test: bool
    record: dict[str, Any] | None = None
    members: list[tuple[str, int]] = field(default_factory=list)
    """The methods of a class, with the line each starts on."""
    signals: dict[int, float] = field(default_factory=dict)
    lines: set[int] = field(default_factory=set)
    """Lines that matched a query."""
    links: float = 0.0

    @property
    def location(self) -> str:
        return f"{self.name} ({self.file_path}:{self.start_line}-{self.end_line})"

    @property
    def node_id(self) -> str:
        return self.record["node_id"] if self.record else ""

    @property
    def estimated_tokens(self) -> int:
        return self.record["characters"] // CHARACTERS_PER_TOKEN if self.record else 0

    def add(self, query: int, signal: float, line: int | None = None) -> None:
        self.signals[query] = max(signal, self.signals.get(query, 0.0))
        if line is not None:
            self.lines.add(line)

    def score(self, query: int | None = None) -> float:
        """Return the rank value for one query, or for the best of the batch."""

        signal = max(self.signals.values()) if query is None else self.signals[query]
        others = min(len(self.signals) - 1, 3)
        score = signal + ALSO_MATCHED * others + min(len(self.lines), 5) + self.links
        # Loose lines are mostly comments and wiring.
        score -= LOOSE_LINES_PENALTY * (self.kind == "lines")
        return score - TEST_PENALTY * self.is_test


@dataclass(slots=True)
class Search:
    """What one call looks for and what it has found so far."""

    repo_name: str
    queries: list[str]
    terms: list[Term]
    path: str | None
    include_tests: bool
    candidates: dict[str, Candidate] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    more_files: set[int] = field(default_factory=set)
    """Queries whose text is in more files than were looked at."""

    def usable(self, candidate: Candidate) -> bool:
        return self.include_tests or not candidate.is_test

    def ranked(self, query: int) -> list[Candidate]:
        return sorted(
            (item for item in self.candidates.values() if query in item.signals),
            key=lambda item: (-item.score(query), item.file_path, item.start_line),
        )

    def is_strong(self, query: int) -> bool:
        return any(
            item.signals.get(query, 0) >= STRONG and self.usable(item)
            for item in self.candidates.values()
        )

    def definition(self, record: dict[str, Any]) -> Candidate:
        return self.candidates.setdefault(
            record["node_id"],
            Candidate(
                kind=record["kind"],
                name=record["name"],
                file_path=record["file_path"],
                start_line=record["start_line"],
                end_line=record["end_line"],
                is_test=is_test_path(record["file_path"]),
                record=record,
            ),
        )


def is_test_path(path: str) -> bool:
    return re.fullmatch(TEST_PATHS, path) is not None


def _without_stubs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop overload signatures whose implementation is among ``records``."""

    implemented = {
        (record["file_path"], record["name"]) for record in records if not record["is_stub"]
    }
    return [
        record
        for record in records
        if not record["is_stub"] or (record["file_path"], record["name"]) not in implemented
    ]


def _has_owner(owner: str, file_path: str, qualified_name: str) -> bool:
    """Tell whether ``owner`` names the class or the module around a definition."""

    around = qualified_name.rpartition(".")[0]
    if around and around.rpartition(".")[2] == owner.rpartition(".")[2]:
        return True
    module = file_path.rpartition(".")[0].replace("/", ".").removesuffix(".__init__")
    full = ".".join(filter(None, [module, around]))
    return f".{full}".endswith(f".{owner}")


# Finding candidates


async def _find_names(search: Search) -> None:
    """Add the definitions and classes that are called what a query says."""

    terms = [term for term in search.terms if term.is_name]
    if not terms:
        return
    names = {
        term.text: {
            "name": term.simple_name,
            "qualified_name": term.text,
            "member": "." + ".".join(term.text.split(".")[-2:]),
        }
        for term in terms
    }
    # Settings are often written in lower case.
    for term in terms:
        if not term.owner and (upper := term.text.upper()) != term.text:
            names.setdefault(upper, {"name": upper, "qualified_name": upper, "member": ""})
    owners = {term.owner.rpartition(".")[2] for term in terms if term.owner}
    definitions, class_files = await asyncio.gather(
        code_queries.fetch_named_definitions(
            search.repo_name, list(names.values()), search.path, TEST_PATHS, MAX_NAME_MATCHES
        ),
        code_queries.fetch_class_files(
            search.repo_name,
            sorted({term.simple_name for term in terms} | owners),
            search.path,
            TEST_PATHS,
            MAX_CLASS_FILES,
        ),
    )

    classes = _classes(class_files)
    inherited = []
    for term in terms:
        signal = EXACT_NAME if term.is_whole else NAME_IN_PHRASE
        for item in classes:
            if item.name.rpartition(".")[2] == term.simple_name and (
                not term.owner or _has_owner(term.owner, item.file_path, item.name)
            ):
                key = f"class:{item.file_path}:{item.name}"
                search.candidates.setdefault(key, item).add(term.query, signal)
        named = _without_stubs(
            [record for record in definitions if record["wanted"] == term.simple_name]
        )
        if not term.owner and (upper := term.text.upper()) != term.text:
            for record in definitions:
                if record["wanted"] == upper:
                    search.definition(record).add(term.query, min(signal, SAME_LETTERS))
        owned = [
            record
            for record in named
            if not term.owner or _has_owner(term.owner, record["file_path"], record["name"])
        ]
        for record in owned:
            search.definition(record).add(term.query, signal)
        if owned or not term.owner:
            continue
        # ``name.member`` often names a variable, whose class is not known.
        if len(named) <= 2:
            for record in named:
                search.definition(record).add(term.query, UNOWNED_NAME)
        starts = [
            item
            for item in classes
            if item.name.rpartition(".")[2] == term.owner.rpartition(".")[2]
        ]
        starts = [item for item in starts if not item.is_test] or starts
        if len(starts) == 1:
            inherited.append((term, starts[0]))
    await asyncio.gather(
        *(_find_inherited(search, term, start) for term, start in inherited)
    )


def _classes(records: list[dict[str, Any]]) -> list[Candidate]:
    """Return every class in these files."""

    files = {record["file_path"]: record["symbols"] for record in records}
    classes = []
    for file_path, encoded in files.items():
        symbols = decode_symbols(encoded)
        if symbols is None:
            continue
        for index, name in class_names(symbols).items():
            members = sorted(
                ((item.name, item.line) for item in symbols.scopes[index].functions),
                key=lambda member: member[1],
            )
            first = members[0][1] if members else 1
            classes.append(
                Candidate(
                    kind="class",
                    name=name,
                    file_path=file_path,
                    start_line=first,
                    end_line=members[-1][1] if members else 1,
                    is_test=is_test_path(file_path),
                    members=members,
                )
            )
    return classes


async def _find_inherited(search: Search, term: Term, start: Candidate) -> None:
    """Add the base-class member that ``term`` names on a class without it."""

    member = await find_inherited_member(
        search.repo_name, (start.file_path, start.name), term.simple_name
    )
    if member is None or member.qualified_name == f"{start.name}.{term.simple_name}":
        return
    records = await code_queries.fetch_members(
        search.repo_name,
        [
            {
                "index": 0,
                "file_path": member.file_path,
                "name": term.simple_name,
                "qualified_name": member.qualified_name,
            }
        ],
    )
    for record in _without_stubs(records):
        search.definition(record).add(term.query, EXACT_NAME)
    if records:
        search.notes.append(f"{term.text} is inherited: it is {member.qualified_name}.")


@dataclass(frozen=True, slots=True)
class _Literal:
    """Text to find in source, and how strongly a match counts."""

    query: int
    text: str
    signal: float
    whole_word: bool = False
    ignore_case: bool = False
    names: bool = False
    """Whether matches in the name of a definition count for more."""


async def _find_literals(search: Search, literals: list[_Literal]) -> None:
    """Add the definitions, or loose lines, whose source contains these texts."""

    if not literals:
        return
    records = await code_queries.fetch_literal_lines(
        search.repo_name,
        [
            {
                "index": index,
                "text": item.text.lower() if item.ignore_case else item.text,
                "ignore_case": item.ignore_case,
                "pattern": line_pattern(item.text, item.whole_word, item.ignore_case),
            }
            for index, item in enumerate(literals)
        ],
        search.path,
        TEST_PATHS,
        MAX_LITERAL_FILES,
        MAX_LITERAL_LINES,
    )
    lines_by_file: dict[str, set[int]] = {}
    files: Counter[int] = Counter()
    for record in records:
        lines_by_file.setdefault(record["file_path"], set()).update(
            hit["line"] for hit in record["hits"]
        )
        files[record["term_index"]] += 1
    search.more_files.update(
        literals[index].query for index, count in files.items() if count > MAX_LITERAL_FILES
    )
    if not lines_by_file:
        return
    around = await code_queries.fetch_definitions_around(
        search.repo_name,
        [{"path": path, "lines": sorted(lines)} for path, lines in lines_by_file.items()],
    )
    definitions: dict[str, list[dict[str, Any]]] = {}
    for record in around:
        definitions.setdefault(record["file_path"], []).append(record)

    for record in records:
        literal = literals[record["term_index"]]
        entry = re.compile(mapping_entry_pattern([literal.text]))
        # The class itself was found by name.
        declares = re.compile(class_pattern(literal.text))
        for hit in record["hits"]:
            if only_names(hit["text"]) or declares.fullmatch(hit["text"]):
                continue
            found = _innermost(definitions.get(record["file_path"], []), hit["line"])
            if found is not None and found["is_stub"]:
                continue
            signal = literal.signal
            if entry.fullmatch(hit["text"]):
                signal = max(signal, MAPPING_ENTRY)
            elif literal.names and found is not None:
                if literal.text.lower() in found["name"].rpartition(".")[2].lower():
                    signal = PARTIAL_NAME
            candidate = (
                search.definition(found)
                if found is not None
                else _loose_lines(search, record["file_path"], hit["line"])
            )
            candidate.add(literal.query, signal, hit["line"])


def _innermost(records: list[dict[str, Any]], line: int) -> dict[str, Any] | None:
    covering = [item for item in records if item["start_line"] <= line <= item["end_line"]]
    return max(
        covering,
        key=lambda item: (item["start_line"], -item["end_line"], item["kind"] == "function"),
        default=None,
    )


def _loose_lines(search: Search, file_path: str, line: int) -> Candidate:
    """Return the candidate for a line outside every definition."""

    first = max(1, line - 2)
    for item in search.candidates.values():
        if (
            item.kind == "lines"
            and item.file_path == file_path
            and item.start_line <= line <= item.end_line + 3
        ):
            item.end_line = max(item.end_line, line + 3)
            return item
    return search.candidates.setdefault(
        f"lines:{file_path}:{line}",
        Candidate(
            kind="lines",
            name="top-level code",
            file_path=file_path,
            start_line=first,
            end_line=line + 3,
            is_test=is_test_path(file_path),
        ),
    )


async def _find_similar(search: Search, queries: list[int], embed: Embed) -> None:
    """Add the functions nearest in meaning to these queries."""

    if not queries:
        return
    try:
        vectors = await embed([search.queries[query] for query in queries])
    except (OpenAIError, RuntimeError):
        logger.warning("Searching without embeddings", exc_info=True)
        search.notes.append(
            "Search by meaning is unavailable; only names and exact text were searched."
        )
        return
    results = await asyncio.gather(
        *(
            code_queries.fetch_similar_functions(
                search.repo_name, vector, search.path, SIMILAR_FUNCTIONS
            )
            for vector in vectors
        )
    )
    for query, records in zip(queries, results, strict=True):
        _add_similar(search, query, _wanted(search, records))


def _wanted(search: Search, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if not record["is_stub"] and (search.include_tests or not is_test_path(record["file_path"]))
    ]


def _add_similar(search: Search, query: int, records: list[dict[str, Any]]) -> None:
    """Add the first of ``records``, which are the closest to a query, best first."""

    is_name = any(
        term.query == query and term.is_name and term.is_whole for term in search.terms
    )
    signal = SIMILAR_TO_NAME if is_name else SIMILAR
    for rank, record in enumerate(records[:MAX_SIMILAR_CANDIDATES]):
        search.definition(record).add(query, signal - 2 * rank)


async def _rank_by_meaning(
    search: Search, queries: list[int], get_embedder: GetLocalEmbedder
) -> dict[int, list[dict[str, Any]]]:
    """Return the functions nearest to each query by local embeddings, best first.

    Returns nothing if the model is unavailable or did not embed the whole repository.
    """

    def only_words(reason: str) -> dict[int, list[dict[str, Any]]]:
        search.notes.append(
            f"Search by meaning is unavailable: {reason}. Only names and words were searched."
        )
        return {}

    stored = await code_queries.fetch_local_embedding_version(search.repo_name)
    if stored is None:
        return only_words("this repository has no complete local embeddings")
    embedder = await get_embedder()
    if embedder is None:
        return only_words("the local model cannot be used now")
    if embedder.version != stored:
        return only_words("this repository was embedded by another version of the local model")
    try:
        vectors = await embedder.queries([search.queries[query] for query in queries])
    except LocalEmbeddingError:
        logger.warning("Searching without local embeddings", exc_info=True)
        return only_words("the local model failed")
    results = await asyncio.gather(
        *(
            code_queries.fetch_locally_similar_functions(
                search.repo_name, vector, stored, search.path, LOCALLY_SIMILAR_FUNCTIONS
            )
            for vector in vectors
        )
    )
    return {
        query: _wanted(search, records)[:SIMILAR_FUNCTIONS]
        for query, records in zip(queries, results, strict=True)
    }


async def _find_locally(
    search: Search, queries: list[int], get_embedder: GetLocalEmbedder | None
) -> None:
    """Add the functions closest to these queries by words and, if possible, meaning."""

    if not queries:
        return
    rankings = [await _rank_by_words(search, queries)]
    if get_embedder is not None:
        rankings.append(await _rank_by_meaning(search, queries, get_embedder))
    for query in queries:
        records: dict[str, dict[str, Any]] = {}
        scores: Counter[str] = Counter()
        for ranking in rankings:
            for rank, record in enumerate(ranking.get(query, [])):
                records[record["node_id"]] = record
                scores[record["node_id"]] += 1 / (RANK_OFFSET + rank)
        # Equal places keep the match by words first.
        _add_similar(search, query, [records[node_id] for node_id, _ in scores.most_common()])


async def _rank_by_words(
    search: Search, queries: list[int]
) -> dict[int, list[dict[str, Any]]]:
    """Return the functions with most of the telling words of each query, best first."""

    stems = {query: word_stems(search.queries[query]) for query in queries}
    wanted = sorted(set().union(*stems.values()))
    if not wanted:
        return {}
    matches = await code_queries.fetch_word_matches(
        search.repo_name, wanted, search.path, None if search.include_tests else TEST_PATHS
    )
    found = {
        match["node_id"]: {*match["in_name"], *match["in_path"], *match["in_code"]}
        for match in matches
    }
    frequency = Counter(stem for stems_found in found.values() for stem in stems_found)
    weights = {
        stem: math.log(1 + len(matches) / count) for stem, count in frequency.items()
    }

    def score(match: dict[str, Any], words: set[str]) -> float:
        return sum(
            weight * sum(weights[stem] for stem in match[place] if stem in words)
            for place, weight in (
                ("in_name", WORD_IN_NAME),
                ("in_path", WORD_IN_PATH),
                ("in_code", WORD_IN_CODE),
            )
        )

    best: dict[int, list[str]] = {}
    for query, words in stems.items():
        scores = {
            match["node_id"]: score(match, words)
            for match in matches
            if words and len(found[match["node_id"]] & words) >= MIN_WORDS_FOUND * len(words)
        }
        # Matches arrive in source order, which decides between equal scores.
        best[query] = sorted(scores, key=lambda node_id: -scores[node_id])[:SIMILAR_FUNCTIONS]
    node_ids = sorted(set().union(*best.values()))
    if not node_ids:
        return {}
    records = {
        record["node_id"]: record
        for record in await code_queries.fetch_located_functions(search.repo_name, node_ids)
    }
    return {
        query: [
            records[node_id]
            for node_id in ranked
            if node_id in records and not records[node_id]["is_stub"]
        ]
        for query, ranked in best.items()
    }


async def find_candidates(
    search: Search, embed: Embed | None, get_local_embedder: GetLocalEmbedder | None = None
) -> None:
    """Look every query up by name and exact text, then the weak ones loosely.

    ``embed`` turns texts into vectors, for the queries searched by meaning.
    Without it those queries are matched by the words they contain, joined with
    local embeddings if ``get_local_embedder`` is given and finds a usable model.
    """

    await _find_names(search)
    named = {
        term
        for term in search.terms
        if any(
            item.signals.get(term.query, 0) >= NAME_IN_PHRASE
            for item in search.candidates.values()
        )
    }
    await _find_literals(
        search,
        [
            _Literal(
                term.query,
                term.text,
                LITERAL_TEXT
                if not term.is_name
                else USE_OF_NAME
                if term in named or not term.is_whole
                else LITERAL_NAME,
                whole_word=term.is_name and not term.is_quoted,
            )
            for term in search.terms
            if len(term.text) > 1
        ],
    )

    weak = [query for query in range(len(search.queries)) if not search.is_strong(query)]
    quoted = {term.query for term in search.terms if term.is_quoted}
    phrases = {
        term.query for term in search.terms if not term.is_name and not term.is_quoted
    }
    # A phrase that is not in the source says what is wanted, not what it is called.
    by_meaning = {
        query
        for query in phrases
        if not any(
            item.signals.get(query, 0) == LITERAL_TEXT and search.usable(item)
            for item in search.candidates.values()
        )
    }
    # Quotes ask for exact text.
    open_queries = sorted((by_meaning | set(weak)) - quoted)
    await asyncio.gather(
        _find_literals(
            search,
            [
                _Literal(
                    term.query,
                    term.simple_name if term.is_name else term.text,
                    LOOSE_TEXT,
                    ignore_case=True,
                    names=term.is_name,
                )
                for term in search.terms
                if term.query in weak and term.is_whole and len(term.simple_name) > 2
            ],
        ),
        _find_similar(search, open_queries, embed)
        if embed is not None
        else _find_locally(search, open_queries, get_local_embedder),
    )


async def rank_by_calls(search: Search) -> None:
    """Prefer candidates that call, or are called by, candidates of the batch."""

    functions = sorted(
        (item for item in search.candidates.values() if item.kind == "function"),
        key=lambda item: -item.score(),
    )[:MAX_RANKED_FUNCTIONS]
    if len(functions) < 2:
        return
    linked: dict[str, set[str]] = {}
    for record in await code_queries.fetch_calls_between(
        search.repo_name, [item.node_id for item in functions]
    ):
        if record["caller_id"] != record["target_id"]:
            linked.setdefault(record["caller_id"], set()).add(record["target_id"])
            linked.setdefault(record["target_id"], set()).add(record["caller_id"])
    for item in functions:
        item.links = CALL_LINK * min(len(linked.get(item.node_id, ())), 3)


# Choosing what to open


@dataclass(slots=True)
class Plan:
    """What to open: the best match of each query first, then what else fits."""

    first: list[Candidate] = field(default_factory=list)
    then: list[Candidate] = field(default_factory=list)

    @property
    def all(self) -> list[Candidate]:
        return [*self.first, *self.then]


def choose(search: Search) -> Plan:
    plan = Plan()
    following: list[Candidate] = []
    for query in range(len(search.queries)):
        ranked = [item for item in search.ranked(query) if search.usable(item)]
        if not ranked:
            continue
        named = [item for item in ranked if item.signals[query] >= NAME_IN_PHRASE]
        namesakes = list(dict.fromkeys((item.file_path, item.name) for item in named))
        if len(namesakes) > MAX_OPENED_NAMESAKES:
            # Nothing says which one is meant, unless another query does.
            named = [item for item in named if len(item.signals) > 1][:MAX_OPENED_NAMESAKES]
            following += named
            continue
        best = named or ranked[:1]
        # Accessors of one property share a name and belong together.
        siblings = [
            item
            for item in ranked
            if (item.file_path, item.name) == (best[0].file_path, best[0].name)
        ]
        plan.first += siblings
        following += [item for item in best if item not in siblings]
        others = [item for item in ranked if item not in best and item not in siblings]
        if not named:
            following += others[:3]
        elif any(item.kind not in ("function", "class") for item in named):
            # A value alone does not show its effect.
            following += others[:1]
    plan.first = list(dict.fromkeys(plan.first))[:MAX_SHORTLIST]
    following = [item for item in dict.fromkeys(following) if item not in plan.first]
    following.sort(key=lambda item: -item.score())
    plan.then = following[: MAX_SHORTLIST - len(plan.first)]
    return plan
