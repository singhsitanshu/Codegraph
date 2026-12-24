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
  };
}

const formatCount = (count) => count.toLocaleString("en-US");

export function describeOpenedSource({
  functions,
  tokensUsed,
  tokenLimit,
  limitReached,
}) {
  const count = functions.length;
  return {
    summary:
      count === 0
        ? "No code was opened for this answer."
        : `${count} ${count === 1 ? "function" : "functions"} opened`,
    usage:
      count === 0
        ? ""
        : `${formatCount(tokensUsed)} of ${formatCount(tokenLimit)} tokens`,
    limitNotice: limitReached
      ? `At least one function did not fit in the ${formatCount(tokenLimit)}-token limit, so its code was not read for this answer.`
      : "",
  };
}
