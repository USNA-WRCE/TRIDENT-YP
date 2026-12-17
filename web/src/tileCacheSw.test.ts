import { describe, expect, it, vi } from "vitest";
import swSource from "../public/tile-cache-sw.js?raw";
import { rewrite3DTileUrl } from "./components/map/mapScale";
import { createPhotorealisticTileset } from "./components/map/Photorealistic3DMap";

vi.mock("./components/map/OverlayLayers", () => ({}));

function loadServiceWorker(fetchImpl: (input: Request | string) => Promise<Response>) {
  const listeners: Record<string, (event: any) => void> = {};
  const stores = new Map<string, Map<string, Response>>();

  const caches = {
    async open(name: string) {
      if (!stores.has(name)) {
        stores.set(name, new Map());
      }
      const store = stores.get(name)!;
      return {
        async match(request: Request | string) {
          const url = typeof request === "string" ? request : request.url;
          const hit = store.get(url);
          return hit ? hit.clone() : undefined;
        },
        async put(request: Request | string, response: Response) {
          const url = typeof request === "string" ? request : request.url;
          store.set(url, response.clone());
        },
      };
    },
  };

  const self = {
    skipWaiting: () => Promise.resolve(),
    clients: { claim: () => Promise.resolve() },
    addEventListener(type: string, handler: (event: any) => void) {
      listeners[type] = handler;
    },
  };

  new Function("self", "caches", "fetch", "URL", "Request", "Response", "Uint8Array", "atob", swSource)(
    self,
    caches,
    fetchImpl,
    URL,
    Request,
    Response,
    Uint8Array,
    atob,
  );

  return {
    stores,
    dispatchFetch(url: string, method = "GET"): Promise<Response> | undefined {
      let responded: Promise<Response> | undefined;
      listeners.fetch({
        request: new Request(url, { method }),
        respondWith(promise: Promise<Response>) {
          responded = promise;
        },
      });
      return responded;
    },
  };
}

describe("tile-cache-sw.js", () => {
  it("loads the cached Google root without depending on an ion endpoint or credentials", async () => {
    const createGooglePhotorealistic3DTileset = vi.fn(async () => "cached tileset");
    const fromAssetId = vi.fn(() => { throw new Error("ion endpoint should not be requested"); });
    const cesium = { createGooglePhotorealistic3DTileset, IonResource: { fromAssetId } };
    for (const serverIonConfigured of [true, false]) {
      const result = await createPhotorealisticTileset(cesium, {
        mapSource: "cache", serverIonConfigured,
      });
      expect(result).toBe("cached tileset");
    }
    expect(createGooglePhotorealistic3DTileset).toHaveBeenCalledTimes(2);
    expect(fromAssetId).not.toHaveBeenCalled();
  });

  it("caches Photorealistic 3D tiles ignoring volatile session and key query parameters for offline replay", async () => {
    const fetchMock = vi.fn(async () => new Response("glb-binary-payload", { status: 200 }));
    const sw = loadServiceWorker(fetchMock);

    // Online pass 1 with session A & key 1
    const first = await sw.dispatchFetch(
      "https://tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile1.glb?session=sess-A&key=key-1",
    );
    expect(await first?.text()).toBe("glb-binary-payload");
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Offline pass 2 with a new session B & key 2 should hit cache without calling fetch
    fetchMock.mockRejectedValueOnce(new Error("network offline"));
    const second = await sw.dispatchFetch(
      "https://tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile1.glb?key=key-2&session=sess-B",
    );
    expect(await second?.text()).toBe("glb-binary-payload");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("caches Cesium Ion endpoint descriptors for offline fallback while refreshing when online", async () => {
    let online = true;
    const fetchMock = vi.fn(async () => {
      if (!online) throw new Error("offline");
      return new Response(JSON.stringify({ url: "https://assets.ion.cesium.com/tileset.json" }), { status: 200 });
    });
    const sw = loadServiceWorker(fetchMock);

    const onlineResp = await sw.dispatchFetch(
      "https://api.cesium.com/v1/assets/2275207/endpoint?access_token=token-1",
    );
    expect(onlineResp?.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    online = false;
    const offlineResp = await sw.dispatchFetch(
      "https://api.cesium.com/v1/assets/2275207/endpoint?access_token=token-2",
    );
    expect(await offlineResp?.json()).toEqual({ url: "https://assets.ion.cesium.com/tileset.json" });
  });

  it("refreshes cached-only tileset descriptors when newly cached detail becomes available", async () => {
    let detail = "partial";
    let offline = false;
    const fetchMock = vi.fn(async (_request: Request | string) => {
      if (offline) throw new Error("offline");
      return new Response(detail, { headers: { "Cache-Control": "no-cache" } });
    });
    const sw = loadServiceWorker(fetchMock);
    const url = "https://example.test/tiles/3d-cache/tile.googleapis.com/files/sub.json?session=s1";

    expect(await (await sw.dispatchFetch(url))?.text()).toBe("partial");
    detail = "complete";
    expect(await (await sw.dispatchFetch(url))?.text()).toBe("complete");
    offline = true;
    expect(await (await sw.dispatchFetch(url))?.text()).toBe("complete");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[0][0]).toMatchObject({ cache: "no-store" });
  });

  it("rewrites 3D tile URLs through the server disk-cache endpoints in auto and cache-only modes", () => {
    expect(
      rewrite3DTileUrl(
        "https://tile.googleapis.com/v1/3dtiles/root.json?key=AIzaTest",
        "auto",
      ),
    ).toBe("/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=AIzaTest");

    expect(
      rewrite3DTileUrl(
        "https://tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile.glb?session=s1&key=k1",
        "cache",
      ),
    ).toBe("/tiles/3d-cache/tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile.glb?session=s1&key=k1");

    expect(
      rewrite3DTileUrl(
        "https://tile.googleapis.com/v1/3dtiles/root.json?key=AIzaTest",
        "online",
      ),
    ).toBe("https://tile.googleapis.com/v1/3dtiles/root.json?key=AIzaTest");
  });
});
