import assert from "node:assert/strict";
import { test } from "node:test";
import { createRendererContext } from "./graphics.mjs";

function fakeChromium(renderer) {
  const launches = [];
  const browsers = [];
  return {
    launches,
    browsers,
    async launch(options) {
      launches.push(options.args);
      const browser = {
        closed: false,
        async close() { this.closed = true; },
        async newContext() {
          return {
            async newPage() {
              return { async evaluate() { return renderer; }, async close() {} };
            },
          };
        },
      };
      browsers.push(browser);
      return browser;
    },
  };
}

test("auto mode uses available hardware", async () => {
  const chromium = fakeChromium("ANGLE (AMD, Vulkan)");
  const result = await createRendererContext(chromium, "auto");
  assert.equal(result.browser, chromium.browsers[0]);
  assert.equal(chromium.launches.length, 1);
  assert.ok(chromium.launches[0].includes("--use-angle=vulkan"));
});

test("WSL D3D12 uses EGL for hardware rendering", async () => {
  const previous = process.env.GALLIUM_DRIVER;
  process.env.GALLIUM_DRIVER = "d3d12";
  try {
    const chromium = fakeChromium("ANGLE (Microsoft, D3D12 NVIDIA)");
    await createRendererContext(chromium, "gpu");
    assert.ok(chromium.launches[0].includes("--use-angle=gl-egl"));
    assert.ok(!chromium.launches[0].includes("--use-angle=vulkan"));
  } finally {
    if (previous === undefined) delete process.env.GALLIUM_DRIVER;
    else process.env.GALLIUM_DRIVER = previous;
  }
});

test("auto mode closes a software GPU probe and falls back", async () => {
  const chromium = fakeChromium("ANGLE (Google, SwiftShader)");
  const result = await createRendererContext(chromium, "auto");
  assert.equal(chromium.browsers[0].closed, true);
  assert.equal(result.browser, chromium.browsers[1]);
  assert.ok(chromium.launches[1].includes("--use-angle=swiftshader"));
});

test("strict GPU mode fails instead of falling back", async () => {
  const chromium = fakeChromium(null);
  await assert.rejects(createRendererContext(chromium, "gpu"), /GPU rendering unavailable/);
  assert.equal(chromium.launches.length, 1);
  assert.equal(chromium.browsers[0].closed, true);
});

test("software mode skips the GPU probe and invalid modes fail", async () => {
  const chromium = fakeChromium(null);
  await createRendererContext(chromium, "software");
  assert.ok(chromium.launches[0].includes("--use-angle=swiftshader"));
  await assert.rejects(createRendererContext(chromium, "other"), /Invalid VIRTUAL_CAMERA_RENDER_MODE/);
});
