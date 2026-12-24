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

function describe(functions, limitReached, turnFields = {}) {
  return describeOpenedSource(
    readOpenedSource({
      functions,
      tokens_used: functions.length * 600,
      token_limit: 8000,
      limit_reached: limitReached,
      ...turnFields,
    }),
  );
}

test("opened functions are counted with the tokens they used", () => {
  assert.deepEqual(describe([opened("a")], false), {
    summary: "1 function opened",
    usage: "600 of 8,000 tokens for this question",
    notices: [],
  });
  const two = describe([opened("a"), opened("b")], false);
  assert.equal(two.summary, "2 functions opened");
  assert.equal(two.usage, "1,200 of 8,000 tokens for this question");
});

test("an empty list says no code was opened", () => {
  assert.deepEqual(describe([], false), {
    summary: "No code was opened for this answer.",
    usage: "",
    notices: [],
  });
});

const titles = ({ notices }) => notices.map((notice) => notice.title);

test("the code limit notice shows with and without opened functions", () => {
  for (const functions of [[opened("a")], []]) {
    const described = describe(functions, true);
    assert.deepEqual(titles(described), ["Code limit reached."]);
    assert.match(
      described.notices[0].text,
      /limit for this question ended at 8,000 tokens/,
    );
  }
});

test("running out of steps has its own notice, alone or with the code limit", () => {
  const turnLimit = { turn_limit_reached: true };
  assert.deepEqual(titles(describe([], false, turnLimit)), [
    "Step limit reached.",
  ]);
  assert.deepEqual(titles(describe([opened("a")], true, turnLimit)), [
    "Code limit reached.",
    "Step limit reached.",
  ]);
});

test("a missing or malformed turn limit counts as not reached", () => {
  for (const value of [undefined, null, "true", 1, false]) {
    const described = describe([opened("a")], false, {
      turn_limit_reached: value,
    });
    assert.equal(described.summary, "1 function opened");
    assert.deepEqual(described.notices, []);
  }
  assert.deepEqual(describe([opened("a")], false).notices, []);
});
