import assert from "node:assert/strict";
import test from "node:test";

import { describeOpenedSource, readOpenedSource } from "./openedSource.js";

const opened = (id) => ({
  node_id: id,
  name: id,
  file_path: "a.py",
  start_line: 1,
  end_line: 2,
  tokens: 600,
});

function describe(functions, limitReached) {
  return describeOpenedSource(
    readOpenedSource({
      functions,
      tokens_used: functions.length * 600,
      token_limit: 8000,
      limit_reached: limitReached,
    }),
  );
}

test("opened functions are counted with the tokens they used", () => {
  assert.deepEqual(describe([opened("a")], false), {
    summary: "1 function opened",
    usage: "600 of 8,000 tokens",
    limitNotice: "",
  });
  const two = describe([opened("a"), opened("b")], false);
  assert.equal(two.summary, "2 functions opened");
  assert.equal(two.usage, "1,200 of 8,000 tokens");
});

test("an empty list says no code was opened", () => {
  assert.deepEqual(describe([], false), {
    summary: "No code was opened for this answer.",
    usage: "",
    limitNotice: "",
  });
});

test("the limit notice shows with and without opened functions", () => {
  assert.match(describe([opened("a")], true).limitNotice, /8,000-token limit/);
  const refused = describe([], true);
  assert.equal(refused.summary, "No code was opened for this answer.");
  assert.match(refused.limitNotice, /8,000-token limit/);
});
