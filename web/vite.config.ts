import { existsSync, createReadStream, statSync } from "node:fs";
import { extname, join, normalize } from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

const OPENMCT_DIST = join(__dirname, "node_modules", "openmct", "dist");
const LEAFLET_DIST = join(__dirname, "node_modules", "leaflet", "dist");
const CESIUM_DIST = join(__dirname, "node_modules", "cesium", "Build", "Cesium");
const MIME: Record<string, string> = {
  ".js": "text/javascript",
  ".css": "text/css",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".glb": "model/gltf-binary",
  ".gltf": "model/gltf+json",
  ".wasm": "application/wasm",
  ".ktx2": "image/ktx2",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
  ".json": "application/json",
  ".map": "application/json",
};

// The Docker image copies OpenMCT, Leaflet, and Cesium to /vendor; mirror that in dev.
function serveVendor(mount: string, dist: string): Plugin {
  return {
    name: `serve-${mount}`,
    configureServer(server) {
      server.middlewares.use(`/vendor/${mount}`, (req, res, next) => {
        const relative = normalize(decodeURIComponent((req.url ?? "/").split("?")[0])).replace(/^([/\\])+/, "");
        const file = join(dist, relative);
        if (!file.startsWith(dist) || !existsSync(file) || !statSync(file).isFile()) {
          next();
          return;
        }
        res.setHeader("Content-Type", MIME[extname(file)] ?? "application/octet-stream");
        createReadStream(file).pipe(res);
      });
    },
  };
}

export default defineConfig({
  base: process.env.GITHUB_PAGES === "true" ? "/yp_ground_station/" : "/",
  plugins: [
    react(),
    serveVendor("openmct", OPENMCT_DIST),
    serveVendor("leaflet", LEAFLET_DIST),
    serveVendor("cesium", CESIUM_DIST),
  ],
  // Preserve dynamic-import boundaries. Grouping React/Three manually pulls
  // shared React helpers into the 3D chunk and makes the map preload it.
  server: {
    port: 5173,
    proxy: {
      "/api": "http://localhost:8000",
      "/tiles": "http://localhost:8000",
      "/ws": {
        target: "ws://localhost:8000",
        ws: true,
      },
    },
  },
});
