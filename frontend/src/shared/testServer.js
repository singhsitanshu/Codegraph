import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { createServer } from "vite";

// Loads JSX for tests run by Node. Vite normally writes its cache and a compiled
// config into node_modules, which can be a link to a folder that is shared or
// read-only, as when the desktop app is built.
export async function startTestServer() {
  const cacheDir = await mkdtemp(join(tmpdir(), "codegraph-vite-"));
  const server = await createServer({
    appType: "custom",
    cacheDir,
    configLoader: "runner",
    logLevel: "error",
    optimizeDeps: { noDiscovery: true },
    server: { hmr: false, middlewareMode: true, watch: null, ws: false },
  });
  return {
    load: (path) => server.ssrLoadModule(path),
    close: async () => {
      await server.close();
      await rm(cacheDir, { recursive: true, force: true });
    },
  };
}
