import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import type { ProxyOptions } from "vite";

const BACKEND_ORIGIN = "http://127.0.0.1:7801";

// The backend only accepts cookie-authenticated mutations whose Origin is
// exactly the backend origin. The dev server runs on another port, so every
// proxied request must have its Origin header rewritten.
const backendProxy: ProxyOptions = {
  target: BACKEND_ORIGIN,
  changeOrigin: true,
  configure: (proxy) => {
    proxy.on("proxyReq", (proxyReq) => {
      proxyReq.setHeader("origin", BACKEND_ORIGIN);
    });
  },
};

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": backendProxy,
      "/session": { ...backendProxy },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: "./src/test/setup.ts",
    globals: true,
  },
});
