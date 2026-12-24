const isText = (value) => typeof value === "string" && value.trim() !== "";
const isCount = (value) => Number.isFinite(value) && value >= 0;

// Reads which functions the agent opened from a chat payload. Returns null
// unless the whole record is usable: showing part of it, or an empty list,
// would misstate what the agent read.
export function readOpenedSource(source) {
  if (
    !source ||
    !Array.isArray(source.functions) ||
    !isCount(source.tokens_used) ||
    !isCount(source.token_limit) ||
    typeof source.limit_reached !== "boolean" ||
    !source.functions.every(
      (opened) =>
        isText(opened?.node_id) && isText(opened.name) && isText(opened.file_path),
    )
  ) {
    return null;
  }
  return {
    functions: source.functions.map((opened) => ({
      nodeId: opened.node_id,
      name: opened.name,
      location: Number.isInteger(opened.start_line)
        ? `${opened.file_path}:${opened.start_line}`
        : opened.file_path,
    })),
    tokensUsed: source.tokens_used,
    tokenLimit: source.token_limit,
    limitReached: source.limit_reached,
    turnLimitReached: source.turn_limit_reached === true,
  };
}

const formatCount = (count) => count.toLocaleString("en-US");

export function describeOpenedSource({
  functions,
  tokensUsed,
  tokenLimit,
  limitReached,
  turnLimitReached,
}) {
  const count = functions.length;
  const notices = [];
  if (limitReached) {
    // The limit grows as the agent opens more files, so a function refused
    // early might fit the final limit shown here, or have been opened later.
    notices.push({
      title: "Code limit reached.",
      text: `At least one function did not fit when the agent asked for it, so its code may be missing from this answer. The limit for this question ended at ${formatCount(tokenLimit)} tokens.`,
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
        ? "No code was opened for this answer."
        : `${count} ${count === 1 ? "function" : "functions"} opened`,
    usage:
      count === 0
        ? ""
        : `${formatCount(tokensUsed)} of ${formatCount(tokenLimit)} tokens for this question`,
    notices,
  };
}
