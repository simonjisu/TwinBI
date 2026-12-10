import { defineConfig } from "vite";

const apiProxy = { "/api": "http://api:8000" };

export default defineConfig({
  base: "/chat/",
  server: { proxy: apiProxy },
  preview: { proxy: apiProxy },
});
