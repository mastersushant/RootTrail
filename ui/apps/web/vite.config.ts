import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The dev server proxies the API and the OIDC BFF endpoints to roottrail-api on :8080 (quickstart §2).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": "http://localhost:8080",
      "/auth": "http://localhost:8080",
    },
  },
  preview: {
    port: 4173,
    strictPort: true,
  },
});
