const isText = (value) => typeof value === "string" && value.trim() !== "";
const isCount = (value) => Number.isFinite(value) && value >= 0;
const isLineRange = (start, end) =>
  Number.isInteger(start) && Number.isInteger(end) && start >= 1 && end >= start;

// An excerpt's node is its file, so only its lines tell it apart from the
// other excerpts of that file. A definition's node is enough to load its code.
function readOpened({ node_id, name, kind, file_path, start_line, end_line }) {
  const opened = { key: node_id, nodeId: node_id, name, kind, lines: null };
  if (kind === "excerpt") {
    const range = `${start_line}-${end_line}`;
    return {
      ...opened,
      key: `${node_id}:${range}`,
      lines: { start: start_line, end: end_line },
      location: `${file_path}:${range}`,
    };
  }
  return {
    ...opened,
    location: Number.isInteger(start_line)
      ? `${file_path}:${start_line}`
      : file_path,
  };
}

// Reads which definitions and file excerpts the agent opened from a chat payload. Returns null
// unless the whole record is usable: showing part of it, or an empty list,
// would misstate what the agent read.
export function readOpenedSource(source) {
  if (
    !source ||
    !Array.isArray(source.definitions) ||
    !isCount(source.tokens_used) ||
    !isCount(source.token_limit) ||
    typeof source.limit_reached !== "boolean" ||
    !source.definitions.every(
      (opened) =>
        isText(opened?.node_id) &&
        isText(opened.name) &&
        isText(opened.kind) &&
        isText(opened.file_path) &&
        (opened.kind !== "excerpt" ||
          isLineRange(opened.start_line, opened.end_line)),
    )
  ) {
    return null;
  }
  return {
    definitions: source.definitions.map(readOpened),
    tokensUsed: source.tokens_used,
    tokenLimit: source.token_limit,
    limitReached: source.limit_reached,
    turnLimitReached: source.turn_limit_reached === true,
  };
}

const formatCount = (count) => count.toLocaleString("en-US");
const KINDS = ["function", "constant", "class attribute", "excerpt"];
const listFormat = new Intl.ListFormat("en-GB", { type: "conjunction" });

// "2 functions, 1 constant and 1 excerpt", always in that order.
function countByKind(definitions) {
  const counts = new Map(KINDS.map((kind) => [kind, 0]));
  for (const { kind } of definitions) {
    counts.set(kind, (counts.get(kind) ?? 0) + 1);
  }
  return listFormat.format(
    [...counts]
      .filter(([, count]) => count > 0)
      .map(([kind, count]) => `${count} ${kind}${count === 1 ? "" : "s"}`),
  );
}

// `viaClient` marks an answer from the user's own client. It may have read code
// with its own tools too, so the summary only speaks for CodeGraph.
export function describeOpenedSource(
  { definitions, tokensUsed, tokenLimit, limitReached, turnLimitReached },
  viaClient = false,
) {
  const count = definitions.length;
  const notices = [];
  if (limitReached) {
    // The limit grows as the agent opens more files, so code refused
    // early might fit the final limit shown here, or have been opened later.
    notices.push({
      title: "Code limit reached.",
      text: `At least one definition or excerpt did not fit when the agent asked for it, so its code may be missing from this answer. The limit for this question ended at ${formatCount(tokenLimit)} tokens.`,
    });
  }
  if (turnLimitReached) {
    notices.push({
      title: "Step limit reached.",
      text: "The agent ran out of steps for this question, so this answer may be incomplete.",
    });
  }
  return {
    summary:
      count === 0
        ? `No code was opened ${viaClient ? "through CodeGraph " : ""}for this answer.`
        : `${countByKind(definitions)} opened${viaClient ? " through CodeGraph" : ""}`,
    usage:
      count === 0
        ? ""
        : `${formatCount(tokensUsed)} of ${formatCount(tokenLimit)} tokens for this question`,
    notices,
  };
}
