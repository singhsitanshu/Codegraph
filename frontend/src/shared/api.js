import { resolveApiBase } from "./apiBase.js";
import { isDesktop } from "./desktop.js";

// import.meta.env is undefined outside Vite (for example under node --test).
export const API_BASE = resolveApiBase(import.meta.env);

function formatErrorDetail(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => item?.msg ?? item?.message ?? String(item))
      .join("; ");
  }
  return detail?.message ?? null;
}

export async function responseError(response, fallback) {
  try {
    const payload = await response.json();
    return (
      formatErrorDetail(payload.detail) ??
      formatErrorDetail(payload.error) ??
      `${fallback} (${response.status})`
    );
  } catch {
    return `${fallback} (${response.status})`;
  }
}

export function repositoryUrlFromInput(repositoryInput) {
  const normalized = repositoryInput.trim();
  if (/^https?:\/\//i.test(normalized)) return normalized;
  return `https://github.com/${normalized.replace(/^\/+|\/+$/g, "")}`;
}

export async function ingestRepository(
  repositoryInput,
  { onProgress, signal, fetchImpl = fetch } = {},
) {
  const response = await fetchImpl(`${API_BASE}/api/ingest-repo`, {
    method: "POST",
    headers: {
      Accept: "application/x-ndjson",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ url: repositoryUrlFromInput(repositoryInput) }),
    signal,
  });
  if (!response.ok) {
    throw new Error(await responseError(response, "Repository ingestion failed"));
  }
  if (!response.body) {
    throw new Error("This browser cannot stream repository ingestion progress");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let finalPayload = null;

  const processLine = (line) => {
    if (!line.trim()) return;
    let payload;
    try {
      payload = JSON.parse(line);
    } catch {
      throw new Error("Repository ingestion returned malformed progress data");
    }
    if (typeof payload.progress === "number") {
      onProgress?.(payload);
    }
    if (payload.error) {
      throw new Error(payload.error);
    }
    if (payload.progress === 100) {
      finalPayload = payload;
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() ?? "";
    lines.forEach(processLine);
    if (done) break;
  }
  processLine(buffer);

  if (
    typeof finalPayload?.repo_name !== "string" ||
    !finalPayload.repo_name.trim()
  ) {
    throw new Error("Repository ingestion returned no repository name");
  }
  return finalPayload;
}

export async function fetchRepositoryGraph(repoName, fetchImpl = fetch) {
  if (!repoName?.trim()) {
    return { nodes: [], edges: [] };
  }

  const query = new URLSearchParams({ repo_name: repoName });
  const response = await fetchImpl(`${API_BASE}/api/graph?${query}`, {
    headers: { Accept: "application/json" },
  });
  if (!response.ok) {
    throw new Error(await responseError(response, "Graph request failed"));
  }
  return response.json();
}

// Loads a definition's source, or only `lines` ({ start, end }, inclusive) when
// the node is a file.
export async function fetchNodeCode(
  nodeId,
  repoName,
  { lines, signal, fetchImpl = fetch } = {},
) {
  const normalizedNodeId = nodeId?.trim();
  const normalizedRepoName = repoName?.trim();
  if (!normalizedNodeId || !normalizedRepoName) {
    throw new Error("A definition and repository are required to load source code");
  }

  const query = new URLSearchParams({ repo_name: normalizedRepoName });
  if (lines) {
    query.set("start_line", lines.start);
    query.set("end_line", lines.end);
  }
  const response = await fetchImpl(
    `${API_BASE}/api/node/${encodeURIComponent(normalizedNodeId)}/code?${query}`,
    {
      headers: { Accept: "application/json" },
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(await responseError(response, "Source code request failed"));
  }
  return response.json();
}

export async function deleteRepository(repoName, fetchImpl = fetch) {
  const normalizedRepoName = repoName?.trim();
  if (!normalizedRepoName) {
    throw new Error("Select a repository before deleting it");
  }

  const response = await fetchImpl(
    `${API_BASE}/api/repositories/${encodeURIComponent(normalizedRepoName)}`,
    {
      method: "DELETE",
      headers: { Accept: "application/json" },
    },
  );
  if (!response.ok) {
    throw new Error(await responseError(response, "Repository deletion failed"));
  }
  return response.json();
}

// The repositories the desktop app kept from earlier sessions.
export async function fetchSavedRepositories(fetchImpl = fetch) {
  const response = await fetchImpl(`${API_BASE}/api/desktop/repositories`, {
    headers: { Accept: "application/json" },
  });
  if (!response.ok) {
    throw new Error(await responseError(response, "Could not list repositories"));
  }
  const payload = await response.json();
  if (!Array.isArray(payload?.repositories)) {
    throw new Error("Could not list repositories");
  }
  return payload.repositories.filter((name) => typeof name === "string" && name);
}

// The desktop app keeps repositories, so there it does nothing.
export function cleanupRepositoryOnUnload(repoName, fetchImpl = fetch) {
  if (isDesktop()) return null;
  const normalizedRepoName = repoName?.trim();
  if (!normalizedRepoName) return null;

  return fetchImpl("/api/repo", {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repo_name: normalizedRepoName }),
    keepalive: true,
  });
}

export async function requestChat(
  message,
  repoName,
  { signal, fetchImpl = fetch } = {},
) {
  if (!repoName?.trim()) {
    throw new Error("Ingest a repository before starting a chat");
  }

  const response = await fetchImpl(`${API_BASE}/api/chat`, {
    method: "POST",
    headers: {
      Accept: "application/json, text/event-stream",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ message, repo_name: repoName }),
    signal,
  });
  if (!response.ok) {
    throw new Error(await responseError(response, "Chat request failed"));
  }
  return response;
}

