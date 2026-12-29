import assert from "node:assert/strict";
import test from "node:test";

import {
  cancelHandoff,
  connectCompanion,
  createHandoff,
  fetchHandoffStatus,
  pollHandoff,
} from "../../shared/api.js";
import {
  isCompanionLost,
  readyClient,
  resolveAnswerClient,
  runHandoff,
  setupCommands,
} from "./handoff.js";

const QUESTION = { question_id: "q-1", poll_token: "secret", expires_in: 60 };
const CREDENTIALS = { questionId: "q-1", pollToken: "secret" };
const httpError = (status) => Object.assign(new Error(`HTTP ${status}`), { status });

// Runs a handoff whose polls give `polls` in order; each wait takes 10 seconds.
function start(
  polls,
  { create = async () => QUESTION, onWait, pollTime = 0, cancel = async () => {} } = {},
) {
  const controller = new AbortController();
  const cancelled = [];
  const created = [];
  let isUnconfirmed = false;
  let time = 0;
  let pollCount = 0;
  const result = runHandoff({
    client: "codex",
    repoName: "owner/repo",
    message: "Why?",
    launchToken: "launch",
    signal: controller.signal,
    onCreated: (handoff) => created.push(handoff),
    onCancelUnconfirmed: () => (isUnconfirmed = true),
    retryDelay: 0,
    now: () => time,
    wait: async () => {
      time += 10_000;
      onWait?.(controller);
    },
    api: {
      create,
      poll: async () => {
        time += pollTime;
        const next = polls[Math.min(pollCount++, polls.length - 1)];
        if (next instanceof Error) throw next;
        return next;
      },
      cancel: async (credentials) => {
        cancelled.push(credentials);
        return cancel(cancelled.length);
      },
    },
  });
  return {
    result,
    controller,
    cancelled,
    created,
    polls: () => pollCount,
    isUnconfirmed: () => isUnconfirmed,
  };
}

const PENDING = { status: "pending" };
const ANSWERED = { status: "answered", response: "Because.", source: null };

test("an answer is returned after pending and temporary failures", async () => {
  const run = start([PENDING, new TypeError("offline"), httpError(503), ANSWERED]);
  assert.deepEqual(await run.result, { response: "Because.", source: null });
  assert.deepEqual(run.cancelled, []);
  assert.deepEqual(run.created, [
    { client: "codex", expiresAt: 60_000 },
  ]);
});

test("expiry cancels the question, but an answer in the last poll counts", async () => {
  const expired = start([PENDING]);
  await assert.rejects(expired.result, /expired before Codex/);
  assert.equal(expired.polls(), 7);
  assert.deepEqual(expired.cancelled, [CREDENTIALS]);

  const late = start([...Array(6).fill(PENDING), ANSWERED]);
  assert.equal((await late.result).response, "Because.");
});

test("a rejected poll, unknown status or empty answer ends the wait", async () => {
  for (const [reply, message] of [
    [httpError(404), /HTTP 404/],
    [httpError(409), /HTTP 409/],
    [{ status: "cancelled" }, /no longer open/],
    [{ status: "answered", response: " " }, /empty answer/],
  ]) {
    const run = start([reply]);
    await assert.rejects(run.result, message);
    assert.equal(run.polls(), 1);
    assert.deepEqual(run.cancelled, [CREDENTIALS]);
  }
});

test("stopping cancels the question once and polls no more", async () => {
  const run = start([PENDING], { onWait: (controller) => controller.abort() });
  await assert.rejects(run.result, { name: "AbortError" });
  assert.equal(run.polls(), 1);
  assert.deepEqual(run.cancelled, [CREDENTIALS]);
});

test("the terminal is shared once after the first pending poll, until the end", async () => {
  for (const [replies, stop] of [
    [[httpError(503), PENDING, PENDING, ANSWERED], false],
    [[PENDING, PENDING, httpError(409)], false],
    [[PENDING], true],
  ]) {
    const controller = new AbortController();
    const terminals = [];
    const requests = [];
    let polls = 0;
    const result = runHandoff({
      client: "claude",
      signal: controller.signal,
      onCreated: () => assert.equal(terminals.length, 0),
      onTerminal: (terminal) => {
        assert.equal(replies[polls - 1], PENDING);
        assert.deepEqual(Object.keys(terminal), ["signal", "exchange"]);
        terminals.push(terminal);
      },
      wait: async () => {
        if (!terminals.length) return;
        assert.equal(await terminals[0].exchange("input", "options"), "output");
        if (stop) {
          controller.abort();
          assert.equal(terminals[0].signal.aborted, true);
        }
      },
      api: {
        create: async () => QUESTION,
        poll: async () => {
          const reply = replies[Math.min(polls++, replies.length - 1)];
          if (reply instanceof Error) throw reply;
          return reply;
        },
        cancel: async () => {},
        terminal: async (...args) => {
          requests.push(args);
          return "output";
        },
      },
    });
    await result.catch(() => {});
    assert.equal(terminals.length, 1);
    assert.equal(terminals[0].signal.aborted, true);
    assert.deepEqual(requests[0], [CREDENTIALS, "input", "options"]);
    const sent = requests.length;
    await assert.rejects(terminals[0].exchange("late"), { name: "AbortError" });
    assert.equal(requests.length, sent);
  }
});

