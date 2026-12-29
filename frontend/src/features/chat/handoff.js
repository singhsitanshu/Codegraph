import {
  API_BASE,
  cancelHandoff,
  createHandoff,
  exchangeTerminal,
  pollHandoff,
} from "../../shared/api.js";
import { isDesktop } from "../../shared/desktop.js";

// Clients the user runs and signs in to themselves. Choosing the model happens
// inside the client too, so the dashboard offers neither.
export const CLIENTS = {
  codex: { label: "Codex", account: "ChatGPT", provider: "OpenAI" },
  claude: { label: "Claude Code", account: "Claude", provider: "Anthropic" },
};

// Chat through the server's own paid API keys.
export const API_CHAT = "api";

const POLL_INTERVAL_MS = 2_000;
const POLL_TIMEOUT_MS = 15_000;
const CREATION_GRACE_MS = 5_000;
const CANCEL_TIMEOUT_MS = 4_000;
const CANCEL_RETRY_MS = 500;

export const clientLabel = (id) => CLIENTS[id]?.label ?? "API chat";

// Commands for the backend's terminal. They assume port 8000 unless told.
export function setupCommands(client, apiBase = API_BASE) {
  const { port } = new URL(apiBase);
  const option = port && port !== "8000" ? ` --port ${port}` : "";
  return {
    pair: `python -m app.pairing pair ${client}${option}`,
    connect: `python -m app.pairing connect ${client}${option}`,
  };
}

// The first client on this Mac that can answer now, or null. Only the desktop app
// reports them.
export const readyClient = (status) =>
  Object.keys(CLIENTS).find((id) => status?.desktopClients?.[id] === "ready") ?? null;

// Without a ready client, one that is installed needs the least work.
const defaultDesktopClient = (status) =>
  readyClient(status) ??
  Object.keys(CLIENTS).find((id) => status.desktopClients[id] !== "missing") ??
  "codex";

// Who answers the next question. The paid API is used only when the user picked
// it and the server offers it: nothing else ever selects it.
export function resolveAnswerClient(choice, status, connected) {
  if (choice === API_CHAT && status?.paidApi) {
    return { selected: API_CHAT, canAsk: true };
  }
  if (status?.desktopClients) {
    const selected = CLIENTS[choice] ? choice : defaultDesktopClient(status);
    return { selected, canAsk: status.desktopClients[selected] === "ready" };
  }
  const paired = status?.paired ?? {};
  const selected = CLIENTS[choice]
    ? choice
    : !paired.codex && paired.claude
      ? "claude"
      : "codex";
  return { selected, canAsk: connected[selected] === true };
}

// Waits between polls. Browsers slow the timers of hidden tabs, so coming back
// from the client's window ends the wait early.
function waitForNextPoll(signal) {
  const page = globalThis.document;
  return new Promise((resolve) => {
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      page?.removeEventListener("visibilitychange", finish);
      resolve();
    };
    const timer = setTimeout(finish, POLL_INTERVAL_MS);
    signal.addEventListener("abort", finish);
    page?.addEventListener("visibilitychange", finish);
  });
}

const canRetry = ({ status }) =>
  status === undefined || status === 408 || status === 429 || status >= 500;

const isUsableQuestion = (question) =>
  typeof question?.question_id === "string" &&
  question.question_id !== "" &&
  typeof question.poll_token === "string" &&
  question.poll_token !== "" &&
  Number.isFinite(question.expires_in);

const DEFAULT_API = {
  create: createHandoff,
  poll: pollHandoff,
  cancel: cancelHandoff,
  terminal: exchangeTerminal,
};

// The server's refusals that mean the launch token no longer works. They share
// status 409 with others, such as a companion that is busy, so only their text
// tells them apart.
const COMPANION_LOST = [
  "The companion is not connected; connect it again",
  "The companion disconnected before an answer was submitted",
  "The pairing changed; ask the question again",
  "Codex is not paired",
  "Claude is not paired",
];

export const isCompanionLost = (error) =>
  error?.status === 409 && COMPANION_LOST.includes(error.message);

// What to do after a desktop client closed. Fixed text, so that nothing the
// client printed can end up in the chat.
export function closedAdvice(client) {
  const label = clientLabel(client);
  const start = `${label} closed before it answered, and it was not started again. Check under “Answer with” that it is ready, then ask again.`;
  return client === "claude"
    ? `${start} In its terminal, allow CodeGraph's tools and leave ${label} open until the answer appears here.`
    : `${start} If it keeps happening, run \`${client}\` in Terminal to see whether it reports a problem, such as a usage limit.`;
}

