import path from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const target = new URL(process.env.SYNDRA_ENTERPRISE_STUDIO_TARGET ?? "http://127.0.0.1:8780");
if (
  target.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(target.hostname) ||
  target.username || target.password || target.pathname !== "/" || target.search || target.hash
) {
  throw new Error("SYNDRA_ENTERPRISE_STUDIO_TARGET must be a credential-free numeric loopback HTTP origin.");
}
const proxy = Object.fromEntries(["/v1/", "/docs", "/openapi.json"].map((prefix) =>
  [prefix, { target: target.origin, changeOrigin: true }]
));

export default defineConfig({
  root: path.resolve(import.meta.dirname, "enterprise-site"),
  base: "/enterprise/",
  publicDir: path.resolve(import.meta.dirname, "public"),
  plugins: [react()],
  resolve: { alias: { "/src/enterprise": path.resolve(import.meta.dirname, "src", "enterprise") } },
  server: {
    host: "127.0.0.1", port: 5174, strictPort: true, proxy,
    fs: { allow: [import.meta.dirname] },
  },
  preview: { host: "127.0.0.1", port: 4174, strictPort: true, proxy },
  build: {
    outDir: path.resolve(import.meta.dirname, "dist-enterprise"),
    emptyOutDir: true,
    sourcemap: false,
  },
});