async function requestHandoff(
  path,
  body,
  fallback,
  { signal, keepalive, fetchImpl = fetch } = {},
) {
  const response = await fetchImpl(`${API_BASE}/api/handoff${path}`, {
    method: body ? "POST" : "GET",
    headers: {
      Accept: "application/json",
      ...(body && { "Content-Type": "application/json" }),
    },
    ...(body && { body: JSON.stringify(body) }),
    signal,
    keepalive,
  });
  if (!response.ok) {
    // The status tells a poll whether trying again can help.
    throw Object.assign(new Error(await responseError(response, fallback)), {
      status: response.status,
    });
  }
  return response;
}

const SEMANTIC_MODES = ["openai", "local"];
const READINESS = ["ready", "missing", "signed_out", "unsupported"];

const readiness = (value) => (READINESS.includes(value) ? value : "unknown");

// Which clients are paired with CodeGraph, whether the server's paid API
// features are on, and what search can compare meaning with ("lexical" for
// nothing). Anything the server does not clearly confirm counts as off. Only the
// desktop app looks for the clients installed on this Mac.
export async function fetchHandoffStatus(options) {
  const response = await requestHandoff(
    "/status",
    null,
    isDesktop() ? "Could not check Codex and Claude Code" : "Could not check pairing",
    options,
  );
  const payload = await response.json();
  return {
    paired: {
      codex: payload?.paired?.codex === true,
      claude: payload?.paired?.claude === true,
    },
    desktopClients: isDesktop()
      ? {
          codex: readiness(payload?.desktop_clients?.codex),
          claude: readiness(payload?.desktop_clients?.claude),
        }
      : null,
    paidApi: payload?.paid_api === true,
    embeddingMode: SEMANTIC_MODES.includes(payload?.embedding_mode)
      ? payload.embedding_mode
      : "lexical",
  };
}

// Trades the code the companion printed for the token that lets this page open
// the client. The token is a secret: keep it in memory only.
export async function connectCompanion({ client, code }, options) {
  const response = await requestHandoff(
    "/connect",
    { client, code },
    "Could not connect",
    options,
  );
  const token = (await response.json())?.launch_token;
  if (typeof token !== "string" || !token) {
    throw new Error("The server did not confirm the connection");
  }
  return token;
}

// The desktop app starts the client itself, on the first poll. Elsewhere a
// companion does, so the launch token is always sent: without one the server
// would wait for a client that nothing opens.
export async function createHandoff(
  { client, repoName, message, launchToken },
  options,
) {
  if (!repoName?.trim()) {
    throw new Error("Ingest a repository before starting a chat");
  }
  const startsClient = isDesktop();
  if (!startsClient && !launchToken) {
    throw new Error("Connect the client before asking a question");
  }
  const response = await requestHandoff(
    "",
    {
      client,
      repo_name: repoName,
      message,
      ...(!startsClient && { launch_token: launchToken }),
    },
    "Could not create the question",
    options,
  );
  return response.json();
}

export async function pollHandoff({ questionId, pollToken }, options) {
  const response = await requestHandoff(
    "/poll",
    { question_id: questionId, poll_token: pollToken },
    "Could not check for an answer",
    options,
  );
  return response.json();
}

const MAX_TERMINAL_OUTPUT = 1024 * 1024;

// Sends typed bytes to the terminal of a question that the desktop app runs, and
// returns the bytes it printed since the last call. Both can be empty.
export async function exchangeTerminal(
  { questionId, pollToken },
  { cols, rows, input },
  options,
) {
  const response = await requestHandoff(
    "/terminal",
    {
      question_id: questionId,
      poll_token: pollToken,
      cols,
      rows,
      input: btoa(String.fromCharCode(...input)),
    },
    "Could not reach the terminal",
    options,
  );
  const output = (await response.json())?.output;
  if (typeof output !== "string" || output.length > (MAX_TERMINAL_OUTPUT * 4) / 3 + 4) {
    throw new Error("The terminal returned unusable output");
  }
  return Uint8Array.from(atob(output), (character) => character.charCodeAt(0));
}

// Kept alive so that closing the page can still cancel the question.
export async function cancelHandoff({ questionId, pollToken }, options) {
  await requestHandoff(
    "/cancel",
    { question_id: questionId, poll_token: pollToken },
    "Could not cancel the question",
    { keepalive: true, ...options },
  );
}
