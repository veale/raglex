import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { viteSingleFile } from "vite-plugin-singlefile";
import { fileURLToPath } from "node:url";

// The MCP App (the reader rendered inside a chat) builds to ONE self-contained HTML
// file: the host fetches it as a `ui://` resource and renders it in a sandboxed iframe
// with no network access, so every script and stylesheet has to be inline.
//
// It is a second build into dist/mcp-app/ rather than a page of the main app: the
// main bundle (PDF viewer, graph, docx export) is megabytes the chat view never uses,
// and the server reads this file from the same dist directory the web UI ships in.
export default defineConfig({
  root: "mcp-app",
  base: "./",
  plugins: [react(), viteSingleFile()],
  build: {
    outDir: "../dist/mcp-app",
    emptyOutDir: true,
    rollupOptions: { input: fileURLToPath(new URL("./mcp-app/reader.html", import.meta.url)) },
  },
});