test("the first poll does not wait, because it opens the client", async () => {
  const run = start([ANSWERED], { onWait: () => assert.fail("waited first") });
  assert.equal((await run.result).response, "Because.");
});

test("stopping during creation still cancels the question that arrives", async () => {
  let finishCreation;
  const run = start([PENDING], {
    create: () => new Promise((resolve) => (finishCreation = resolve)),
  });
  run.controller.abort();
  finishCreation(QUESTION);
  await assert.rejects(run.result, { name: "AbortError" });
  assert.deepEqual(run.cancelled, [CREDENTIALS]);
  assert.deepEqual(run.created, []);
});

test("a stopped question ends only once its cancellation is through", async () => {
  const controller = new AbortController();
  let finishCancel;
  let isOver = false;
  const result = runHandoff({
    client: "codex",
    signal: controller.signal,
    onCreated: () => {},
    wait: async () => controller.abort(),
    api: {
      create: async () => QUESTION,
      cancel: () => new Promise((resolve) => (finishCancel = resolve)),
    },
  }).catch(() => (isOver = true));
  await new Promise(setImmediate);
  assert.equal(isOver, false);
  finishCancel();
  await result;
  assert.equal(isOver, true);
});

test("a failed cancellation is retried once, then reported", async () => {
  const stopWith = async (cancel) => {
    const run = start([PENDING], {
      cancel,
      onWait: (controller) => controller.abort(),
    });
    await assert.rejects(run.result, { name: "AbortError" });
    return [run.cancelled.length, run.isUnconfirmed()];
  };
  const fail = (error) => {
    throw error;
  };

  assert.deepEqual(await stopWith(() => {}), [1, false]);
  assert.deepEqual(
    await stopWith((attempt) => attempt === 1 && fail(httpError(503))),
    [2, false],
  );
  assert.deepEqual(await stopWith(() => fail(new TypeError("offline"))), [2, true]);
  // The question is already gone.
  assert.deepEqual(await stopWith(() => fail(httpError(404))), [1, false]);
});

test("stopping a creation that got no reply is reported", async () => {
  for (const [error, isUnconfirmed] of [
    [new TypeError("offline"), true],
    [httpError(409), false],
  ]) {
    let failCreation;
    const run = start([PENDING], {
      create: () => new Promise((_, reject) => (failCreation = reject)),
    });
    run.controller.abort();
    failCreation(error);
    await assert.rejects(run.result, { name: "AbortError" });
    assert.equal(run.isUnconfirmed(), isUnconfirmed);
  }
});

test("a question dropped while a poll was on its way has expired", async () => {
  // Each poll takes 15 seconds: the third starts at 50 and ends at 65.
  const run = start([PENDING, PENDING, httpError(404)], { pollTime: 15_000 });
  await assert.rejects(run.result, /expired before Codex/);
  assert.equal(run.polls(), 3);
});

test("a failure reported by the last poll is not called an expiry", async () => {
  const run = start([...Array(6).fill(PENDING), httpError(409)]);
  await assert.rejects(run.result, /HTTP 409/);
});

test("only a lost companion disconnects, not a busy one", () => {
  const refusal = (message, status = 409) =>
    isCompanionLost(Object.assign(new Error(message), { status }));

  assert.ok(refusal("The companion is not connected; connect it again"));
  assert.ok(refusal("The companion disconnected before an answer was submitted"));
  assert.ok(refusal("The pairing changed; ask the question again"));
  assert.ok(!refusal("The companion is still working on another question"));
  assert.ok(!refusal("The client closed before it submitted an answer"));
  assert.ok(!refusal("The companion is not connected; connect it again", 500));
});

test("a refused launch fails without polling or cancelling", async () => {
  const run = start([PENDING], {
    create: async () => {
      throw httpError(409);
    },
  });
  await assert.rejects(run.result, /HTTP 409/);
  assert.equal(run.polls(), 0);
  assert.deepEqual(run.cancelled, []);
});

test("the paid API is used only when chosen and offered", () => {
  const status = (codex, claude, paidApi) => ({ paired: { codex, claude }, paidApi });
  const none = { codex: false, claude: false };
  const both = { codex: true, claude: true };
  const resolve = (...args) => Object.values(resolveAnswerClient(...args));

  assert.deepEqual(resolve(null, null, none), ["codex", false]);
  assert.deepEqual(resolve(null, status(true, true, true), none), ["codex", false]);
  assert.deepEqual(resolve(null, status(false, true, true), both), ["claude", true]);
  assert.deepEqual(resolve("codex", status(false, true, true), none), ["codex", false]);
  assert.deepEqual(resolve("api", status(true, true, true), none), ["api", true]);
  assert.deepEqual(resolve("api", status(true, true, false), none), ["codex", false]);
});

