import { expect, test } from "@playwright/test";
import { UAV_MODEL_MINIMUM_PIXEL_SIZE, UAV_MODEL_SCALE } from "../src/components/3d/shipModel";

test("3D overlays remain mounted and search grids follow vehicle height", async ({ page }) => {
  await page.goto("http://127.0.0.1:4174/");
  await page.evaluate(async () => {
    const position = (longitude: number, latitude: number, height = 0) => ({ longitude, latitude, height });
    const event = { addEventListener() {}, removeEventListener() {} };
    class CallbackProperty {
      constructor(private callback: () => unknown, public isConstant: boolean) {}
      getValue() { return this.callback(); }
    }
    class Entities {
      values: any[] = [];
      visualized = new Map<string, any>();
      private removed = new Map<string, any>();
      private added = new Map<string, any>();
      suspendEvents() {}
      resumeEvents() {
        for (const id of this.removed.keys()) this.visualized.delete(id);
        for (const [id, entity] of this.added) this.visualized.set(id, entity);
        this.removed.clear(); this.added.clear();
      }
      add(entity: any) {
        if (entity.position && !(entity.position instanceof CallbackProperty)) {
          let current = entity.position;
          Object.defineProperty(entity, "position", {
            get: () => ({ getValue: () => current }),
            set: (value) => { current = value; },
          });
        }
        this.values.push(entity);
        if (!this.removed.delete(entity.id)) this.added.set(entity.id, entity);
        return entity;
      }
      remove(entity: any) {
        this.values = this.values.filter((item) => item !== entity);
        if (!this.added.delete(entity.id)) this.removed.set(entity.id, entity);
      }
      getById(id: string) { return this.values.find((entity) => entity.id === id); }
    }
    class Viewer {
      entities = new Entities();
      scene: any;
      camera: any;
      constructor(host: HTMLElement) {
        const canvas = document.createElement("canvas");
        canvas.style.cssText = "width:100%;height:100%";
        host.appendChild(canvas);
        this.scene = {
          canvas, sampleHeightSupported: true, sampleHeight: () => 42,
          primitives: { add() {}, remove() {} }, skyAtmosphere: {},
          screenSpaceCameraController: { enableTranslate: true },
        };
        this.camera = {
          frustum: { fovy: Math.PI / 3 }, position: { x: 0, y: 0, z: 150 },
          heading: 0, pitch: -1, moveEnd: event, lookAt() {}, lookAtTransform() {},
        };
        (window as any).overlayTestViewer = this;
      }
      isDestroyed() { return false; }
      destroy() {}
    }
    class Color {
      constructor(public value: string) {}
      withAlpha() { return this; }
      static fromCssColorString(value: string) { return new Color(value); }
      static WHITE = new Color("white");
      static BLACK = new Color("black");
    }
    Object.assign(window, { Cesium: {
      Viewer, Color, CallbackProperty, CallbackPositionProperty: CallbackProperty,
      Cartesian3: {
        ZERO: {}, UNIT_Z: {}, fromDegrees: position, fromDegreesArrayHeights: (value: number[]) => value,
        clone: (value: unknown) => value, equals: () => false, magnitude: () => 150,
      },
      Cartesian2: class { constructor(public x: number, public y: number) {} },
      Cartographic: { fromDegrees: position }, Math: { toRadians: (value: number) => value * Math.PI / 180 },
      Quaternion: { clone: (value: unknown) => value }, JulianDate: { now: () => 0 },
      HeadingPitchRange: class {}, HeadingPitchRoll: class {},
      Transforms: { headingPitchRollQuaternion: () => ({}) }, Matrix4: { IDENTITY: {} },
      ScreenSpaceEventType: { LEFT_CLICK: 1, RIGHT_CLICK: 2, LEFT_DOWN: 3 },
      ScreenSpaceEventHandler: class { setInputAction() {} destroy() {} },
      PolylineDashMaterialProperty: class { constructor(public options: unknown) {} },
      PolylineArrowMaterialProperty: class { constructor(public color: unknown) {} },
      LabelStyle: { FILL_AND_OUTLINE: 1 },
      createGooglePhotorealistic3DTileset: async () => ({ tileFailed: event, tileVisible: event, destroy() {} }),
    } });
    const React = (await import("/node_modules/.vite/deps/react.js")).default;
    const ReactDOM = (await import("/node_modules/.vite/deps/react-dom_client.js")).default;
    const { Photorealistic3DMap } = await import("/src/components/map/Photorealistic3DMap.tsx");
    const host = document.createElement("div");
    host.style.cssText = "position:fixed;inset:0;width:800px;height:600px;z-index:9999";
    document.body.appendChild(host);
    function Fixture() {
      const [phase, setPhase] = React.useState(0);
      (window as any).setOverlayPhase = setPhase;
      const yp = { vehicle_id: "yp", vehicle_type: "yp", connected: true, last_seen: 0, position: { latitude: 39, longitude: -76, altitude: 2 }, heading: phase * 30 };
      const uav = { vehicle_id: "uav", vehicle_type: "uav", connected: true, last_seen: 0, position: { latitude: 39, longitude: -76, altitude: phase ? 12 : 3 }, heading: 0, history: [{ latitude: 39, longitude: -76, altitude: 3 }, { latitude: 39.001, longitude: -76, altitude: 3 }] };
      const uuv = { vehicle_id: "uuv", vehicle_type: "uuv", connected: true, last_seen: 0, position: { latitude: 39, longitude: -76, altitude: -8 }, heading: 0 };
      const points = [[39, -76], [39.001, -76.001]];
      return React.createElement(Photorealistic3DMap, {
        center: [39, -76], zoom: 17, onCenterChange: () => {}, onZoomChange: () => {},
        viewportRef: { current: null }, yp, vehicles: [yp, uav, uuv], trailSeconds: 45,
        showYpRangeRings: true, googleMapsApiKey: "test", mapSource: "cache",
        sarPatterns: phase === 2 ? {} : { uav: { patternType: "grid", waypoints: points }, uuv: { patternType: "grid", waypoints: points }, yp: { patternType: "grid", waypoints: points } },
        missionPlans: phase === 2 ? {} : {
          uav: [[39, -76, phase ? 25 : 20], [39.001, -76.001, 0], [39.002, -76, -8]],
          uuv: points,
          missing: [[39, -76, -3], [39.001, -76]],
        },
        shipRelativePlans: phase === 2 ? {} : { uav: { shipVehicleId: "yp", localWaypoints: [{ x: 0, y: 0, z: phase ? -3 : -8 }, { x: 10, y: 0, z: 10 }] } },
        waypointMarkers: phase === 2 ? {} : {
          uav: { vehicle_id: "uav", latitude: 39, longitude: -76, altitude: phase ? 0 : -8, trackingYP: true },
          uuv: { vehicle_id: "uuv", latitude: 39, longitude: -76 },
          missing: { vehicle_id: "missing", latitude: 39, longitude: -76, altitude: -3 },
        },
        missionWaypoints: phase === 2 ? [] : [{ id: "a", latitude: 39, longitude: -76, altitude: -8 }, { id: "b", latitude: 39.001, longitude: -76, altitude: 0 }],
        editingMissionWaypointId: phase === 1 ? "b" : "a",
        localPreview: phase === 2 ? undefined : { waypoints: [{ id: "a", x: 0, y: 0, z: 5, yaw: 0 }, { id: "b", x: 10, y: 0, z: 5, yaw: 0 }], selectedId: phase === 1 ? "b" : "a", onSelect: () => {}, onAvailabilityChange: () => {}, getCameraOffset: () => null, verticalFov: Math.PI / 4 },
      });
    }
    ReactDOM.createRoot(host).render(React.createElement(Fixture));
  });

  const heights = () => page.evaluate(() => {
    const entities = (window as any).overlayTestViewer.entities;
    return ["uav", "uuv", "yp"].map((id) => ({
      line: entities.getById(`sar:${id}`)?.polyline.positions.getValue()[2],
      vehicle: entities.getById(`vehicle:${id}`)?.position.getValue().height,
    }));
  });
  await expect.poll(heights).toEqual([{ line: 45, vehicle: 45 }, { line: 34, vehicle: 34 }, { line: 42.1, vehicle: 42.1 }]);
  const uavModel = await page.evaluate(() => (window as any).overlayTestViewer.entities.getById("vehicle:uav")?.model);
  expect(uavModel?.uri).toContain("/logos/UAV.glb");
  expect(uavModel?.scale).toBe(UAV_MODEL_SCALE);
  expect(uavModel?.minimumPixelSize).toBe(UAV_MODEL_MINIMUM_PIXEL_SIZE);
  const missionHeights = () => page.evaluate(() => {
    const entities = (window as any).overlayTestViewer.entities;
    const lineHeights = (id: string) => entities.getById(id).polyline.positions.getValue().filter((_: number, index: number) => index % 3 === 2);
    const pointHeight = (id: string) => entities.getById(id).position.getValue().height;
    return {
      mission: lineHeights("mission:uav"),
      legacy: lineHeights("mission:uuv"),
      missing: lineHeights("mission:missing"),
      shipRelative: lineHeights("ship-relative:uav"),
      waypoint: pointHeight("waypoint:uav"),
      legacyWaypoint: pointHeight("waypoint:uuv"),
      missingWaypoint: pointHeight("waypoint:missing"),
      editable: lineHeights("mission-planner-path"),
      editablePoints: [pointHeight("mission-wp:a"), pointHeight("mission-wp:b")],
    };
  });
  expect(await missionHeights()).toEqual({
    mission: [62, 42, 34], legacy: [34, 34], missing: [39, 30], shipRelative: [36, 54],
    waypoint: 34, legacyWaypoint: 34, missingWaypoint: 39, editable: [34, 42], editablePoints: [34, 42],
  });
  const ids = ["sar:uav", "sar:uuv", "sar:yp", "mission:uav", "mission:uuv", "mission:missing", "ship-relative:uav", "waypoint:uav", "waypoint:uuv", "waypoint:missing", "mission-wp:a", "mission-wp:b", "mission-planner-path", "local-wp:a", "local-wp:b", "local-preview-path", "yp-ring:50", "trail:uav"];
  const firstLocalPosition = await page.evaluate((ids) => {
    const entities = (window as any).overlayTestViewer.entities;
    (window as any).originalOverlays = Object.fromEntries(ids.map((id) => [id, entities.getById(id)]));
    return entities.getById("local-wp:b").position.getValue();
  }, ids);
  await page.evaluate(() => (window as any).setOverlayPhase(1));
  await expect.poll(heights).toEqual([{ line: 54, vehicle: 54 }, { line: 34, vehicle: 34 }, { line: 42.1, vehicle: 42.1 }]);
  expect(await missionHeights()).toEqual({
    mission: [67, 42, 34], legacy: [34, 34], missing: [39, 30], shipRelative: [41, 54],
    waypoint: 42, legacyWaypoint: 34, missingWaypoint: 39, editable: [34, 42], editablePoints: [34, 42],
  });
  const retained = await page.evaluate((ids) => {
    const entities = (window as any).overlayTestViewer.entities;
    return ids.map((id) => {
      const entity = entities.getById(id);
      return !!entity && entity === (window as any).originalOverlays[id] && entities.visualized.get(id) === entity;
    });
  }, ids);
  expect(retained).toEqual(ids.map(() => true));
  const selection = await page.evaluate(() => {
    const entities = (window as any).overlayTestViewer.entities;
    return { selectedSize: entities.getById("mission-wp:b").point.pixelSize, arrowColor: entities.getById("local-wp:b").polyline.material.color.value, position: entities.getById("local-wp:b").position.getValue() };
  });
  expect(selection.selectedSize).toBe(16);
  expect(selection.arrowColor).toBe("#38bdf8");
  expect(selection.position).not.toEqual(firstLocalPosition);
  await page.evaluate(() => (window as any).setOverlayPhase(2));
  await expect.poll(() => page.evaluate(() => (window as any).overlayTestViewer.entities.getById("sar:uav"))).toBeFalsy();
  expect(await page.evaluate((ids) => {
    const entities = (window as any).overlayTestViewer.entities;
    return ids.map((id) => Boolean(entities.getById(id)));
  }, ids)).toEqual(ids.map((id) => id === "yp-ring:50" || id === "trail:uav"));
});
