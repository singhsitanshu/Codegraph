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