test("the desktop app defaults to a ready client and respects a choice", () => {
  const status = (codex, claude) => ({
    paired: { codex: true, claude: true },
    desktopClients: { codex, claude },
    paidApi: true,
  });
  const none = { codex: false, claude: false };
  const resolve = (choice, ...clients) =>
    Object.values(resolveAnswerClient(choice, status(...clients), none));

  assert.deepEqual(resolve(null, "ready", "ready"), ["codex", true]);
  assert.deepEqual(resolve(null, "missing", "ready"), ["claude", true]);
  assert.deepEqual(resolve(null, "missing", "signed_out"), ["claude", false]);
  // Never the paid API, although the server offers it.
  assert.deepEqual(resolve(null, "missing", "missing"), ["codex", false]);
  assert.deepEqual(resolve("codex", "signed_out", "ready"), ["codex", false]);
  assert.deepEqual(resolve("claude", "ready", "unknown"), ["claude", false]);
  assert.deepEqual(resolve("api", "ready", "ready"), ["api", true]);

  assert.equal(readyClient(status("unsupported", "ready")), "claude");
  assert.equal(readyClient(status("unknown", "missing")), null);
  assert.equal(readyClient({ desktopClients: null }), null);
  assert.equal(readyClient(null), null);
});

test("the desktop app reports installed clients and needs no launch token", async (t) => {
  t.after(() => delete globalThis.__CODEGRAPH_DESKTOP__);
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  const clientsFor = async (desktop_clients) => {
    const fetchImpl = async () => ({ ok: true, json: async () => ({ desktop_clients }) });
    return (await fetchHandoffStatus({ fetchImpl })).desktopClients;
  };
  for (const state of ["ready", "missing", "signed_out", "unsupported", "unknown"]) {
    assert.deepEqual(await clientsFor({ codex: state, claude: "ready" }), {
      codex: state,
      claude: "ready",
    });
  }
  assert.deepEqual(await clientsFor({ codex: true, claude: "new" }), {
    codex: "unknown",
    claude: "unknown",
  });
  assert.deepEqual(await clientsFor(undefined), { codex: "unknown", claude: "unknown" });

  let body;
  await createHandoff(
    { client: "codex", repoName: "owner/repo", message: "Why?", launchToken: "old" },
    {
      fetchImpl: async (_url, init) => {
        body = JSON.parse(init.body);
        return { ok: true, json: async () => QUESTION };
      },
    },
  );
  assert.deepEqual(body, { client: "codex", repo_name: "owner/repo", message: "Why?" });
});

test("setup commands name the port only when it is not the default", () => {
  assert.deepEqual(setupCommands("codex", "http://localhost:8000"), {
    pair: "python -m app.pairing pair codex",
    connect: "python -m app.pairing connect codex",
  });
  assert.equal(
    setupCommands("claude", "http://localhost:9000").connect,
    "python -m app.pairing connect claude --port 9000",
  );
});

test("a question is never created without a launch token", async () => {
  await assert.rejects(
    createHandoff(
      { client: "codex", repoName: "owner/repo", message: "Why?" },
      { fetchImpl: () => assert.fail("no request expected") },
    ),
    /Connect the client/,
  );
});

test("handoff requests follow the API contract", async () => {
  const calls = [];
  const fetchImpl = async (url, { method, body, keepalive }) => {
    calls.push([method, new URL(url).pathname, body && JSON.parse(body), keepalive]);
    return {
      ok: true,
      json: async () => ({
        paired: { codex: true },
        paid_api: 1,
        embedding_mode: "local",
        launch_token: "launch",
      }),
    };
  };
  const body = { question_id: "q-1", poll_token: "secret" };

  assert.deepEqual(await fetchHandoffStatus({ fetchImpl }), {
    paired: { codex: true, claude: false },
    desktopClients: null,
    paidApi: false,
    embeddingMode: "local",
  });
  const launchToken = await connectCompanion(
    { client: "claude", code: "abc" },
    { fetchImpl },
  );
  await createHandoff(
    { client: "claude", repoName: "owner/repo", message: "Why?", launchToken },
    { fetchImpl },
  );
  await pollHandoff(CREDENTIALS, { fetchImpl });
  await cancelHandoff(CREDENTIALS, { fetchImpl });

  assert.deepEqual(calls, [
    ["GET", "/api/handoff/status", undefined, undefined],
    ["POST", "/api/handoff/connect", { client: "claude", code: "abc" }, undefined],
    [
      "POST",
      "/api/handoff",
      {
        client: "claude",
        repo_name: "owner/repo",
        message: "Why?",
        launch_token: "launch",
      },
      undefined,
    ],
    ["POST", "/api/handoff/poll", body, undefined],
    ["POST", "/api/handoff/cancel", body, true],
  ]);
});

test("search counts as lexical unless the server names a known mode", async () => {
  const modeFor = async (payload) => {
    const fetchImpl = async () => ({ ok: true, json: async () => payload });
    return (await fetchHandoffStatus({ fetchImpl })).embeddingMode;
  };
  assert.equal(await modeFor({ embedding_mode: "openai", paid_api: true }), "openai");
  assert.equal(await modeFor({ embedding_mode: "local" }), "local");
  for (const embedding_mode of ["lexical", "other", undefined]) {
    assert.equal(await modeFor({ embedding_mode, paid_api: true }), "lexical");
  }
});
