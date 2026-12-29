import assert from "node:assert/strict";
import { after, afterEach, before, test } from "node:test";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import { resolveAnswerClient } from "./handoff.js";

let server;
const components = {};

before(async () => {
  server = await createServer({
    appType: "custom",
    logLevel: "error",
    optimizeDeps: { noDiscovery: true },
    server: { hmr: false, middlewareMode: true, watch: null, ws: false },
  });
  for (const name of ["AnswerClientPanel"]) {
    const module = await server.ssrLoadModule(`/src/features/chat/${name}.jsx`);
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
  assert.match(claude, /in a Terminal window, where you approve.*to Anthropic/);
  assert.doesNotMatch(claude, SETUP);
});

test("the desktop panel says what a client that is not ready needs", () => {
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  for (const [state, choice, expected] of [
    ["missing", "codex", /href="https:\/\/developers\.openai\.com\/codex\/cli".*Install Codex/],
    ["missing", "claude", /href="https:\/\/code\.claude\.com\/docs\/en\/setup".*Install Claude Code/],
    ["signed_out", "codex", /<code>codex login<\/code>.*ChatGPT account/],
    ["signed_out", "claude", /<code>claude<\/code>.*Claude account/],
    ["unsupported", "codex", /does not work with CodeGraph.*Update it/],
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

test("outside the desktop app a client is still connected with a setup code", () => {
  const status = { ...desktopStatus(), desktopClients: null };
  const html = panel(status);
  assert.match(html, /Codex is not paired/);
  assert.match(html, /app\.pairing pair codex/);
  assert.match(html, /Setup code for Codex/);
  assert.match(html, /Refresh pairing/);
});
