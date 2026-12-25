import assert from "node:assert/strict";
import test from "node:test";

import { readChatResponse } from "./chatResponse.js";

function streamResponse(chunks) {
  const encoder = new TextEncoder();
  return {
    headers: { get: () => "text/event-stream" },
    body: new ReadableStream({
      start(controller) {
        chunks.forEach((chunk) => controller.enqueue(encoder.encode(chunk)));
        controller.close();
      },
    }),
  };
}

test("JSON chat responses report the whole answer once", async () => {
  const updates = [];
  await readChatResponse(
    {
      headers: { get: () => "application/json" },
      json: async () => ({ response: "It calls save." }),
    },
    (text) => updates.push(text),
  );

  assert.deepEqual(updates, ["It calls save."]);
});

test("event streams accumulate text across split chunks", async () => {
  const updates = [];
  await readChatResponse(
    streamResponse([
      'data: {"token":"It "}\n\ndata: {"delta":{"te',
      'xt":"calls"}}\n\n',
      "data: [DONE]\n\n",
    ]),
    (text) => updates.push(text),
  );

  assert.deepEqual(updates, ["It ", "It calls", "It calls"]);
});

test("event stream errors reject after reporting earlier text", async () => {
  const updates = [];
  await assert.rejects(
    readChatResponse(
      streamResponse([
        'data: {"text":"partial"}\n\n',
        'event: error\ndata: {"error":"agent crashed"}\n\n',
      ]),
      (text) => updates.push(text),
    ),
    /agent crashed/,
  );
  assert.deepEqual(updates, ["partial"]);
});

const SOURCE = {
  definitions: [
    {
      node_id: "4:abc:12",
      name: "Session.send",
      kind: "function",
      file_path: "src/sessions.py",
      start_line: 10,
      end_line: 42,
      tokens: 312,
    },
  ],
  tokens_used: 312,
  token_limit: 8000,
  limit_reached: false,
};

async function readJson(payload) {
  const updates = [];
  await readChatResponse(
    {
      headers: { get: () => "application/json" },
      json: async () => payload,
    },
    (text, source) => updates.push([text, source]),
  );
  return updates;
}

test("JSON chat responses report the opened definitions with the answer", async () => {
  const updates = await readJson({ response: "It retries.", source: SOURCE });

  assert.equal(updates.length, 1);
  assert.equal(updates[0][0], "It retries.");
  assert.deepEqual(updates[0][1].definitions, [
    {
      key: "4:abc:12",
      nodeId: "4:abc:12",
      name: "Session.send",
      kind: "function",
      lines: null,
      location: "src/sessions.py:10",
    },
  ]);
});

test("missing or malformed source keeps the answer and claims nothing", async () => {
  const malformed = [
    undefined,
    null,
    "source",
    {},
    { ...SOURCE, definitions: null },
    { ...SOURCE, definitions: [null] },
    { ...SOURCE, definitions: [{ ...SOURCE.definitions[0], node_id: 12 }] },
    { ...SOURCE, definitions: [{ ...SOURCE.definitions[0], kind: undefined }] },
    { ...SOURCE, tokens_used: "312" },
    { ...SOURCE, limit_reached: undefined },
  ];
  for (const source of malformed) {
    assert.deepEqual(await readJson({ response: "Answer.", source }), [
      ["Answer.", null],
    ]);
  }
});
