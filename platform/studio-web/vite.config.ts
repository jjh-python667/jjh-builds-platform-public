import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { existsSync } from "node:fs";
import { defineConfig } from "vite";
import type { ProxyOptions } from "vite";

const upstream = new URL(process.env.STUDIO_DEV_UPSTREAM || "http://127.0.0.1:18767");
if (upstream.protocol !== "http:" || upstream.hostname !== "127.0.0.1"
  || upstream.username || upstream.password || upstream.pathname !== "/" || upstream.search || upstream.hash) {
  throw new Error("STUDIO_DEV_UPSTREAM must be an HTTP loopback origin");
}

const proxy: ProxyOptions = {
  target: upstream.origin,
  changeOrigin: true,
  configure(server) {
    server.on("proxyReq", (outgoing, request) => {
      // Translate only Vite's own browser Origin so the backend keeps enforcing CSRF.
      if (request.headers.origin === "http://" + request.headers.host) {
        outgoing.setHeader("Origin", upstream.origin);
      }
    });
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: "./",
  envDir: false,
  cacheDir: process.platform === "win32" && existsSync("${STUDIO_ROOT}/caches")
    ? "${STUDIO_ROOT}/caches/studio-vite" : undefined,
  server: {
    host: "127.0.0.1",
    port: 18768,
    strictPort: true,
    proxy: { "/api/": proxy, "/v2/": proxy, "/healthz": proxy, "/legacy": proxy, "/v24": proxy },
  },
});
