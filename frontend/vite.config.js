import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { resolveApiBase } from "./src/shared/apiBase.js";

export default defineConfig(({ mode }) => ({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    // Only the unload cleanup is same-origin. Proxying more, above all
    // /api/handoff, would pass any request on to the backend as a local one.
    proxy: {
      "^/api/repo$": resolveApiBase(loadEnv(mode, process.cwd())),
    },
  },
}));
