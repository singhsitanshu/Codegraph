import assert from "node:assert/strict";
import { after, afterEach, beforeEach, mock, test } from "node:test";

import { JSDOM } from "jsdom";
import { act, createElement } from "react";

const { window } = new JSDOM("", { url: "http://127.0.0.1:48737/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
// After the globals, which React DOM reads when it loads.
const { createRoot } = await import("react-dom/client");
const { default: useChat } = await import("./useChat.js");

let root;
let chat;
let clients;
let requests;
let poll;

const json = (payload, status = 200) => ({
  ok: status < 400,
  status,
  json: async () => payload,
});

beforeEach(async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  clients = { codex: "ready", claude: "ready" };
  requests = [];
  poll = () => json({ status: "answered", response: "Because.", source: null });
  mock.method(globalThis, "fetch", async (url, init) => {
    const path = new URL(url).pathname.replace("/api/handoff", "");
    requests.push(path);
    if (path === "/status") return json({ paired: {}, desktop_clients: clients, paid_api: true });
    if (path === "/poll") return poll(JSON.parse(init.body));
    if (path === "/terminal") return json({ output: "" });
    return json({ question_id: "q-1", poll_token: "secret", expires_in: 60 });
  });
});

afterEach(async () => {
  await act(async () => root.unmount());
  mock.timers.reset();
  mock.restoreAll();
  delete globalThis.__CODEGRAPH_DESKTOP__;
});

after(() => window.close());

const settle = () => act(async () => new Promise(setImmediate));
const pass = async (ms) => {
  await act(async () => mock.timers.tick(ms));
  await settle();
};
const focus = async () => {
  await act(async () => window.dispatchEvent(new window.Event("focus")));
  await settle();
};
const checks = () => requests.filter((path) => path === "/status").length;
const answerer = () => [chat.answerClient.selected, chat.answerClient.canAsk];

async function open() {
  function Page() {
    chat = useChat();
    return null;
  }
  root = createRoot(window.document.createElement("div"));
  await act(async () => root.render(createElement(Page)));
  await settle();
}

async function ask() {
  await act(async () => chat.setInput("Why?"));
  await act(async () => {
    chat.sendMessage({ preventDefault() {} }, "owner/repo");
  });
  await settle();
}

test("coming back checks again, and once more after the server's cache expired", async () => {
  clients = { codex: "missing", claude: "signed_out" };
  await open();
  await pass(60_000);
  assert.equal(checks(), 1, "opening the page does not repeat the check");

  await focus();
  assert.equal(checks(), 2);
  assert.equal(chat.answerClient.willCheckAgain, true);
  await pass(10_000);
  assert.equal(checks(), 2);
  clients = { codex: "missing", claude: "ready" };
  await pass(500);
  assert.equal(checks(), 3);
  assert.deepEqual(answerer(), ["claude", true]);

  await focus();
  await pass(60_000);
  assert.equal(checks(), 3);
});

test("a client that stays unavailable is not checked in a loop", async () => {
  clients = { codex: "signed_out", claude: "missing" };
  await open();
  await act(async () => chat.answerClient.checkAgain());
  await settle();
  for (let i = 0; i < 10; i += 1) await pass(10_500);
  assert.equal(checks(), 3);
  assert.equal(chat.answerClient.willCheckAgain, false);
});

test("a ready client is not checked twice, and stays selected", async () => {
  clients = { codex: "missing", claude: "ready" };
  await open();
  clients = { codex: "ready", claude: "ready" };
  await act(async () => chat.answerClient.checkAgain());
  await pass(60_000);
  assert.equal(checks(), 2);
  assert.deepEqual(answerer(), ["claude", true]);
  await act(async () => chat.answerClient.select("codex"));
  assert.deepEqual(answerer(), ["codex", true]);
});

test("a client that closes early gives advice, not the server's text", async () => {
  for (const client of ["codex", "claude"]) {
    await open();
    await act(async () => chat.answerClient.select(client));
    poll = () => json({ detail: "raw \u001b[31mterminal output" }, 409);
    await ask();
    const { content, handoff } = chat.messages.at(-1);
    assert.match(content, /closed before it answered.*Answer with.*ask again/);
    assert.equal(handoff, null);
    assert.doesNotMatch(content + chat.chatError, /raw|terminal output/);
    assert.equal(checks(), 2);
    assert.equal(chat.streaming, false);
    if (client === "codex") {
      await act(async () => root.unmount());
      requests = [];
    }
  }
});

test("only Claude gets a terminal, which ends with the question", async () => {
  await open();
  poll = () => json({ status: "pending" });
  await ask();
  assert.equal(chat.messages.at(-1).handoff.terminal, undefined);
  await act(async () => chat.stopStreaming());
  await settle();
  assert.equal(chat.messages.at(-1).content, "Question stopped.");

  await act(async () => chat.answerClient.select("claude"));
  await ask();
  const { terminal } = chat.messages.at(-1).handoff;
  assert.equal(terminal.signal.aborted, false);
  await act(async () => chat.stopStreaming());
  await settle();
  assert.equal(terminal.signal.aborted, true);
  assert.equal(chat.messages.at(-1).handoff, null);
});
