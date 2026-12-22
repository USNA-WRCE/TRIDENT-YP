import { readFileSync } from "node:fs";
import { Box3, Vector3 } from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import { expect, it } from "vitest";
import { SHIP_MODEL_SCALE, UAV_MODEL_SCALE } from "../src/components/3d/shipModel";

it("renders the actual ship model at 108 feet long", async () => {
  Object.assign(globalThis, { self: globalThis });
  const file = readFileSync(new URL("../public/logos/YP_CAD.glb", import.meta.url));
  const bytes = new ArrayBuffer(file.byteLength);
  new Uint8Array(bytes).set(file);
  const model = await new GLTFLoader().parseAsync(bytes, "");
  model.scene.scale.setScalar(SHIP_MODEL_SCALE);
  model.scene.rotation.x = -Math.PI / 2;
  const lengthMeters = new Box3().setFromObject(model.scene).getSize(new Vector3()).z;
  expect(lengthMeters).toBeCloseTo(108 * 0.3048, 4);
});

it("loads the UAV model with expected metric bounds", async () => {
  const file = readFileSync(new URL("../public/logos/UAV.glb", import.meta.url));
  const bytes = new ArrayBuffer(file.byteLength);
  new Uint8Array(bytes).set(file);
  const model = await new GLTFLoader().parseAsync(bytes, "");
  model.scene.scale.setScalar(UAV_MODEL_SCALE);
  const size = new Box3().setFromObject(model.scene).getSize(new Vector3());
  expect(size.x).toBeGreaterThan(0.3 * UAV_MODEL_SCALE);
  expect(size.z).toBeGreaterThan(0.3 * UAV_MODEL_SCALE);
  expect(size.y).toBeGreaterThan(0.15 * UAV_MODEL_SCALE);
});

