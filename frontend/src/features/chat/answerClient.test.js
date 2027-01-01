import assert from "node:assert/strict";
import { after, afterEach, before, test } from "node:test";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { startTestServer } from "../../shared/testServer.js";
import { cancelWarning, resolveAnswerClient } from "./handoff.js";

let server;
const components = {};

before(async () => {
  server = await startTestServer();
  for (const name of ["AnswerClientPanel", "ChatComposer", "HandoffPending"]) {
    const module = await server.load(`/src/features/chat/${name}.jsx`);
    components[name] = module.default;
  }
});

after(() => server?.close());
afterEach(() => delete globalThis.__CODEGRAPH_DESKTOP__);

const NOT_CONNECTED = { codex: false, claude: false };

const render = (name, props) =>
  renderToStaticMarkup(createElement(components[name], props))
    .replace(/<(style|svg)[^>]*>.*?<\/\1>/gs, "")
    .replaceAll("&#x27;", "'");

function answerClientFor(status, fields) {
  return {
    ...resolveAnswerClient(fields?.choice ?? null, status, NOT_CONNECTED),
    status,
    statusError: "",
    isChecking: false,
    connected: NOT_CONNECTED,
    ...fields,
  };
}

const desktopStatus = (codex, claude) => ({
  paired: { codex: false, claude: false },
  desktopClients: { codex, claude },
  paidApi: false,
  embeddingMode: "local",
});

const panel = (status, fields) =>
  render("AnswerClientPanel", { answerClient: answerClientFor(status, fields) });

const composer = (status, fields) =>
  render("ChatComposer", {
    chat: { answerClient: answerClientFor(status, fields), input: "Why?" },
    repository: { activeRepo: "owner/repo", isRepositoryReady: true },
  });

const SETUP = /setup code|Agents menu|pair|companion|>Connect|>Copy/i;

test("the desktop panel needs no setup for a ready client", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  const codex = panel(desktopStatus("ready", "missing"));
  assert.match(codex, /Codex is ready/);
  assert.match(codex, /Not installed/);
  assert.match(codex, /runs Codex inside CodeGraph.*to OpenAI/);
  assert.doesNotMatch(codex, SETUP);

  const claude = panel(desktopStatus("missing", "ready"));
  assert.match(claude, /Claude Code is ready/);
  assert.match(
    claude,
    /terminal inside CodeGraph\. It uses CodeGraph's tools for that question without asking you, and sends .*to Anthropic/,
  );
  assert.doesNotMatch(claude, /you approve/);
  assert.doesNotMatch(claude, SETUP);
});

test("the desktop panel says what a client that is not ready needs", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  for (const [state, choice, expected] of [
    ["missing", "codex", /href="https:\/\/developers\.openai\.com\/codex\/cli".*Install Codex/],
    ["missing", "claude", /href="https:\/\/code\.claude\.com\/docs\/en\/setup".*Install Claude Code/],
    ["signed_out", "codex", /<code>codex login<\/code>.*ChatGPT account/],
    ["signed_out", "claude", /<code>claude auth login<\/code>.*Claude Pro, Max/],
    ["unsupported", "codex", /subscription sign-in or an update.*API keys.*<code>codex login<\/code>.*ChatGPT account.*too old.*developers\.openai/],
    ["unsupported", "claude", /API keys.*<code>claude auth login<\/code>.*Claude Pro, Max, Team or Enterprise plan.*too old.*code\.claude/],
    ["unknown", "claude", /Could not check Claude Code.*Check again/],
  ]) {
    const html = panel(desktopStatus(state, state), { choice });
    assert.match(html, expected);
    assert.doesNotMatch(html, SETUP);
  }
});

test("the desktop panel shows a check in progress and one that failed", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  assert.match(panel(null, { isChecking: true }), /Looking for Codex and Claude Code/);
  const failed = panel(null, { statusError: "Could not reach the CodeGraph server" });
  assert.match(failed, /Could not reach the CodeGraph server/);
  assert.match(failed, /<button type="button"[^>]*>Check again/);
});

test("sending in the desktop app names what it starts, and needs a ready client", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  const codex = composer(desktopStatus("ready", "ready"));
  assert.match(codex, /<button type="submit" class[^>]*>Ask Codex/);
  assert.match(codex, /Runs Codex in CodeGraph and uses your ChatGPT plan/);

  const claude = composer(desktopStatus("ready", "ready"), { choice: "claude" });
  assert.match(claude, /<button type="submit" class[^>]*>Ask Claude Code/);
  assert.match(claude, /Runs Claude Code in CodeGraph and uses your Claude plan/);

  const signedOut = composer(desktopStatus("signed_out", "missing"));
  assert.match(signedOut, /<button type="submit" disabled=""/);
  assert.match(signedOut, /Codex is not ready yet/);
});

test("waiting and stopping describe where the desktop client runs", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  const pending = (client) =>
    render("HandoffPending", { handoff: { client, expiresAt: Date.now() } });
  assert.match(pending("codex"), /working inside CodeGraph/);
  assert.match(pending("claude"), /Claude Code runs in a terminal below/);
  assert.match(pending("claude"), /CodeGraph's tools for this question without asking/);
  assert.match(pending("claude"), /trust its folder the first time.*answer there/);
  assert.doesNotMatch(pending("codex"), /without asking|trust/);
  assert.doesNotMatch(pending("claude"), /role="group"/);
  for (const client of ["codex", "claude"]) {
    assert.match(cancelWarning(client), /may still be running in CodeGraph/);
    assert.doesNotMatch(pending(client), /Terminal window/);
  }
});

test("a question's terminal is labelled and can be resized", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  const terminal = { signal: new AbortController().signal, exchange: () => {} };
  const html = render("HandoffPending", {
    handoff: { client: "claude", expiresAt: Date.now(), terminal },
  });
  assert.match(html, /role="group" aria-label="Claude Code terminal"/);
  assert.match(html, /style="height:360px"/);
  assert.match(html, /aria-label="Make the terminal larger"/);
  assert.match(html, /Shift \+ Esc leaves it/);
});

test("outside the desktop app a client is still connected with a setup code", () => {
  const status = { ...desktopStatus(), desktopClients: null };
  const html = panel(status);
  assert.match(html, /Codex is not paired/);
  assert.match(html, /app\.pairing pair codex/);
  assert.match(html, /Setup code for Codex/);
  assert.match(html, /Refresh pairing/);
  assert.match(composer(status), /Connect Codex above to ask questions/);
  assert.match(cancelWarning("codex"), /companion's terminal/);

  // A client there still asks before it uses CodeGraph's tools.
  const claude = panel(status, { choice: "claude" });
  assert.match(claude, /check what you approve in the terminal/);
  const pending = render("HandoffPending", {
    handoff: { client: "claude", expiresAt: Date.now() },
  });
  assert.match(pending, /sign in or approve its CodeGraph tools there/);
  assert.doesNotMatch(claude + pending, /without asking/);
});
