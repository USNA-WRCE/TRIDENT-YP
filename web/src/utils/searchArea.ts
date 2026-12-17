export type SearchBounds = { south: number; west: number; north: number; east: number };
export type SearchPattern = "spiral" | "lawnmower";

export function searchAreaWaypoints(bounds: SearchBounds, swath: number, pattern: SearchPattern, bearing: number): [number, number][] {
  const centerLat = (bounds.south + bounds.north) / 2;
  const centerLon = (bounds.west + bounds.east) / 2;
  const latScale = Math.PI * 6378137 / 180;
  const lonScale = latScale * Math.cos(centerLat * Math.PI / 180);
  const width = (bounds.east - bounds.west) * lonScale / 2;
  const height = (bounds.north - bounds.south) * latScale / 2;
  const points: [number, number][] = [];
  if (pattern === "lawnmower") {
    const angle = ((bearing % 180) * Math.PI) / 180;
    const direction = [Math.sin(angle), Math.cos(angle)];
    const normal = [direction[1], -direction[0]];
    const extent = Math.abs(normal[0]) * width + Math.abs(normal[1]) * height;
    const tracks = Math.max(1, Math.ceil(2 * extent / swath));
    if (tracks * 2 > 20000) return [];
    for (let index = 0; index < tracks; index++) {
      const offset = -extent + (index + 0.5) * 2 * extent / tracks;
      let lower = -Infinity;
      let upper = Infinity;
      for (let axis = 0; axis < 2; axis++) {
        const origin = offset * normal[axis];
        const delta = direction[axis];
        const limit = axis === 0 ? width : height;
        if (Math.abs(delta) < 1e-12) {
          if (Math.abs(origin) > limit) { lower = 1; upper = 0; break; }
          continue;
        }
        const first = (-limit - origin) / delta;
        const second = (limit - origin) / delta;
        lower = Math.max(lower, Math.min(first, second));
        upper = Math.min(upper, Math.max(first, second));
      }
      if (lower <= upper) {
        const start: [number, number] = [offset * normal[0] + lower * direction[0], offset * normal[1] + lower * direction[1]];
        const end: [number, number] = [offset * normal[0] + upper * direction[0], offset * normal[1] + upper * direction[1]];
        points.push(...(index % 2 === 0 ? [start, end] : [end, start]));
      }
    }
  } else {
    if (5 * (Math.ceil(Math.min(width, height) / swath) + 1) > 20000) return [];
    let left = -width + Math.min(swath / 2, width);
    let right = width - Math.min(swath / 2, width);
    let bottom = -height + Math.min(swath / 2, height);
    let top = height - Math.min(swath / 2, height);
    while (left <= right && bottom <= top) {
      points.push([left, bottom], [left, top], [right, top], [right, bottom]);
      left += swath;
      right -= swath;
      top -= swath;
      if (left <= right && bottom + swath <= top) points.push([left, bottom]);
      bottom += swath;
    }
  }
  return points.map(([east, north]) => [centerLat + north / latScale, centerLon + east / lonScale]);
}