export function cancelWarning(client) {
  const start = `Cancellation could not be confirmed. ${clientLabel(client)} may still be running`;
  return isDesktop()
    ? `${start} in CodeGraph.`
    : `${start}, so check the companion's terminal and close it there.`;
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Cancels a question, trying twice. Returns whether it is certainly over.
async function cancelQuestion(credentials, api, retryDelay) {
  for (const isRetry of [false, true]) {
    if (isRetry) await delay(retryDelay);
    try {
      await api.cancel(credentials, {
        signal: AbortSignal.timeout(CANCEL_TIMEOUT_MS),
      });
      return true;
    } catch (error) {
      // The server no longer has the question, so there is nothing to cancel.
      if (error.status === 404) return true;
    }
  }
  return false;
}

// Creates a question, which opens the client, and waits for its answer. Whatever
// ends the wait without an answer (stop, expiry, an error) also cancels the
// question. A client takes one question at a time, so this only ends once the
// cancellation is through and the next question can be asked, or after
// onCancelUnconfirmed when the client may still be working.
// The poll token never leaves this function, so it cannot be shown or stored.
// `onTerminal`, if given, gets the question's terminal once the client runs: a
// function that exchanges bytes with it, and a signal for when it is over.
export async function runHandoff({
  client,
  repoName,
  message,
  launchToken,
  signal,
  onCreated,
  onTerminal,
  onCancelUnconfirmed,
  api = DEFAULT_API,
  wait = waitForNextPoll,
  now = Date.now,
  retryDelay = CANCEL_RETRY_MS,
}) {
  signal.throwIfAborted();
  const label = clientLabel(client);
  const expiredError = () =>
    new Error(`The question expired before ${label} submitted an answer. Ask it again.`);

  const ended = new AbortController();
  let isTerminalShared = false;
  let credentials = null;
  let cancellation = null;
  // Runs as soon as the signal aborts, not after the current request, so that
  // it is still sent when the page is closing.
  const cancel = () => {
    if (credentials) {
      cancellation ??= cancelQuestion(credentials, api, retryDelay);
    }
    return cancellation;
  };

  // Counted from the request, so this page never expects a question to last
  // longer than the server keeps it.
  const requestedAt = now();
  // Not given the signal: aborting this request would lose the ID of a question
  // the server may already have created.
  const creation = api
    .create({ client, repoName, message, launchToken })
    .then((question) => {
      if (!isUsableQuestion(question)) {
        throw new Error("The server returned an unusable question");
      }
      credentials = {
        questionId: question.question_id,
        pollToken: question.poll_token,
      };
      // Also when it arrives long after the stop.
      if (signal.aborted) cancel();
      return requestedAt + question.expires_in * 1000;
    });

  const endQuestion = async () => {
    if (!credentials) {
      const isOver = await Promise.race([
        // A stopped request that got no reply may still have created one.
        creation.then(
          () => null,
          (error) => !signal.aborted || error.status !== undefined,
        ),
        delay(CREATION_GRACE_MS).then(() => false),
      ]);
      if (isOver !== null) return isOver;
    }
    return cancel();
  };

  let rejectAborted;
  const aborted = new Promise((_, reject) => {
    rejectAborted = () => {
      ended.abort();
      cancel();
      reject(signal.reason);
    };
    signal.addEventListener("abort", rejectAborted);
  });
  aborted.catch(() => {});

  try {
    const expiresAt = await Promise.race([creation, aborted]);
    signal.throwIfAborted();
    onCreated({ client, expiresAt });
    // The first poll goes out at once: the server opens the client only after it,
    // so a page that closed in the meantime opens nothing.
    while (true) {
      // Read before polling: an answer sent just before expiry still counts.
      const isExpired = now() >= expiresAt;
      let result = null;
      try {
        // Raced, because AbortSignal.any is missing from WebKit before macOS 14.4.
        result = await Promise.race([
          api.poll(credentials, { signal: AbortSignal.timeout(POLL_TIMEOUT_MS) }),
          aborted,
        ]);
      } catch (error) {
        signal.throwIfAborted();
        // The server may drop the question while this request is on its way.
        if (error.status === 404 && now() >= expiresAt) throw expiredError();
        // The server keeps the question but nobody works on it any more.
        if (error.status === 409) throw Object.assign(error, { isClientGone: true });
        if (!canRetry(error)) throw error;
      }
      signal.throwIfAborted();
      if (result?.status === "answered") {
        if (typeof result.response !== "string" || !result.response.trim()) {
          throw new Error(`${label} submitted an empty answer`);
        }
        return { response: result.response, source: result.source };
      }
      if (isExpired) throw expiredError();
      if (result && result.status !== "pending") {
        throw new Error("The question is no longer open. Ask it again.");
      }
      if (result && onTerminal && !isTerminalShared) {
        isTerminalShared = true;
        onTerminal({
          signal: ended.signal,
          exchange: async (request, options) => {
            ended.signal.throwIfAborted();
            return api.terminal(credentials, request, options);
          },
        });
      }
      await wait(signal);
      signal.throwIfAborted();
    }
  } catch (error) {
    ended.abort();
    if (!(await endQuestion())) onCancelUnconfirmed();
    throw error;
  } finally {
    ended.abort();
    signal.removeEventListener("abort", rejectAborted);
  }
}
