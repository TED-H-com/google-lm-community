import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
export default defineConfig(({ command }) => ({
  // Prebundle the lazy editor before a dev session so its first open cannot reload the SPA.
  optimizeDeps: {
    include: [
      "@milkdown/crepe",
      "@milkdown/kit/core",
      "@milkdown/kit/utils",
      "@milkdown/kit/prose/state",
      "@milkdown/kit/preset/commonmark",
      "@milkdown/kit/plugin/trailing",
    ],
  },
  publicDir: command === "build" ? false : "public",
  build: {
    manifest: true,
    rollupOptions: {
      output: {
        manualChunks: {
          react: [
            "react",
            "react-dom",
            "react/jsx-runtime",
            "react-dom/client",
          ],
        },
      },
    },
  },
  plugins: [react()],
  server: {
    port: Number(process.env.GLM_PORT ?? 18340) + 1,
    strictPort: true,
    proxy: { "/api": `http://127.0.0.1:${process.env.GLM_PORT ?? 18340}` },
  },
  test: {
    env: {
      VITE_API_BASE: process.env.GLM_E2E_BASE_URL
        ? `${process.env.GLM_E2E_BASE_URL.replace(/\/$/, "")}/api/v1`
        : "http://mock/api/v1",
    },
    environment: "jsdom",
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/**/*.test.{ts,tsx}", "src/**/*.test.{ts,tsx}"],
    maxWorkers: 2,
  },
}));
