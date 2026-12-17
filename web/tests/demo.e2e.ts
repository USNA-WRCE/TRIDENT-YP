import { expect, test } from "@playwright/test";

test("Pages demo opens without a server and renders telemetry and both planners", async ({ page }) => {
  const errors: string[] = [];
  const backendRequests: string[] = [];
  const plannerRequests: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (request) => {
    if (/\/(api|ws)\//.test(new URL(request.url()).pathname)) backendRequests.push(request.url());
    if (/(?:MissionPlannerMode-|WaypointPlanner-|three-|YP_CAD\.glb)/.test(request.url())) plannerRequests.push(request.url());
  });

  page.on("websocket", (socket) => backendRequests.push(socket.url()));

  // Public tile/weather availability is independent of the local demo. Keep CI
  // deterministic while letting every bundled asset load from the real preview.
  await page.route(/^https:\/\//, async (route) => {
    if (route.request().url().includes("api.open-meteo.com")) {
      await route.fulfill({ json: { current: { wind_speed_10m: 8, wind_direction_10m: 330 } } });
    } else {
      await route.fulfill({
        contentType: "image/png",
        body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=", "base64"),
      });

    }
  });

  await page.goto("./");
  await expect(page.getByTitle("Global Map", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign In", exact: true })).toHaveCount(0);
  await expect(page.locator(".leaflet-marker-pane img[alt=uav]")).toHaveCount(2);

  await page.getByTitle("Settings", { exact: true }).click();
  await expect(page.getByText("RTK Correction", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Messages", exact: true }).click();
  await expect(page.getByText("demo-uav-1/telemetry", { exact: true }).first()).toBeVisible();
  await page.getByTitle("Settings", { exact: true }).click();

  // The global map must not download either planner or the 3D runtime/model.
  expect(plannerRequests).toEqual([]);

  await page.getByTitle("Mission Planner", { exact: true }).click();
  await expect(page.getByText("Waypoints: 0", { exact: true })).toBeVisible();
  await page.locator('input[type="file"]').setInputFiles({
    name: "mission.json", mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({ waypoints: [
      { latitude: 38.984, longitude: -76.478, altitude: 0 },
      { latitude: 38.985, longitude: -76.479, altitude: 30 },
    ] })),
  });
  await expect(page.getByText("Waypoints: 2", { exact: true })).toBeVisible();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export WPL", exact: true }).click();
  expect((await download).suggestedFilename()).toMatch(/\.waypoints$/);
  expect(plannerRequests.some((url) => url.includes("MissionPlannerMode-"))).toBe(true);
  expect(plannerRequests.filter((url) => /(?:WaypointPlanner-|three-|YP_CAD\.glb)/.test(url))).toEqual([]);

  const model = page.waitForResponse((response) => response.url().endsWith("/yp_ground_station/logos/YP_CAD.glb"));
  await page.getByTitle("Local Waypoint Planner", { exact: true }).click();
  expect((await model).status()).toBe(200);
  expect(plannerRequests.some((url) => url.includes("WaypointPlanner-"))).toBe(true);
  await expect(page.getByRole("heading", { name: "Lateral Planner (Top-Down)", exact: true })).toBeVisible();
  await expect(page.locator("canvas")).toBeVisible();
  await page.getByTitle("Global Map", { exact: true }).click();
  await expect(page.locator(".leaflet-marker-pane img[alt=uav]")).toHaveCount(2);
  expect(backendRequests).toEqual([]);
  expect(errors).toEqual([]);
});

test("3D layer reports runtime failure and can retry after switching layers", async ({ page }) => {
  let attempts = 0;
  await page.route(/^https:\/\//, async (route) => {
    if (route.request().url().endsWith("/Cesium.js")) {
      attempts += 1;
      await route.abort();
    } else if (route.request().url().includes("api.open-meteo.com")) {
      await route.fulfill({ json: { current: { wind_speed_10m: 8, wind_direction_10m: 330 } } });
    } else {
      await route.fulfill({ contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=", "base64") });
    }
  });

  await page.goto("./");
  await page.getByTitle("Map layers").click();
  await page.getByLabel("Photorealistic 3D", { exact: true }).check();
  await expect(page.getByTestId("photorealistic-3d-map")).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("Unable to load CesiumJS");
  await expect(page.getByLabel("Weather radar")).toBeDisabled();
  await expect(page.getByLabel("Winds")).toBeDisabled();
  await page.getByLabel("Satellite", { exact: true }).check();
  await expect(page.locator(".leaflet-container")).toBeVisible();
  await page.getByLabel("Photorealistic 3D", { exact: true }).check();
  await expect(page.getByRole("alert")).toContainText("Unable to load CesiumJS");
  expect(attempts).toBe(2);
});

test("3D layer preserves the map center and updates vehicles on the sampled surface", async ({ page }) => {
  await page.addInitScript(() => {
    const storageGet = Storage.prototype.getItem;
    Storage.prototype.getItem = function (key) {
      if (key === "trident-yp:map-base") return JSON.stringify("satellite");
      if (key === "trident-yp:google-maps-api-key") return JSON.stringify("test-key");
      if (key === "trident-yp:cesium-ion-token") return JSON.stringify("");
      return storageGet.call(this, key);
    };

    type Position = { longitude: number; latitude: number; height: number };
    const cartesian = (longitude: number, latitude: number, height = 0): Position => ({ longitude, latitude, height });
    const color = { withAlpha: () => color };
    const event = { addEventListener: () => {}, removeEventListener: () => {} };
    class Entities {
      values: Record<string, any>[] = [];
      visualized = new Map<string, Record<string, any>>();
      private removed = new Map<string, Record<string, any>>();
      private added = new Map<string, Record<string, any>>();
      suspendEvents() {}
      resumeEvents() {
        for (const id of this.removed.keys()) this.visualized.delete(id);
        for (const [id, entity] of this.added) this.visualized.set(id, entity);
        this.removed.clear();
        this.added.clear();
      }
      add(entity: Record<string, any>) {
        if (entity.position) {
          let position = entity.position;
          Object.defineProperty(entity, "position", {
            get: () => position instanceof CallbackProperty ? position : { getValue: () => position },
            set: (value) => { position = value; },
          });
        }
        this.values.push(entity);
        if (!this.removed.delete(entity.id)) this.added.set(entity.id, entity);
        return entity;
      }
      remove(entity: Record<string, any>) {
        this.values = this.values.filter((item) => item !== entity);
        if (!this.added.delete(entity.id)) this.removed.set(entity.id, entity);
      }
      getById(id: string) { return this.values.find((item) => item.id === id); }
    }
    class Viewer {
      entities = new Entities();
      scene: Record<string, any>;
      camera: Record<string, any>;
      constructor(host: HTMLElement) {
        const canvas = document.createElement("canvas");
        canvas.style.cssText = "width:100%;height:100%";
        host.appendChild(canvas);
        this.scene = {
          canvas, pickPositionSupported: false, sampleHeightSupported: true,
          sampleHeight: () => 42, primitives: { add() {}, remove() {} }, skyAtmosphere: {},
          screenSpaceCameraController: { enableTranslate: true },
        };
        this.camera = {
          target: cartesian(0, 0), positionCartographic: { height: 550 }, heading: 0, pitch: -90,
          position: { x: 0, y: 0, z: 150 }, positionWC: {}, frustum: { fovy: Math.PI / 3 },
          moveEnd: event,
          lookAt(target: Position) { this.target = target; },
          lookAtTransform() {},
          pickEllipsoid() { return this.target; },
        };
        (window as any).__testViewer = this;
      }
      isDestroyed() { return false; }
      destroy() {}
    }
    class Cartesian2 {
      constructor(public x: number, public y: number) {}
    }
    class HeadingPitchRange {
      constructor(public heading: number, public pitch: number, public range: number) {}
    }
    class ImageMaterialProperty {
      constructor(public options: { image: string }) {}
    }
    class CallbackProperty {
      constructor(private callback: () => unknown, public isConstant: boolean) {}
      getValue() { return this.callback(); }
    }
    class ScreenSpaceEventHandler {
      setInputAction() {}
      destroy() {}
    }
    (window as any).Cesium = {
      Viewer, Cartesian2, HeadingPitchRange, ScreenSpaceEventHandler, ImageMaterialProperty,
      CallbackPositionProperty: CallbackProperty, CallbackProperty,
      Cartesian3: {
        ZERO: {}, UNIT_Z: {}, fromDegrees: cartesian, fromDegreesArrayHeights: (value: number[]) => value,
        clone: (value: Position) => value,
        distance: () => 550,
        magnitude: (value: { x: number; y: number; z: number }) => Math.hypot(value.x, value.y, value.z),
        equals: (a: Position, b: Position) => a?.longitude === b.longitude && a?.latitude === b.latitude && a?.height === b.height,
      },
      Cartographic: { fromCartesian: (value: Position) => value, fromDegrees: cartesian },
      Color: { fromCssColorString: () => color, WHITE: color, BLACK: color },
      Math: { toRadians: (value: number) => value, toDegrees: (value: number) => value },
      Matrix4: { IDENTITY: {} }, Ellipsoid: { WGS84: {} }, JulianDate: { now: () => 0 },
      Quaternion: { clone: (value: unknown) => value },
      ScreenSpaceEventType: { LEFT_CLICK: 1, RIGHT_CLICK: 2, LEFT_DOWN: 3 },
      HeightReference: { NONE: 0, CLAMP_TO_GROUND: 1 },
      VerticalOrigin: { CENTER: 0, BOTTOM: 1 }, LabelStyle: { FILL_AND_OUTLINE: 1 },
      Plane: class {}, HeadingPitchRoll: class { constructor(public heading: number, public pitch: number, public roll: number) {} },
      Transforms: { headingPitchRollQuaternion: (_position: Position, heading: unknown) => heading },
      createGooglePhotorealistic3DTileset: async () => ({
        tileFailed: event,
        tileVisible: { addEventListener: (callback: () => void) => setTimeout(callback, 0) },
      }),
      PolylineDashMaterialProperty: class {}, PolylineArrowMaterialProperty: class {}, defined: (value: unknown) => value != null,
    };
  });
  await page.route(/^https:\/\//, async (route) => {
    if (route.request().url().includes("api.open-meteo.com")) {
      await route.fulfill({ json: { current: { wind_speed_10m: 8, wind_direction_10m: 330 } } });
    } else {
      await route.fulfill({ contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=", "base64") });
    }
  });

  await page.goto("./");
  const map = page.locator(".leaflet-container");
  const bounds = (await map.boundingBox())!;
  const x = bounds.x + bounds.width / 2;
  const y = bounds.y + bounds.height / 2;
  await page.mouse.move(x + 200, y + 100);
  await page.mouse.down();
  await page.mouse.move(x + 320, y + 170, { steps: 8 });
  await page.mouse.up();
  await page.mouse.click(x, y, { button: "right" });
  const coords = await page.locator(".map-coordinates").innerText();
  const numbers = coords.match(/-?\d+\.\d+/g)!.map(Number);
  await page.getByTitle("Map layers").click();
  await page.getByLabel("Photorealistic 3D", { exact: true }).check();
  await expect(page.getByTestId("photorealistic-3d-map")).toBeVisible();
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer?.entities.getById("vehicle:yp") != null)).toBe(true);
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer?.entities.getById("vehicle:yp")?.position.getValue().height)).toBeCloseTo(42.1, 5);
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer?.entities.getById("trail:demo-uuv-1") != null)).toBe(true);
  await page.evaluate(() => {
    const entities = (window as any).__testViewer.entities;
    (window as any).__initial3DLines = {
      ring: entities.getById("yp-ring:50"),
      trail: entities.getById("trail:demo-uuv-1"),
    };
  });
  const initialAircraft = await page.evaluate(() => (window as any).__testViewer.entities.getById("vehicle:demo-uav-1").position.getValue());
  await page.waitForTimeout(1000);
  const state = await page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    const yp = viewer.entities.getById("vehicle:yp");
    const usv = viewer.entities.getById("vehicle:demo-usv-1");
    const uav = viewer.entities.getById("vehicle:demo-uav-1");
    const uuv = viewer.entities.getById("vehicle:demo-uuv-1");
    const ring = viewer.entities.getById("yp-ring:50");
    const trail = viewer.entities.getById("trail:demo-uuv-1");
    return {
      center: viewer.camera.target,
      yp: { altitude: yp.position.getValue().height, hasPlane: !!yp.plane, model: yp.model, hasBillboard: !!yp.billboard, dynamicPosition: !yp.position.isConstant, orientation: yp.orientation.getValue() },
      usv: { altitude: usv.position.getValue().height, hasPlane: !!usv.plane },
      uav: { position: uav.position.getValue(), label: uav.label.text, visualized: viewer.entities.visualized.get("vehicle:demo-uav-1") === uav },
      uuv: { height: uuv.position.getValue().height, label: uuv.label.text },
      ring: { height: ring.polyline.positions.getValue()[2], dynamic: !ring.polyline.positions.isConstant, retained: ring === (window as any).__initial3DLines.ring && viewer.entities.visualized.get(ring.id) === ring },
      trail: { heights: trail.polyline.positions.getValue().filter((_value: number, index: number) => index % 3 === 2), dynamic: !trail.polyline.positions.isConstant, retained: trail === (window as any).__initial3DLines.trail && viewer.entities.visualized.get(trail.id) === trail },
    };
  });
  expect(state.center.latitude).toBeCloseTo(numbers[0], 4);
  expect(state.center.longitude).toBeCloseTo(numbers[1], 4);
  expect(state.yp).toEqual({ altitude: 42.1, hasPlane: false, model: { uri: "/yp_ground_station/logos/YP_CAD.glb", scale: expect.any(Number) }, hasBillboard: false, dynamicPosition: true, orientation: { heading: 330 + Math.PI, pitch: Math.PI / 2, roll: -Math.PI / 2 } });
  expect(state.yp.model.scale * 1312.3850387334824).toBeCloseTo(108 * 0.3048, 4);
  expect(state.usv).toEqual({ altitude: 42.1, hasPlane: true });
  expect(state.uav.position.height - 42).toBeCloseTo(Number(state.uav.label.match(/\((-?[\d.]+)m\)/)![1]), 0);
  expect(state.uav.position).not.toEqual(initialAircraft);
  expect(state.uav.visualized).toBe(true);
  expect(state.uuv.height).toBeLessThan(42);
  expect(state.uuv.height - 42).toBeCloseTo(Number(state.uuv.label.match(/\((-?[\d.]+)m\)/)![1]), 0);
  expect(state.ring).toEqual({ height: 42.3, dynamic: true, retained: true });
  expect(state.trail.dynamic).toBe(true);
  expect(state.trail.retained).toBe(true);
  expect(state.trail.heights.every((height: number) => height < 42)).toBe(true);

  await page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    viewer.scene.sampleHeight = (point: { latitude: number; longitude: number }) => {
      const yp = viewer.entities.getById("vehicle:yp").position.getValue();
      return Math.abs(point.latitude - yp.latitude) < 0.0002 && Math.abs(point.longitude - yp.longitude) < 0.0002 ? 42 : 80;
    };
  });
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer.entities.getById("vehicle:demo-usv-1").position.getValue().height)).toBeCloseTo(80.1, 5);
  const uuvAtDifferentLocalSurface = await page.evaluate(() => {
    const uuv = (window as any).__testViewer.entities.getById("vehicle:demo-uuv-1");
    return { height: uuv.position.getValue().height, label: uuv.label.text };
  });
  expect(uuvAtDifferentLocalSurface.height - 42).toBeCloseTo(Number(uuvAtDifferentLocalSurface.label.match(/\((-?[\d.]+)m\)/)![1]), 0);

  await page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    viewer.scene.sampleHeight = (point: { latitude: number; longitude: number }) => {
      const aircraft = viewer.entities.getById("vehicle:demo-uav-1").position.getValue();
      return point.latitude === aircraft.latitude && point.longitude === aircraft.longitude ? undefined : 42;
    };
  });
  await page.waitForTimeout(1200);
  await expect(page.getByText("Surface height unavailable for one or more vehicle locations; their altitudes may be approximate.")).toBeHidden();
  await page.evaluate(() => { (window as any).__testViewer.scene.sampleHeight = () => undefined; });
  await expect(page.getByText("Surface height unavailable for one or more vehicle locations; their altitudes may be approximate.")).toBeVisible();
  await page.evaluate(() => { (window as any).__testViewer.scene.sampleHeight = () => 62; });
  await expect(page.getByText("Surface height unavailable for one or more vehicle locations; their altitudes may be approximate.")).toBeHidden();
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer.entities.getById("vehicle:yp").position.getValue().height)).toBeCloseTo(62.1, 5);
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer.entities.getById("yp-ring:50").polyline.positions.getValue()[2])).toBeCloseTo(62.3, 5);

  await page.evaluate(() => {
    (window as any).__testViewer.camera.target = { latitude: 39.01, longitude: -76.45, height: 0 };
  });
  await page.getByLabel("Satellite", { exact: true }).check();
  await page.mouse.click(x, y, { button: "right" });
  const returned = (await page.locator(".map-coordinates").innerText()).match(/-?\d+\.\d+/g)!.map(Number);
  expect(returned[0]).toBeCloseTo(39.01, 4);
  expect(returned[1]).toBeCloseTo(-76.45, 4);

  await page.getByTitle("Local Waypoint Planner", { exact: true }).click();
  await expect(page.getByTestId("photorealistic-3d-map")).toBeVisible();
  await expect(page.getByTitle("Fit all vehicles")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    return { canTranslate: viewer.scene.screenSpaceCameraController.enableTranslate, height: viewer.camera.target.height };
  })).toEqual({ canTranslate: false, height: 42 });
  const firstCameraTarget = await page.evaluate(() => (window as any).__testViewer.camera.target);
  await expect.poll(() => page.evaluate((target) => {
    const current = (window as any).__testViewer.camera.target;
    return current.latitude !== target.latitude || current.longitude !== target.longitude;
  }, firstCameraTarget)).toBe(true);
  await page.locator('input[type="file"]').setInputFiles({
    name: "local.json", mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({ format: "yp-local-waypoint-plan", version: 3, waypoints: [
      { x: 10, y: 0, z: 8, yaw_deg: 90 },
      { x: 0, y: 20, z: -3, yaw_deg: 0 },
    ] })),
  });
  await expect.poll(() => page.evaluate(() => (window as any).__testViewer?.entities.values.filter((e: any) => e.id.startsWith("local-wp:")).length)).toBe(2);
  await expect.poll(() => page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    return viewer.entities.values.filter((e: any) => e.id.startsWith("local-wp:")).map((e: any) => e.position.getValue().height);
  })).toEqual([50, 39]);
  const preview = await page.evaluate(() => {
    const viewer = (window as any).__testViewer;
    const points = viewer.entities.values.filter((e: any) => e.id.startsWith("local-wp:"));
    (window as any).__initialPreviewOverlays = [...points, viewer.entities.getById("local-preview-path")];
    return { path: viewer.entities.getById("local-preview-path").polyline.positions.getValue(), arrow: points[0].polyline.positions.getValue() };
  });
  expect(preview.path).toHaveLength(6);
  expect(preview.arrow).toHaveLength(6);
  const arrowBearing = Math.atan2(
    (preview.arrow[3] - preview.arrow[0]) * Math.cos(preview.arrow[1] * Math.PI / 180),
    preview.arrow[4] - preview.arrow[1],
  ) * 180 / Math.PI;
  expect(arrowBearing).toBeCloseTo(60, 2);
  await page.waitForTimeout(1000);
  expect(await page.evaluate(() => {
    const entities = (window as any).__testViewer.entities;
    return (window as any).__initialPreviewOverlays.every((entity: any) =>
      entities.getById(entity.id) === entity && entities.visualized.get(entity.id) === entity);
  })).toBe(true);

  await page.getByTitle("Global Map", { exact: true }).click();
  await page.evaluate(() => {
    (window as any).Cesium.createGooglePhotorealistic3DTileset = async () => { throw new Error("tiles unavailable"); };
  });
  await page.getByTitle("Local Waypoint Planner", { exact: true }).click();
  await expect(page.getByText("3D tiles unavailable; showing the local preview.")).toBeVisible();
  await expect(page.getByTestId("photorealistic-3d-map")).toHaveCount(0);
  await expect(page.locator("canvas")).toBeVisible();
});
