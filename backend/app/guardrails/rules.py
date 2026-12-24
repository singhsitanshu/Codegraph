"""Read, validate and write the rule file, and match paths against its globs."""

from __future__ import annotations

import re
from collections.abc import Hashable, Iterable
from functools import lru_cache
from typing import Any

import yaml

from app.guardrails.model import Exemption, Mode, Rule, RuleSet

EVERYTHING = "*"
FORMAT_VERSION = 1

TEST_GLOBS = (
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/__mocks__/**",
    "**/testdata/**",
    "**/testutil/**",
    "**/testutils/**",
    "**/test_utils/**",
    "**/testhelpers/**",
    "**/fixtures/**",
    "**/e2e/**",
    # With a prefix or suffix, e.g. integration-tests-public. The word "tests" is required:
    # integration/ and e2e-encryption/ are production code.
    "**/*integration-tests*/**",
    "**/*integration_tests*/**",
    "**/*acceptance-tests*/**",
    "**/*acceptance_tests*/**",
    "**/*e2e-tests*/**",
    "**/*e2e_tests*/**",
    "**/mocks/**",
    "**/src/*Test/**",  # Gradle source sets such as src/integrationTest
    "**/*_test.go",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*.stories.*",
    "**/*Test.java",
    "**/*Tests.java",
)
_VENDOR_GLOBS = ("**/vendor/**", "**/_vendor/**", "**/node_modules/**", "**/third_party/**")
_GENERATED_GLOBS = (
    "**/generated/**",
    "**/__generated__/**",
    "**/dist/**",
    "**/*.generated.*",
    "**/*.gen.*",
    "**/*.min.js",
    "**/*.pb.go",
    "**/*_generated.go",
    "**/zz_generated*.go",
    "**/*_pb2.py",
    "**/*_pb2_grpc.py",
)
DEFAULT_EXCLUDE = TEST_GLOBS + _VENDOR_GLOBS + _GENERATED_GLOBS


class RuleError(ValueError):
    """The rule file cannot be used. The message says where and how to fix it."""


# -- globs ----------------------------------------------------------------


def _glob_regex(glob: str) -> str:
    # Repeated ** segments mean the same as one.
    parts: list[str] = []
    for part in glob.split("/"):
        if part != "**" or parts[-1:] != ["**"]:
            parts.append(part)
    if parts == ["**"]:
        return ".*"
    out = ""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part == "**":
            # A trailing ** also matches the directory itself; elsewhere it may match nothing.
            out = out[:-1] + "(?:/.*)?" if last else out + "(?:.*/)?"
            continue
        out += "".join(
            "[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in part
        )
        if not last:
            out += "/"
    return out


class PathMatcher:
    """Whether a path matches any of the globs. Answers are remembered per path."""

    __slots__ = ("_regex", "_seen")

    def __init__(self, globs: Iterable[str]) -> None:
        body = "|".join(_glob_regex(g) for g in globs)
        self._regex = re.compile(body, re.DOTALL) if body else None
        self._seen: dict[str, bool] = {}

    def matches(self, path: str) -> bool:
        hit = self._seen.get(path)
        if hit is None:
            hit = self._regex is not None and self._regex.fullmatch(path) is not None
            self._seen[path] = hit
        return hit


@lru_cache(maxsize=2048)
def path_matcher(globs: tuple[str, ...]) -> PathMatcher:
    """A shared matcher, so replaying many commits pays for each path once."""
    return PathMatcher(globs)


# -- loading --------------------------------------------------------------


