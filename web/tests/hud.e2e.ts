import { expect, test } from "@playwright/test";

test("3D HUD keeps a stable altitude reference as the vehicle moves", async ({ page }) => {
  await page.clock.install();
  await page.goto("http://127.0.0.1:4174/");
  await page.evaluate(async () => {
    const state = {
      samples: 0,
      surface: 25,
      skyAtmosphere: { show: false },
      poses: [] as Array<{ destination: { height: number } }>,
      entities: {} as Record<string, any>,
      excluded: [] as string[],
      updateVehicle: (_id: string, _latitude: number, _altitude: number) => {},
      updateShip: (_latitude: number | null, _heading: number) => {},
    };
    Object.assign(window, { hudTest: state });
    const event = { addEventListener() {} };
    class Viewer {
      destroyed = false;
      entities = {
        get values() { return Object.values(state.entities); },
        getById: (id: string) => state.entities[id],
        add: (entity: { id: string }) => { state.entities[entity.id] = entity; },
        removeById: (id: string) => { delete state.entities[id]; },
      };
      camera = { frustum: {}, setView: (pose: { destination: { height: number } }) => state.poses.push(pose) };
      scene = {
        skyAtmosphere: state.skyAtmosphere,
        screenSpaceCameraController: {},
        primitives: { add() {} },
        sampleHeightSupported: true,
        sampleHeight: (_point: unknown, excluded: Array<{ id: string }>) => {
          state.excluded = excluded.map((entity) => entity.id);
          return 32;
        },
        sampleHeightMostDetailed: async () => {
          state.samples += 1;
          return [{ height: state.samples === 1 ? undefined : state.surface }];
        },
      };
      isDestroyed() { return this.destroyed; }
      destroy() { this.destroyed = true; }
    }
    Object.assign(window, {
      Cesium: {
        Viewer, Resource: { _Implementations: {} },
        Cartesian3: {
          fromDegrees: (longitude: number, latitude: number, height: number) => ({ longitude, latitude, height }),
          clone: (value: unknown) => value,
        },
        Cartographic: { fromDegrees: (longitude: number, latitude: number) => ({ longitude, latitude }) },
        Math: { toRadians: (value: number) => value * Math.PI / 180 },
        Quaternion: { clone: (value: unknown) => value },
        HeadingPitchRoll: class { constructor(public heading: number, public pitch: number, public roll: number) {} },
        Transforms: { headingPitchRollQuaternion: (_position: unknown, orientation: unknown) => orientation },
        CallbackPositionProperty: class { constructor(public callback: () => unknown) {} getValue() { return this.callback(); } },
        CallbackProperty: class { constructor(public callback: () => unknown) {} getValue() { return this.callback(); } },
        Cartesian2: class { constructor(public x: number, public y: number) {} },
        Color: { fromCssColorString: (value: string) => value, WHITE: "#fff" },
        LabelStyle: { FILL_AND_OUTLINE: 1 },
        createGooglePhotorealistic3DTileset: async () => ({ tileFailed: event, destroy() {} }),
      },
    });
    const React = (await import("/node_modules/.vite/deps/react.js")).default;
    const ReactDOM = (await import("/node_modules/.vite/deps/react-dom_client.js")).default;
    const { VehicleHud } = await import("/src/components/VehicleHud.tsx");
    const host = document.createElement("div");
    host.style.cssText = "position:fixed;inset:100px auto auto 100px;width:420px;height:300px;z-index:99999";
    document.body.appendChild(host);
    function Fixture() {
      const [vehicle, setVehicle] = React.useState({
        vehicle_id: "one", vehicle_type: "uav", connected: true, last_seen: 0,
        position: { latitude: 39, longitude: -76, altitude: 40 }, heading: 120, pitch: 10, roll: -15,
      });
      const [ships, setShips] = React.useState([] as Array<{
        vehicle_id: string; vehicle_type: string; connected: boolean; last_seen: number;
        position: { latitude: number; longitude: number; altitude: number }; heading: number;
      }>);
      state.updateVehicle = (id: string, latitude: number, altitude: number) => setVehicle({
        ...vehicle, vehicle_id: id, position: { latitude, longitude: -76, altitude },
      });
      state.updateShip = (latitude: number | null, heading: number) => setShips(latitude == null ? [] : [{
        vehicle_id: "yp", vehicle_type: "yp", connected: true, last_seen: 0,
        position: { latitude, longitude: -76, altitude: 2 }, heading,
      }]);
      return React.createElement(VehicleHud, {
        vehicle, shipVehicles: ships, show3D: true, onToggle3D: () => {},
        settings: { cesiumIonToken: "", serverIonConfigured: false, googleMapsApiKey: "test", mapSource: "cache" },
      });
    }
    ReactDOM.createRoot(host).render(React.createElement(Fixture));
  });

  const state = () => page.evaluate(() => (window as any).hudTest);
  const status = page.getByTestId("hud-3d-view").getByRole("status");
  await expect(status).toContainText("Surface height unavailable");
  await page.clock.fastForward(3000);
  await expect(status).toContainText("initial surface");
  expect((await state()).skyAtmosphere.show).toBe(true);
  expect((await state()).poses.at(-1).destination.height).toBe(65);

  await page.evaluate(() => {
    const hud = (window as any).hudTest;
    hud.surface = 200;
    hud.updateVehicle("one", 39.01, 45);
  });
  await expect.poll(async () => (await state()).poses.at(-1).destination.height).toBe(70);
  await page.clock.fastForward(6000);
  expect((await state()).samples).toBe(2);
  expect((await state()).poses.at(-1).destination.height).toBe(70);

  await page.evaluate(() => (window as any).hudTest.updateShip(39, 90));
  const ship = () => page.evaluate(() => {
    const entity = (window as any).hudTest.entities["vehicle:yp"];
    return entity && {
      model: entity.model, position: entity.position.getValue(),
      orientation: entity.orientation.getValue(), label: entity.label.text,
    };
  });
  await expect.poll(ship).toBeTruthy();
  await page.clock.fastForward(1000);
  const initialShip = await ship();
  expect(initialShip.model.uri).toContain("/logos/YP_CAD.glb");
  expect(initialShip.model.scale).toBeCloseTo((108 * 0.3048) / 1312.3850387334824, 8);
  expect(initialShip.position.height).toBeCloseTo(32.1);
  expect(initialShip.position.longitude).toBeGreaterThan(-76);
  expect(initialShip.orientation.heading).toBeCloseTo(3 * Math.PI / 2);
  expect(initialShip.label).toBe("yp (2m)");
  expect((await state()).excluded).toContain("vehicle:yp");

  await page.evaluate(() => (window as any).hudTest.updateShip(39.001, 0));
  await expect.poll(async () => (await ship()).position.latitude).toBeGreaterThan(39.001);
  expect((await ship()).orientation.heading).toBeCloseTo(Math.PI);
  expect((await state()).poses.at(-1).destination.height).toBe(70);
  await page.evaluate(() => (window as any).hudTest.updateShip(null, 0));
  await expect.poll(ship).toBeFalsy();

  await page.evaluate(() => (window as any).hudTest.updateVehicle("two", 39.01, 45));
  await expect.poll(async () => (await state()).samples).toBe(3);
  await expect.poll(async () => (await state()).poses.at(-1).destination.height).toBe(245);
});
