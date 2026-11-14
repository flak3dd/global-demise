import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Backend default: http://127.0.0.1:8000 (override with MSA_BACKEND for the dev proxy).
const backend = process.env.MSA_BACKEND ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: backend, changeOrigin: true },
      "/ws": { target: backend.replace(/^http/, "ws"), ws: true },
    },
  },
  build: { outDir: "dist", sourcemap: true },
});

