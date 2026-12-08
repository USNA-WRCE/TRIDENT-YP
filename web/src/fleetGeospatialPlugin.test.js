import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

test("vehicle borders apply to existing and incoming data points", () => {
  function element() {
    return {
      style: {}, children: [], checked: false,
      setAttribute(key, value) { this[key] = value; },
      appendChild(child) { this.children.push(child); child.parentNode = this; },
      removeChild(child) { this.children.splice(this.children.indexOf(child), 1); },
      addEventListener(type, handler) { this[type] = handler; },
      removeEventListener(type) { delete this[type]; },
      get firstChild() { return this.children[0]; },
    };
  }
  const document = { createElement: element };
  const markers = [];
  const map = { setView() { return this; }, invalidateSize() {}, remove() {} };
  const L = {
    map() { return map; },
    tileLayer() { return { addTo() {} }; },
    control: { layers() { return { addTo() {} }; } },
    layerGroup() { return { addTo() { return this; }, clearLayers() {}, removeLayer() {} }; },
    circleMarker(position, options) {
      const marker = {
        position, options: { ...options },
        setStyle(style) { Object.assign(this.options, style); },
        bindTooltip() {}, bindPopup() {}, addTo() {},
      };
      markers.push(marker);
      return marker;
    },
  };
  let provider;
  const openmct = {
    objectViews: { addProvider(value) { provider = value; } },
    composition: { get() {} },
    time: { on() {}, off() {} },
  };
  const window = {};
  const source = readFileSync("public/openmct/trident-fleet-geospatial-plugin.js", "utf8");
  new Function("window", "document", "L", "openmct", "setTimeout", "clearTimeout", source)(
    window, document, L, openmct, () => 0, () => {},
  );
  window.TridentFleetGeospatialPlugin()(openmct);
  const view = provider.view({ tridentVehicleId: "vehicle-1" });
  view.show(element());
  expect({ radius: markers[0].options.radius, weight: markers[0].options.weight }).toEqual({ radius: 6, weight: 1.5 });
  expect(view.bordersCheckbox.checked).toBe(false);

  const point = (value) => ({ vehicleId: "vehicle-1", lat: 1, lon: 2, value });
  view.addPoint(point(1));
  expect({ stroke: markers[1].options.stroke, fillOpacity: markers[1].options.fillOpacity }).toEqual({ stroke: false, fillOpacity: 0.9 });
  view.bordersCheckbox.checked = true;
  view.bordersCheckbox.change();
  view.addPoint(point(2));
  expect(markers.slice(1).map((marker) => [marker.options.stroke, marker.options.weight])).toEqual([[true, 1.5], [true, 1.5]]);
  view.clearPoints();
  view.addPoint(point(3));
  expect([markers[3].options.stroke, markers[3].options.weight]).toEqual([true, 1.5]);
  view.bordersCheckbox.checked = false;
  view.bordersCheckbox.change();
  view.addPoint(point(4));
  expect(markers.slice(3).map((marker) => marker.options.stroke)).toEqual([false, false]);
  expect(markers[0].options.stroke).toBe(undefined);
  view.destroy();
  expect(view.bordersCheckbox.change).toBe(undefined);
});
