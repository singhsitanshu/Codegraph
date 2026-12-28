"""What the text of a search query, and of source code, says about a search.

Only syntax is looked at here. The patterns run in Neo4j as well as in Python,
so they use the syntax both share.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


MAX_QUERIES = 8
MAX_QUERY_LENGTH = 200
MAX_IDENTIFIERS_PER_PHRASE = 3

TEST_PATHS = (
    r"(?:.*/)?(?:tests?|__tests__|testdata)/.*"
    r"|(?:.*/)?(?:test_[^/]*|[^/]*_test|conftest)\.(?:py|go)"
    r"|.*\.(?:test|spec)\.[jt]sx?"
    r"|.*/src/test/.*|.*Tests?\.java"
)
"""Matches the whole path of a file that holds tests."""

_NAME = r"[^\W\d][\w$]*|\$[\w$]*"
_IDENTIFIER = re.compile(rf"(?:{_NAME})(?:(?:\.|::|#)(?:{_NAME}))*(?:\(\))?")
# Words that cannot be ordinary prose: snake_case, camelCase, CONSTANT, a.b, f().
_IN_PROSE = re.compile(
    rf"(?<![\w$.])(?:{_NAME})(?:\.(?:{_NAME}))*(?:\(\))?(?![\w$])"
)
_LOOKS_LIKE_CODE = re.compile(r"\w_\w|^_|[a-z][A-Z]|^[A-Z][A-Z0-9]{3,}$|\w\.\w|\(\)$")
_QUOTED = re.compile(r"([\"'`])(.+)\1", re.DOTALL)
_DOCSTRING = re.compile(r"\s*[rRuU]?(\"\"\"|''')")
_WORD = re.compile(r"[a-z]{4,}")

_WORD_OR_NUMBER = re.compile(r"[^\W_]{3,}")
_SUFFIX = re.compile(
    r"(?<=.{4})(?:ations?|ions?|ings?|ments?|ies|ied|ers?|ors?|ed|es|s|e|y)$"
)
# Words of a question that say nothing about the code it asks for.
_STOP_WORDS = frozenset(
    "about after all and any are before between both but can code does done during each"
    " every find for from function get gets given goes happen happens has have how into"
    " its made make makes method not off one only other out over place same should show"
    " some such than that the their them then there these they this those through under"
    " until use used uses using very via was way were what when where whether which while"
    " who why will with without work works you your".split()
)

# A line that only imports or lists a name says nothing about what it does.
_NAMES_ONLY = re.compile(
    r"(?:from|import|#include)\b.*"
    r"|(?:package|using)\s+[\w.]+;?"
    r"|export\s*(?:\*|\{).*"
    r"|(?:const|let|var)\s.*=\s*require\(.*"
    r"|[\"']?[\w$]+[\"']?(?:\s+as\s+[\w$]+)?,?"
)
_CONSTANT_NAME = re.compile(r"(?<![\w$])_?[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![\w$])")
_SETTING_KEY = re.compile(r"[\"']([A-Z][A-Z0-9_]{2,})[\"']")
_IDENTIFIERS = re.compile(r"(?<![\w$])[^\W\d][\w$]*")
_SELF_ATTRIBUTE = re.compile(r"(?<![\w$.])(?:self|cls|this)\.([^\W\d][\w$]*)(?![\w$]|\s*\()")


@dataclass(frozen=True, slots=True)
class Term:
    """Something to look up for the query at ``query`` in the batch.

    ``is_name`` marks an identifier; ``is_whole`` a term that is the entire
    query rather than an identifier found in a phrase.
    """

    query: int
    text: str
    is_name: bool
    is_whole: bool = True
    is_quoted: bool = False

    @property
    def simple_name(self) -> str:
        return self.text.rpartition(".")[2]

    @property
    def owner(self) -> str:
        """The class or module written before the name, if any."""

        return self.text.rpartition(".")[0]


def parse_queries(queries: Iterable[str]) -> tuple[list[str], list[Term]]:
    """Return the distinct queries that are searched, and their terms."""

    cleaned = (" ".join(query.split())[:MAX_QUERY_LENGTH] for query in queries)
    kept = list(dict.fromkeys(filter(None, cleaned)))[:MAX_QUERIES]
    terms = []
    for index, query in enumerate(kept):
        quoted = _QUOTED.fullmatch(query)
        text = quoted[2] if quoted else query
        if _IDENTIFIER.fullmatch(text):
            name = re.sub(r"::|#", ".", text.removesuffix("()"))
            terms.append(Term(index, name, is_name=True, is_quoted=bool(quoted)))
            continue
        terms.append(Term(index, text, is_name=False, is_quoted=bool(quoted)))
        found = (
            match.removesuffix("()")
            for match in _IN_PROSE.findall(text)
            if _LOOKS_LIKE_CODE.search(match)
        )
        terms.extend(
            Term(index, name, is_name=True, is_whole=False)
            for name in list(dict.fromkeys(found))[:MAX_IDENTIFIERS_PER_PHRASE]
        )
    return kept, terms


def line_pattern(text: str, whole_word: bool, ignore_case: bool = False) -> str:
    """Return a pattern for the whole line that contains ``text``."""

    middle = re.escape(text)
    if whole_word:
        middle = rf"(?<![\w$]){middle}(?![\w$])"
    return f"{'(?si)' if ignore_case else '(?s)'}.*{middle}.*"


def class_pattern(name: str) -> str:
    """Return a pattern for the line that declares the class ``name``."""

    name = re.escape(name)
    return (
        r"(?s)(?!\s*(?:#|//|\*|/\*)).*?(?<![\w$])"
        r"(?:class|interface|struct|enum|trait|record|object|namespace|type|const|let|var)"
        rf"\s+{name}(?![\w$]).*"
    )


def only_names(line: str) -> bool:
    """Tell whether a line merely imports or lists names."""

    return _NAMES_ONLY.fullmatch(line.strip()) is not None


def header_length(lines: Sequence[str | None]) -> int:
    """Return how many of ``lines`` the declaration that starts them takes."""

    depth = 0
    for count, line in enumerate(lines, start=1):
        if line is None:
            break
        depth += sum(line.count(mark) for mark in "([") - sum(line.count(mark) for mark in ")]")
        code = line.split(" #")[0].split(" //")[0].rstrip()
        if depth <= 0 and (code.endswith((":", "{", "}", ";", "...", "pass")) or ": " in code):
            return count
    return 1


def block_length(lines: Sequence[str | None]) -> int | None:
    """Return how many of ``lines`` the block that starts them takes, by indentation.

    ``None`` means that the block does not end within ``lines``.
    """

    def indentation(line: str) -> int:
        return len(line) - len(line.lstrip())

    if not lines or lines[0] is None:
        return None
    header = header_length(lines)
    end = header
    for index in range(header, len(lines)):
        line = lines[index]
        if line is None:
            return None
        if not line.strip():
            continue
        if indentation(line) <= indentation(lines[0]):
            return index + 1 if line.lstrip().startswith(("}", "]", ")")) else end
        end = index + 1
    return None


def docstring_end(lines: Sequence[str | None], header: int) -> int:
    """Return the index after the docstring that follows ``header`` lines, if any."""

    start = header
    while start < len(lines) and lines[start] is not None and not lines[start].strip():
        start += 1
    opening = _DOCSTRING.match(lines[start] or "") if start < len(lines) else None
    if opening is None:
        return header
    if opening[1] in (lines[start] or "")[opening.end() :]:
        return start + 1
    for index in range(start + 1, len(lines)):
        if opening[1] in (lines[index] or ""):
            return index + 1
    return header


def without_docstring(code: str) -> str:
    """Return ``code`` without the docstring of its outermost definition."""

    lines = code.split("\n")
    header = header_length(lines)
    return "\n".join([*lines[:header], *lines[docstring_end(lines, header) :]])


def words(text: str) -> set[str]:
    """Return the longer words of ``text``, splitting identifiers."""

    split = re.sub(r"(?<=[a-z])(?=[A-Z])|_", " ", text).lower()
    return set(_WORD.findall(split))


def word_stems(text: str) -> set[str]:
    """Return the telling words of ``text`` in lower case, without their endings.

    A stem is also part of the related words: ``cach`` is in cached and caching.
    """

    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|_", " ", text).lower()
    return {
        _SUFFIX.sub("", word)
        for word in _WORD_OR_NUMBER.findall(split)
        if word not in _STOP_WORDS
    }


def constant_names(code: str) -> list[str]:
    """Return names such as ``MAX_SIZE``, also from strings that hold settings."""

    return list(dict.fromkeys([*_CONSTANT_NAME.findall(code), *_SETTING_KEY.findall(code)]))


def identifiers(code: str) -> list[str]:
    """Return the distinct identifiers in ``code``, in order."""

    return list(dict.fromkeys(_IDENTIFIERS.findall(code)))


def own_attributes(code: str) -> list[str]:
    """Return the attributes read as ``self.name`` without being called."""

    return list(dict.fromkeys(_SELF_ATTRIBUTE.findall(code)))


def mapping_entry_pattern(keys: Iterable[str]) -> str:
    """Return a pattern for a line that maps one of the quoted ``keys``."""

    return rf"(?s)\s*[\"'](?:{'|'.join(map(re.escape, keys))})[\"']\s*:.*"
