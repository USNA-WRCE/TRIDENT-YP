async function launch(chromium, mode) {
  const graphicsArgs = mode === "gpu"
    ? (process.env.GALLIUM_DRIVER === "d3d12"
        ? ["--use-gl=angle", "--use-angle=gl-egl", "--enable-gpu", "--ignore-gpu-blocklist"]
        : ["--use-gl=angle", "--use-angle=vulkan", "--enable-features=Vulkan", "--enable-gpu", "--ignore-gpu-blocklist"])
    : ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"];
  const browser = await chromium.launch({
    executablePath: "/usr/bin/chromium",
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", ...graphicsArgs],
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 720 }, deviceScaleFactor: 1 });
    if (mode === "gpu") {
      const probe = await context.newPage();
      const renderer = await probe.evaluate(() => {
        const gl = document.createElement("canvas").getContext("webgl2");
        const info = gl?.getExtension("WEBGL_debug_renderer_info");
        return info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : null;
      });
      await probe.close();
      if (typeof renderer !== "string" || /swiftshader|llvmpipe|softpipe|software rasterizer/i.test(renderer)) {
        throw new Error(`GPU rendering unavailable: ${renderer || "WebGL renderer could not be identified"}`);
      }
      console.log(`[renderer] GPU: ${renderer}`);
    } else {
      console.log("[renderer] using software rendering");
    }
    return { browser, context };
  } catch (error) {
    await browser.close();
    throw error;
  }
}

export async function createRendererContext(chromium, mode) {
  if (!["auto", "gpu", "software"].includes(mode)) {
    throw new Error(`Invalid VIRTUAL_CAMERA_RENDER_MODE: ${mode}`);
  }
  if (mode !== "auto") return launch(chromium, mode);
  try {
    return await launch(chromium, "gpu");
  } catch (error) {
    console.warn(`[renderer] GPU unavailable; falling back to software: ${error.message}`);
    return launch(chromium, "software");
  }
}
