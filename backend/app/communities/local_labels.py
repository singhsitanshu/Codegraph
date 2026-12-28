"""Community labels derived from the stored code alone, without a model.

A community is named after the class, file or directory most of its functions
are in, and described by where they are and which of them are called most. The
same communities always get the same labels, whatever their detected ids.
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any


MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 500
MAX_LISTED_FILES = 3
MAX_LISTED_FUNCTIONS = 3
PACKAGE_FILES = {"__init__", "index", "mod", "package-info"}
"""File names that say nothing beyond the directory they are in."""


@dataclass(frozen=True, slots=True)
class CommunityMember:
    """One function of a community, and how many functions call it."""

    name: str
    file_path: str
    callers: int


def _short_path(path: PurePosixPath) -> str:
    return "/".join(path.parts[-2:])


def _module(file_path: str) -> str:
    path = PurePosixPath(file_path)
    if path.stem in PACKAGE_FILES and path.parent.parts:
        return _short_path(path.parent)
    return _short_path(path.with_suffix(""))


def _ranked(values: list[str]) -> list[tuple[str, int]]:
    """Return the distinct values, most frequent first and then by name."""

    return sorted(Counter(values).items(), key=lambda item: (-item[1], item[0]))


def _most_called(members: list[CommunityMember]) -> list[CommunityMember]:
    return sorted(members, key=lambda item: (-item.callers, item.file_path, item.name))


def _name(members: list[CommunityMember]) -> str:
    half = len(members) / 2
    files = _ranked([member.file_path for member in members])
    owner, owned = _ranked([member.name.rpartition(".")[0] for member in members])[0]
    if owner and owned > half:
        return f"{owner} ({_module(files[0][0])})"
    if files[0][1] > half:
        return _module(files[0][0])
    directory, inside = _ranked(
        [_short_path(PurePosixPath(member.file_path).parent) for member in members]
    )[0]
    if directory and inside > half:
        return directory
    return " + ".join(dict.fromkeys(_module(path) for path, _ in files[:2]))


def _description(members: list[CommunityMember]) -> str:
    files = _ranked([member.file_path for member in members])
    listed = ", ".join(path for path, _ in files[:MAX_LISTED_FILES])
    more = len(files) - MAX_LISTED_FILES
    if more > 0:
        listed += f" and {more} more file{'s' if more > 1 else ''}"
    called = [member.name for member in _most_called(members) if member.callers]
    names = called or [member.name for member in _most_called(members)]
    return (
        f"{len(members)} functions in {listed}. "
        f"{'Most called' if called else 'Includes'}: "
        f"{', '.join(names[:MAX_LISTED_FUNCTIONS])}."
    )


def _cut(text: str, length: int) -> str:
    return text if len(text) <= length else f"{text[: length - 1]}…"


def label_communities(
    communities: dict[int, list[CommunityMember]],
) -> list[dict[str, Any]]:
    """Return an ``id``, a distinct ``name`` and a ``description`` for each community."""

    names = {community: _name(members) for community, members in communities.items()}
    shared = {name for name, count in Counter(names.values()).items() if count > 1}
    labels: dict[int, dict[str, Any]] = {}
    used: set[str] = set()
    # Detected ids can change between runs, so numbering follows the contents.
    for community in sorted(
        communities,
        key=lambda item: sorted((m.file_path, m.name) for m in communities[item]),
    ):
        members = communities[community]
        name = names[community]
        if name in shared:
            name = f"{name}: {_most_called(members)[0].name}"
        name = _cut(name, MAX_NAME_LENGTH)
        distinct, number = name, 1
        while distinct in used:
            number += 1
            suffix = f" ({number})"
            distinct = _cut(name, MAX_NAME_LENGTH - len(suffix)) + suffix
        used.add(distinct)
        labels[community] = {
            "id": community,
            "name": distinct,
            "description": _cut(_description(members), MAX_DESCRIPTION_LENGTH),
        }
    return [labels[community] for community in communities]
