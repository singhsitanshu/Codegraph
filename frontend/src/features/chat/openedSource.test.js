import assert from "node:assert/strict";
import test from "node:test";

import { describeOpenedSource, readOpenedSource } from "./openedSource.js";

const opened = (id, kind = "function") => ({
  node_id: id,
  name: id,
  kind,
  file_path: "a.py",
  start_line: 1,
  end_line: 2,
  tokens: 600,
});

function describe(definitions, limitReached, turnFields = {}) {
  return describeOpenedSource(
    readOpenedSource({
      definitions,
      tokens_used: definitions.length * 600,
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

test("the count names each kind that was opened", () => {
  const summary = (...kinds) =>
    describe(kinds.map((kind, index) => opened(`${index}`, kind)), false).summary;

  assert.equal(summary("constant"), "1 constant opened");
  assert.equal(
    summary("constant", "function", "function"),
    "2 functions and 1 constant opened",
  );
  assert.equal(
    summary("excerpt", "function", "excerpt"),
    "1 function and 2 excerpts opened",
  );
  assert.equal(
    summary("class attribute", "constant", "function", "class attribute"),
    "1 function, 1 constant and 2 class attributes opened",
  );
});

const readDefinitions = (definitions) =>
  readOpenedSource({
    definitions,
    tokens_used: 0,
    token_limit: 8000,
    limit_reached: false,
  })?.definitions;

test("excerpts of one file stay distinct and keep their own lines", () => {
  const excerpt = (start_line, end_line) => ({
    ...opened("4:abc:7", "excerpt"),
    start_line,
    end_line,
  });
  const read = readDefinitions([excerpt(1, 2), excerpt(1, 9), excerpt(5, 5)]);

  assert.deepEqual(
    read.map(({ nodeId, lines, location }) => [nodeId, lines, location]),
    [
      ["4:abc:7", { start: 1, end: 2 }, "a.py:1-2"],
      ["4:abc:7", { start: 1, end: 9 }, "a.py:1-9"],
      ["4:abc:7", { start: 5, end: 5 }, "a.py:5-5"],
    ],
  );
  assert.equal(new Set(read.map(({ key }) => key)).size, 3);
});

test("only excerpts carry lines to load", () => {
  assert.equal(readDefinitions([opened("a")])[0].lines, null);
});

test("an excerpt without a valid line range makes the record unusable", () => {
  for (const range of [
    { start_line: undefined },
    { end_line: undefined },
    { start_line: 0 },
    { start_line: 3 },
    { end_line: "2" },
  ]) {
    assert.equal(
      readDefinitions([{ ...opened("a", "excerpt"), ...range }]),
      undefined,
    );
  }
});

test("an empty list says no code was opened", () => {
  assert.deepEqual(describe([], false), {
    summary: "No code was opened for this answer.",
    usage: "",
    notices: [],
  });
});

const titles = ({ notices }) => notices.map((notice) => notice.title);

test("the code limit notice shows with and without opened definitions", () => {
  for (const definitions of [[opened("a")], []]) {
    const described = describe(definitions, true);
    assert.deepEqual(titles(described), ["Code limit reached."]);
    assert.match(described.notices[0].text, /At least one definition or excerpt/);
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

test("an answer from the user's client only speaks for CodeGraph", () => {
  const summary = (definitions) =>
    describeOpenedSource(
      { definitions, tokensUsed: 0, tokenLimit: 8000 },
      true,
    ).summary;
  assert.equal(summary([opened("a")]), "1 function opened through CodeGraph");
  assert.equal(summary([]), "No code was opened through CodeGraph for this answer.");
});
