import { readFile } from "node:fs/promises";
import { chromium } from "@playwright/test";
import { createRendererContext } from "./graphics.mjs";

const server = process.env.VIRTUAL_CAMERA_SERVER_URL || "http://yp-server:8000";
const web = process.env.VIRTUAL_CAMERA_WEB_URL || "http://web";
const secretFile = process.env.VIRTUAL_CAMERA_RENDERER_SECRET_FILE || "/run/virtual-camera/secret";
const renderMode = process.env.VIRTUAL_CAMERA_RENDER_MODE || "auto";
if (!["auto", "gpu", "software"].includes(renderMode)) {
  throw new Error(`Invalid VIRTUAL_CAMERA_RENDER_MODE: ${renderMode}`);
}
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let browser;
let currentSecret;
let rendererFault = false;

async function closeBrowser() {
  if (browser) {
    await browser.close();
    browser = undefined;
  }
}

async function startBrowser(secret) {
  rendererFault = false;
  const result = await createRendererContext(chromium, renderMode);
  browser = result.browser;
  const context = result.context;
  await context.addCookies([{ name: "virtual_camera_renderer", value: secret, url: web, httpOnly: true, sameSite: "Strict" }]);
  const page = await context.newPage();
  page.on("crash", () => { rendererFault = true; });
  page.on("close", () => { rendererFault = true; });
  page.on("console", (message) => {
    if (message.type() === "error") console.error(`[renderer] ${message.text()}`);
  });
  page.on("pageerror", (error) => console.error("[renderer] page error:", error));
  const response = await page.goto(`${web}/?virtual_camera_renderer=1`, { waitUntil: "domcontentloaded" });
  if (!response?.ok()) throw new Error(`Renderer page request failed: ${response?.status()}`);
  console.log("[renderer] started");
}

for (;;) {
  try {
    const secret = (await readFile(secretFile, "utf8")).trim();
    if (!secret) throw new Error("Renderer credential is empty");
    const response = await fetch(`${server}/api/internal/virtual-camera-renderer`, {
      headers: { "X-Virtual-Camera-Secret": secret },
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error(`Renderer state request failed: ${response.status}`);
    const state = await response.json();
    if (!Array.isArray(state.cameras)) throw new Error("Renderer state has no camera list");
    if (browser && (!browser.isConnected() || rendererFault || secret !== currentSecret || state.cameras.length === 0)) {
      await closeBrowser();
      console.log("[renderer] stopped");
    }
    if (state.cameras.length > 0 && !browser) {
      currentSecret = secret;
      await startBrowser(secret);
    }
  } catch (error) {
    console.error("[renderer] unavailable:", error.message);
    await closeBrowser();
  }
  await delay(2000);
}