class _StrictLoader(yaml.SafeLoader):
    """safe_load, except that a repeated key is an error instead of silently winning."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):
                if key in seen:
                    line = key_node.start_mark.line + 1
                    raise RuleError(
                        f"line {line}: {_show(key)} appears twice. Merge the two entries or rename one."
                    )
                seen.add(key)
        return super().construct_mapping(node, deep)


def _show(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _join(names: Iterable[str]) -> str:
    return ", ".join(names)


def _mapping(value: object, where: str, required: set[str], optional: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuleError(f"{where}: expected a mapping of keys to values, got {_show(value)}.")
    allowed = required | optional
    for key in value:
        if key not in allowed:
            raise RuleError(
                f"{where}: unknown key {_show(key)}. Allowed keys: {_join(sorted(allowed))}."
            )
    for key in sorted(required):
        if key not in value:
            raise RuleError(f"{where}: missing `{key}`. Add it.")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuleError(f"{where}: expected text, got {_show(value)}. Put it in quotes.")
    return value


def _text_list(value: object, where: str, *, may_be_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise RuleError(f"{where}: expected a list such as [a, b], got {_show(value)}.")
    if not value and not may_be_empty:
        raise RuleError(f"{where}: the list is empty. Add at least one entry.")
    items = tuple(_text(item, f"{where}[{i}]") for i, item in enumerate(value))
    repeated = sorted({item for item in items if items.count(item) > 1})
    if repeated:
        raise RuleError(f"{where}: {_join(repeated)} is listed more than once. Remove the repeat.")
    return items


def _name(value: object, where: str) -> str:
    text = _text(value, where)
    if re.search(r"\s", text) or not text.isprintable():
        raise RuleError(f"{where}: {_show(text)} contains spaces. Use a name such as my-name.")
    return text


def _glob(value: object, where: str) -> str:
    glob = _text(value, where)
    problem = None
    if glob.startswith(("/", "./")) or ".." in glob.split("/"):
        problem = "write it relative to the repository root, for example src/models/**"
    elif glob.endswith("/"):
        problem = f"write {glob}** to match everything in the directory"
    elif "\\" in glob:
        problem = "use / between directories"
    elif "//" in glob:
        problem = "remove the empty directory name"
    elif glob.startswith("!"):
        problem = "negated globs are not supported; list what should match"
    elif re.search(r"\{[^}]*,[^}]*\}", glob):
        problem = "braces are not supported; list each path separately"
    elif any("**" in part and part != "**" for part in glob.split("/")):
        problem = "** must stand alone between slashes, for example src/**/*.py"
    if problem:
        raise RuleError(f"{where}: bad glob {_show(glob)}: {problem}.")
    return glob


def _globs(value: object, where: str) -> tuple[str, ...]:
    return tuple(_glob(g, f"{where}[{i}]") for i, g in enumerate(_text_list(value, where)))


class _Parser:
    def __init__(self, modules: dict[str, tuple[str, ...]]) -> None:
        self.modules = modules

    def known(self, names: tuple[str, ...], where: str) -> tuple[str, ...]:
        for name in names:
            if name not in self.modules:
                raise RuleError(
                    f"{where}: unknown module {_show(name)}. Defined modules: "
                    f"{_join(self.modules)}. Add it under `modules` or fix the spelling."
                )
        return names

    def exemptions(self, value: object, where: str) -> tuple[Exemption, ...]:
        if not isinstance(value, list):
            raise RuleError(f"{where}: expected a list of {{from, to, reason}} entries.")
        result = []
        for i, item in enumerate(value):
            here = f"{where}[{i}]"
            data = _mapping(item, here, {"from", "to"}, {"reason"})
            reason = _text(data["reason"], f"{here}.reason") if "reason" in data else ""
            source, target = _glob(data["from"], f"{here}.from"), _glob(data["to"], f"{here}.to")
            result.append(Exemption(source, target, reason))
        return tuple(result)

    def rules(self, value: object, index: int) -> list[Rule]:
        where = f"rules[{index}]"
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            where += f" ({_show(value['id'])})"
        shared = {"reason", "except", "type_imports", "mode"}
        layered = isinstance(value, dict) and "layers" in value
        if layered:
            data = _mapping(value, where, {"id", "layers"}, shared)
        else:
            data = _mapping(value, where, {"id", "from", "to"}, shared | {"allowed"})

        rule_id = _name(data["id"], f"{where}.id")
        reason = _text(data["reason"], f"{where}.reason") if "reason" in data else ""
        exemptions = self.exemptions(data.get("except", []), f"{where}.except")
        type_imports = data.get("type_imports", "allow")
        if type_imports not in ("allow", "forbid"):
            raise RuleError(
                f"{where}.type_imports: expected allow or forbid, got {_show(type_imports)}."
            )
        forbid_types = type_imports == "forbid"
        mode = data.get("mode", Mode.ADVISE.value)
        if not isinstance(mode, str) or mode not in tuple(Mode):
            raise RuleError(f"{where}.mode: expected advise or block, got {_show(mode)}.")

        if layered:
            layers = self.known(_text_list(data["layers"], f"{where}.layers"), f"{where}.layers")
            if len(layers) < 2:
                raise RuleError(f"{where}.layers: list at least two modules, highest first.")
            return [
                Rule(
                    f"{rule_id}:{lower}->{higher}",
                    (lower,),
                    (higher,),
                    reason,
                    exemptions=exemptions,
                    include_type_only=forbid_types,
                    mode=Mode(mode),
                )
                for i, lower in enumerate(layers)
                for higher in layers[:i]
            ]

        targets = self.known(_text_list(data["to"], f"{where}.to"), f"{where}.to")
        allowed = _text_list(data.get("allowed", []), f"{where}.allowed", may_be_empty=True)
        self.known(allowed, f"{where}.allowed")
        if data["from"] == EVERYTHING:
            sources: tuple[str, ...] = (EVERYTHING,)
        else:
            sources = self.known(_text_list(data["from"], f"{where}.from"), f"{where}.from")
            if allowed:
                raise RuleError(
                    f'{where}.allowed: only works with from: "*". Remove it, or use `except`.'
                )
        # Such a module could never break the rule, so the author meant something else.
        both = sorted(set(targets) & (set(sources) | set(allowed)))
        if both:
            raise RuleError(
                f"{where}: {_join(both)} is on both sides of the rule. "
                "A module may always import itself; remove it from one side."
            )
        return [
            Rule(rule_id, sources, targets, reason, allowed, exemptions, forbid_types, Mode(mode))
        ]


def load_ruleset(text: str) -> RuleSet:
    try:
        document = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - subclass of SafeLoader
    except yaml.YAMLError as exc:
        raise RuleError(f"not valid YAML: {' '.join(str(exc).split())}") from exc
    except (RecursionError, ValueError, TypeError) as exc:
        if isinstance(exc, RuleError):
            raise
        raise RuleError(f"not valid YAML: {exc}") from exc
    if document is None:
        raise RuleError("the rule file is empty. It needs `version`, `modules` and `rules`.")
    data = _mapping(document, "top level", {"version", "modules", "rules"}, {"exclude"})
    if type(data["version"]) is not int or data["version"] != FORMAT_VERSION:
        raise RuleError(
            f"version: expected {FORMAT_VERSION}, got {_show(data['version'])}. "
            "This engine reads only that version."
        )

    raw_modules = data["modules"]
    if not isinstance(raw_modules, dict) or not raw_modules:
        raise RuleError("modules: define at least one, for example models: [src/models/**].")
    modules: dict[str, tuple[str, ...]] = {}
    for key, globs in raw_modules.items():
        name = _name(key, "modules")
        if name == EVERYTHING:
            raise RuleError('modules: "*" is reserved for "every file". Choose another name.')
        modules[name] = _globs(globs, f"modules.{name}")

    # `rules:` with everything under it commented out is how a fresh proposal looks.
    raw_rules = [] if data["rules"] is None else data["rules"]
    if not isinstance(raw_rules, list):
        raise RuleError("rules: expected a list of rules, each starting with `- id:`.")
    parser = _Parser(modules)
    rules = [rule for i, item in enumerate(raw_rules) for rule in parser.rules(item, i)]
    seen: set[str] = set()
    for rule in rules:
        if rule.id in seen:
            raise RuleError(f"rules: the id {_show(rule.id)} is used twice. Give each rule its own.")
        seen.add(rule.id)

    exclude = data.get("exclude", [])
    return RuleSet(modules, tuple(rules), _globs(exclude, "exclude") if exclude != [] else ())


# -- writing --------------------------------------------------------------


def _rule_mapping(rule: Rule) -> dict[str, Any]:
    everything = rule.sources == (EVERYTHING,)
    data: dict[str, Any] = {
        "id": rule.id,
        "from": EVERYTHING if everything else list(rule.sources),
        "to": list(rule.targets),
    }
    if rule.reason:
        data["reason"] = rule.reason
    if rule.allowed:
        data["allowed"] = list(rule.allowed)
    if rule.exemptions:
        data["except"] = [
            {"from": e.source, "to": e.target, **({"reason": e.reason} if e.reason else {})}
            for e in rule.exemptions
        ]
    if rule.include_type_only:
        data["type_imports"] = "forbid"
    if rule.mode is not Mode.ADVISE:
        data["mode"] = rule.mode.value
    return data


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def _to_yaml(data: object) -> str:
    return yaml.dump(
        data, Dumper=_Dumper, sort_keys=False, default_flow_style=None, allow_unicode=True, width=100
    )


def dump_modules(modules: dict[str, tuple[str, ...]]) -> str:
    return _to_yaml({"modules": {name: list(globs) for name, globs in modules.items()}})


def dump_rule(rule: Rule) -> str:
    """One rule as a YAML list item, for proposals."""
    lines = _to_yaml(_rule_mapping(rule)).splitlines()
    return "\n".join(("- " if i == 0 else "  ") + line for i, line in enumerate(lines))


def dump_exemption(source: str, target: str) -> str:
    """A ready to paste entry for `except`, on one line."""
    entry = {"from": source, "to": target, "reason": "..."}
    text = yaml.dump(entry, Dumper=_Dumper, sort_keys=False, default_flow_style=True, width=10**9)
    return f"- {text.strip()}"


def dump_ruleset(ruleset: RuleSet) -> str:
    """Text that loads back to an equal RuleSet. ``layers`` come back as single rules."""
    parts = [f"version: {FORMAT_VERSION}\n"]
    if ruleset.exclude:
        parts.append(_to_yaml({"exclude": list(ruleset.exclude)}))
    parts.append(dump_modules(ruleset.modules))
    parts.append(_to_yaml({"rules": [_rule_mapping(rule) for rule in ruleset.rules]}))
    return "".join(parts)
