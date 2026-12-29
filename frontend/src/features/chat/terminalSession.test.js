import assert from "node:assert/strict";
import test from "node:test";

import { exchangeTerminal } from "../../shared/api.js";
import { blockUnsafeSequences, boundedSize, pastedText } from "./terminalSafety.js";
import {
  MAX_INPUT_BYTES,
  MAX_WAITING_BYTES,
  createTerminalSession,
} from "./terminalSession.js";

const encode = (text) => new TextEncoder().encode(text);
const decode = (bytes) => new TextDecoder().decode(bytes);

// Runs a session until `replies` are used up. A reply is output, an error, or a
// function that gives either and can type meanwhile.
async function run(replies, { typed = [], write = async () => {} } = {}) {
  const controller = new AbortController();
  const result = { sent: [], screen: "", notices: [], waits: [], controller };
  let isBusy = false;
  const session = createTerminalSession({
    signal: controller.signal,
    getSize: () => ({ cols: 80, rows: 24 }),
    onNotice: (notice) => result.notices.push(notice),
    write: async (output) => {
      result.screen += decode(output);
      return write(controller);
    },
    wait: async (ms) => {
      result.waits.push(ms);
      if (result.sent.length === replies.length) controller.abort();
    },
    exchange: async ({ cols, rows, input }) => {
      assert.equal(isBusy, false, "one request at a time");
      assert.deepEqual([cols, rows], [80, 24]);
      isBusy = true;
      let reply = replies[result.sent.length];
      result.sent.push(decode(input));
      await new Promise(setImmediate);
      isBusy = false;
      if (typeof reply === "function") reply = reply(session, controller);
      if (reply instanceof Error) throw reply;
      return encode(reply);
    },
  });
  typed.forEach((text) => session.send(encode(text)));
  await session.run();
  session.send(encode("too late"));
  return result;
}

test("typed text goes out once and idle requests are empty", async () => {
  const result = await run(["a", "", "b"], { typed: ["y", "\r"] });
  assert.deepEqual(result.sent, ["y\r", "", ""]);
  assert.equal(result.screen, "ab");
  assert.deepEqual(new Set(result.waits), new Set([100]));
});

test("text that may have arrived is never sent again, nor what followed it", async () => {
  const result = await run(
    [
      (session) => {
        session.send(encode("\r"));
        return new TypeError("offline");
      },
      "",
      "",
    ],
    { typed: ["2"] },
  );
  assert.deepEqual(result.sent, ["2", "", ""]);
  assert.match(result.notices[0], /Reconnecting/);
  assert.match(result.notices[1], /may not have arrived/);
  assert.equal(result.waits[1], 1_000);
});

test("a terminal that stays out of reach is given up", async () => {
  const result = await run(Array(20).fill(new Error("gone")));
  assert.equal(result.sent.length, 10);
  assert.match(result.notices.at(-1), /cannot be reached/);
});

test("each request and the waiting text are bounded", async () => {
  const paste = `\u001b[200~${"x".repeat(MAX_INPUT_BYTES - 12)}\u001b[201~`;
  const result = await run(["", "", ""], { typed: ["a", "b", paste, "\r"] });
  assert.deepEqual(result.sent, ["ab", paste, "\r"]);

  const refused = await run([""], { typed: ["a", `${paste}x`, "b"] });
  assert.deepEqual(refused.sent, ["ab"]);
  assert.match(refused.notices[0], /none of it was entered/);

  const count = MAX_WAITING_BYTES / MAX_INPUT_BYTES;
  const full = await run(Array(count + 1).fill(""), { typed: Array(count + 1).fill(paste) });
  assert.equal(full.sent.filter(Boolean).length, count);
  assert.match(full.notices[0], /none of it was entered/);
});

test("the session ends at once when the question does", async () => {
  const stuck = () => new Promise(() => {});
  // While a request is on its way, and while output is being shown.
  const controller = new AbortController();
  let requestSignal;
  const session = createTerminalSession({
    signal: controller.signal,
    getSize: () => ({}),
    onNotice: () => assert.fail("no notice expected"),
    wait: async () => {},
    exchange: (_request, { signal }) => {
      requestSignal = signal;
      setImmediate(() => controller.abort());
      return stuck();
    },
  });
  await session.run();
  assert.equal(requestSignal.aborted, true);

  const shown = await run(["a", "b"], {
    write: (inner) => {
      setImmediate(() => inner.abort());
      return stuck();
    },
  });
  assert.deepEqual(shown.sent, [""]);
});

test("terminal bytes cross the API as base64", async () => {
  let call;
  const reply = (payload) => ({
    fetchImpl: async (url, init) => {
      call = [new URL(url).pathname, init.method, JSON.parse(init.body)];
      return { ok: true, json: async () => payload };
    },
  });
  const credentials = { questionId: "q-1", pollToken: "secret" };
  const request = { cols: 80, rows: 24, input: Uint8Array.of(0, 27, 255) };

  assert.deepEqual(
    await exchangeTerminal(credentials, request, reply({ output: "4oKs/w==" })),
    Uint8Array.of(0xe2, 0x82, 0xac, 0xff),
  );
  assert.deepEqual(call, [
    "/api/handoff/terminal",
    "POST",
    { question_id: "q-1", poll_token: "secret", cols: 80, rows: 24, input: "ABv/" },
  ]);
  const idle = { ...request, input: new Uint8Array() };
  assert.equal((await exchangeTerminal(credentials, idle, reply({ output: "" }))).length, 0);
  assert.equal(call[2].input, "");
  for (const payload of [{}, null, { output: "A".repeat(2_000_000) }]) {
    await assert.rejects(
      exchangeTerminal(credentials, idle, reply(payload)),
      /unusable output/,
    );
  }
});

test("links and clipboard requests in the output are dropped", () => {
  const handlers = {};
  blockUnsafeSequences({ registerOscHandler: (id, handle) => (handlers[id] = handle) });
  assert.equal(handlers[8](";https://example.test"), true);
  assert.equal(handlers[52]("c;?"), true);
});

test("a paste cannot press Enter or contain escapes, and a hidden panel keeps the size", () => {
  assert.equal(pastedText("a\tb\r\nc\u001b[201~\u0003\u009bé"), "a b c[201~é");
  assert.equal(pastedText("code\n"), "code");
  assert.equal(pastedText("1\r2\n3\r\n\r\n"), "1 2 3");
  assert.equal(pastedText("\r\n"), "");
  assert.equal(boundedSize({ cols: 2, rows: 30 }), null);
  assert.equal(boundedSize({ cols: NaN, rows: NaN }), null);
  assert.equal(boundedSize(undefined), null);
  assert.deepEqual(boundedSize({ cols: 90, rows: 28 }), { cols: 90, rows: 28 });
  assert.deepEqual(boundedSize({ cols: 900, rows: 280 }), { cols: 300, rows: 100 });
});
