import assert from "node:assert/strict";
import test from "node:test";

import {
  cleanupRepositoryOnUnload,
  deleteRepository,
  fetchNodeCode,
  fetchRepositoryGraph,
  fetchSavedRepositories,
  ingestRepository,
  repositoryUrlFromInput,
  requestChat,
} from "./api.js";
import { DEFAULT_API_BASE, resolveApiBase } from "./apiBase.js";

function jsonResponse(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "application/json" },
    json: async () => payload,
  };
}

function ndjsonResponse(chunks, status = 200) {
  const encoder = new TextEncoder();
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "application/x-ndjson" },
    body: new ReadableStream({
      start(controller) {
        chunks.forEach((chunk) => controller.enqueue(encoder.encode(chunk)));
        controller.close();
      },
    }),
  };
}

test("repository input accepts owner/name shorthand", () => {
  assert.equal(
    repositoryUrlFromInput("psf/requests"),
    "https://github.com/psf/requests",
  );
});

test("ingestion result scopes graph and subsequent chat requests", async () => {
  const calls = [];
  const progressUpdates = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    if (url.endsWith("/api/ingest-repo")) {
      return ndjsonResponse([
        '{"status":"Downloading repository...","progress":10}\n',
        '{"status":"Parsing files (1/',
        '1)...","progress":80}\n{"status":"Repository ingestion complete.",',
        '"progress":100,"repo_name":"psf/requests"}\n',
      ]);
    }
    if (url.includes("/api/graph?")) {
      return jsonResponse({ nodes: [], edges: [] });
    }
    return jsonResponse({ response: "Scoped answer" });
  };

  const ingestion = await ingestRepository("psf/requests", {
    fetchImpl,
    onProgress: (update) => progressUpdates.push(update.progress),
  });
  await fetchRepositoryGraph(ingestion.repo_name, fetchImpl);
  await requestChat("What calls get?", ingestion.repo_name, { fetchImpl });

  assert.equal(calls.length, 3);
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    url: "https://github.com/psf/requests",
  });
  assert.deepEqual(progressUpdates, [10, 80, 100]);
  assert.equal(
    calls[1].url,
    "http://localhost:8000/api/graph?repo_name=psf%2Frequests",
  );
  assert.deepEqual(JSON.parse(calls[2].options.body), {
    message: "What calls get?",
    repo_name: "psf/requests",
  });
});

test("ingestion surfaces a streamed terminal error", async () => {
  const fetchImpl = async () =>
    ndjsonResponse([
      '{"status":"Downloading repository...","progress":10}\n',
      '{"status":"Repository ingestion failed.","progress":10,',
      '"error":"GitHub repository was not found"}\n',
    ]);

  await assert.rejects(
    ingestRepository("missing/repository", { fetchImpl }),
    /GitHub repository was not found/,
  );
});

test("an unscoped graph stays blank without making a request", async () => {
  let called = false;
  const graph = await fetchRepositoryGraph(null, async () => {
    called = true;
  });

  assert.deepEqual(graph, { nodes: [], edges: [] });
  assert.equal(called, false);
});

test("node source lookup encodes its graph ID and repository scope", async () => {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    return jsonResponse({
      code: "def send():\n    return True",
      file_path: "src/session.py",
      name: "send",
    });
  };

  const source = await fetchNodeCode("4:abc:12", "psf/requests", {
    fetchImpl,
  });

  assert.equal(source.name, "send");
  assert.equal(
    calls[0].url,
    "http://localhost:8000/api/node/4%3Aabc%3A12/code?repo_name=psf%2Frequests",
  );
  assert.equal(calls[0].options.headers.Accept, "application/json");
});

test("file excerpt lookup requests exactly its lines", async () => {
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    return jsonResponse({ code: "x = 1", file_path: "a.py", name: "a.py" });
  };

  await fetchNodeCode("4:abc:7", "psf/requests", {
    lines: { start: 10, end: 42 },
    fetchImpl,
  });

  assert.deepEqual(urls, [
    "http://localhost:8000/api/node/4%3Aabc%3A7/code?repo_name=psf%2Frequests&start_line=10&end_line=42",
  ]);
});

test("node source lookup requires active graph context", async () => {
  let called = false;

  await assert.rejects(
    fetchNodeCode("function-id", "", {
      fetchImpl: async () => {
        called = true;
      },
    }),
    /definition and repository are required/,
  );
  assert.equal(called, false);
});

test("repository deletion uses an encoded scoped DELETE request", async () => {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    return jsonResponse({ status: "success", repo_name: "psf/requests" });
  };

  const result = await deleteRepository("psf/requests", fetchImpl);

  assert.deepEqual(result, {
    status: "success",
    repo_name: "psf/requests",
  });
  assert.equal(
    calls[0].url,
    "http://localhost:8000/api/repositories/psf%2Frequests",
  );
  assert.equal(calls[0].options.method, "DELETE");
});

test("browser unload cleanup uses a same-origin keepalive request", async () => {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    return jsonResponse({ status: "success" });
  };

  await cleanupRepositoryOnUnload(" psf/requests ", fetchImpl);

  assert.equal(calls[0].url, "/api/repo");
  assert.deepEqual(calls[0].options, {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repo_name: "psf/requests" }),
    keepalive: true,
  });
});

test("chat is blocked locally without an ingested repository", async () => {
  let called = false;
  await assert.rejects(
    requestChat("What calls get?", "", {
      fetchImpl: async () => {
        called = true;
      },
    }),
    /Ingest a repository/,
  );
  assert.equal(called, false);
});

test("API base defaults to the local backend and accepts VITE_API_BASE", () => {
  assert.equal(resolveApiBase(undefined), DEFAULT_API_BASE);
  assert.equal(resolveApiBase({ VITE_API_BASE: "  " }), DEFAULT_API_BASE);
  assert.equal(
    resolveApiBase({ VITE_API_BASE: " https://api.example.test/ " }),
    "https://api.example.test",
  );
});

test("the desktop app uses its own origin and keeps repositories on unload", (t) => {
  t.after(() => {
    delete globalThis.__CODEGRAPH_DESKTOP__;
    delete globalThis.location;
  });
  globalThis.__CODEGRAPH_DESKTOP__ = true;
  globalThis.location = { origin: "http://127.0.0.1:48737" };

  assert.equal(
    resolveApiBase({ VITE_API_BASE: "https://api.example.test" }),
    "http://127.0.0.1:48737",
  );
  const fail = () => assert.fail("no request expected");
  assert.equal(cleanupRepositoryOnUnload("psf/requests", fail), null);
});

test("saved repositories are listed, and a malformed list is an error", async () => {
  const list = (payload) =>
    fetchSavedRepositories(async (url) => {
      assert.ok(url.endsWith("/api/desktop/repositories"));
      return jsonResponse(payload);
    });
  assert.deepEqual(await list({ repositories: ["a/b", "c/d"] }), ["a/b", "c/d"]);
  await assert.rejects(list({}), /Could not list repositories/);
});
