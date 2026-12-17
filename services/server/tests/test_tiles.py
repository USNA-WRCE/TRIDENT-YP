import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import main, tiles


class TileCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for name, value in (("TILE_CACHE_DIR", self.directory / "cache"),
                            ("TILE_DIR", self.directory / "offline"),
                            ("unavailable_3d_hosts", set())):
            patcher = patch.object(tiles, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.requests = []
        self.upstream_response = httpx.Response(200, content=b"tile image", headers={
            "content-type": "image/png", "etag": '"test-tile"', "cache-control": "max-age=3600",
        })
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(self.upstream))
        self.addCleanup(lambda: asyncio.run(upstream.aclose()))
        patcher = patch.object(tiles, "tile_http_client", upstream)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def upstream(self, request):
        self.requests.append(request)
        return self.upstream_response

    def test_provider_fetch_then_cached_hit_preserves_headers_and_content(self):
        for provider in ("osm", "earth"):
            with self.subTest(provider=provider):
                response = self.client.get(f"/tiles/{provider}/1/0/0.png")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"tile image")
                self.assertEqual(response.headers["x-tile-cache"], "miss")
                response = self.client.get(f"/tiles/{provider}/1/0/0.png")
                self.assertEqual(response.headers["x-tile-cache"], "hit")
        self.assertEqual(len(self.requests), 2)
        status = self.client.get("/api/tile-cache").json()
        self.assertEqual(status["tiles"], 2)
        self.assertEqual(status["bytes"], 2 * len(b"tile image"))

    def test_cache_only_and_invalid_requests_never_fetch(self):
        for route in ("cache", "earth-cache"):
            self.assertEqual(self.client.get(f"/tiles/{route}/1/0/0.png").headers["x-tile-cache"], "empty")
            self.assertEqual(self.client.get(f"/tiles/{route}/1/9/0.png").headers["x-tile-cache"], "invalid")
        self.assertEqual(self.client.get("/tiles/osm/1/9/0.png").status_code, 400)
        self.assertEqual(self.requests, [])

    def expire_tile(self):
        self.client.get("/tiles/osm/1/0/0.png")
        path = tiles.provider_metadata_path("osm", 1, 0, 0)
        metadata = json.loads(path.read_text())
        metadata.update(fetched_at=0, expires_at=0)
        path.write_text(json.dumps(metadata))

    def test_conditional_revalidation_retains_cached_bytes(self):
        self.expire_tile()
        self.upstream_response = httpx.Response(304, headers={"cache-control": "max-age=3600"})
        response = self.client.get("/tiles/osm/1/0/0.png")
        self.assertEqual(response.headers["x-tile-cache"], "revalidated")
        self.assertEqual(response.content, b"tile image")
        self.assertEqual(self.requests[-1].headers["if-none-match"], '"test-tile"')

    def test_provider_failure_serves_stale_cache_or_fallback(self):
        self.expire_tile()
        self.upstream_response = httpx.Response(503)
        response = self.client.get("/tiles/osm/1/0/0.png")
        self.assertEqual(response.headers["x-tile-cache"], "stale")
        self.assertEqual(response.content, b"tile image")
        response = self.client.get("/tiles/osm/1/1/0.png")
        self.assertEqual(response.headers["x-tile-cache"], "unavailable")
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_preprovisioned_offline_tiles_remain_available(self):
        path = tiles.TILE_DIR / "1/0/0.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"offline tile")
        self.assertEqual(self.client.get("/tiles/1/0/0.png").content, b"offline tile")
        self.assertEqual(self.client.get("/tiles/1/1/0.png").status_code, 404)
        self.assertEqual(self.requests, [])

    def test_3d_tile_fetch_normalizes_session_and_key_for_offline_replay(self):
        self.upstream_response = httpx.Response(
            200,
            content=b"glb-binary-data",
            headers={"content-type": "model/gltf-binary", "cache-control": "max-age=3600"},
        )
        r1 = self.client.get(
            "/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile1.glb?session=sess1&key=key1"
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.content, b"glb-binary-data")
        self.assertEqual(r1.headers["x-tile-cache"], "miss")
        self.assertEqual(len(self.requests), 1)

        # Second request with different session/key should hit disk cache without upstream request
        r2 = self.client.get(
            "/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile1.glb?key=key2&session=sess2"
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.content, b"glb-binary-data")
        self.assertEqual(r2.headers["x-tile-cache"], "hit")
        self.assertEqual(len(self.requests), 1)

        # Cache-only route serves the cached 3D tile without network
        r3 = self.client.get(
            "/tiles/3d-cache/tile.googleapis.com/v1/3dtiles/datasets/abc/files/tile1.glb?session=sess3"
        )
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.headers["x-tile-cache"], "hit")

        # Also verify shallow 2-segment 3D paths (e.g. /tiles/3d/assets.ion.cesium.com/google-credit.png)
        # do not collide with the /tiles/{z}/{x}/{y}.png offline tile route.
        r_credit = self.client.get("/tiles/3d/assets.ion.cesium.com/google-credit.png")
        self.assertEqual(r_credit.status_code, 200)

        status = self.client.get("/api/tile-cache").json()
        self.assertEqual(status["providers"]["photorealistic3d"]["tiles"], 2)
        self.assertEqual(status["providers"]["photorealistic3d"]["bytes"], 2 * len(b"glb-binary-data"))

    def test_3d_root_json_refreshes_when_online_and_falls_back_to_cache_when_offline(self):
        self.upstream_response = httpx.Response(
            200,
            content=b'{"asset":{"version":"1.1"},"session":"s1"}',
            headers={"content-type": "application/json"},
        )
        r1 = self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=k1")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers["x-tile-cache"], "miss")

        # When online, root.json refreshes to get a live session token
        self.upstream_response = httpx.Response(
            200,
            content=b'{"asset":{"version":"1.1"},"session":"s2"}',
            headers={"content-type": "application/json"},
        )
        r2 = self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=k1")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.content, b'{"asset":{"version":"1.1"},"session":"s2"}')

        # When offline (upstream 503), root.json falls back to the last cached copy
        self.upstream_response = httpx.Response(503)
        r3 = self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=k1")
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.headers["x-tile-cache"], "stale")
        self.assertEqual(r3.content, b'{"asset":{"version":"1.1"},"session":"s2"}')

    def test_3d_auto_prunes_cached_descriptors_after_upstream_failure_and_recovers(self):
        prefix = "/v1/3dtiles/datasets/abc/files/"
        self.upstream_response = httpx.Response(200, content=b"glb", headers={"content-type": "model/gltf-binary"})
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}parent.glb")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}available.glb")
        sub = {
            "root": {
                "refine": "REPLACE", "geometricError": 32, "content": {"uri": f"{prefix}parent.glb"},
                "children": [
                    {"geometricError": 0, "content": {"uri": f"{prefix}available.glb"}},
                    {"geometricError": 0, "content": {"uri": f"{prefix}missing.glb"}},
                ],
            },
        }
        self.upstream_response = httpx.Response(200, json=sub)
        sub_url = f"/tiles/3d/tile.googleapis.com{prefix}sub.json"
        self.client.get(sub_url)
        root = {"root": {"geometricError": 64, "content": {"uri": f"{prefix}sub.json"}}}
        root_url = "/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json"
        self.upstream_response = httpx.Response(200, json=root)
        self.client.get(root_url)
        online = self.client.get(sub_url)
        self.assertEqual(online.json(), sub)
        self.assertEqual(online.headers["cache-control"], "no-cache")

        self.upstream_response = httpx.Response(503)
        self.assertEqual(self.client.get(root_url).headers["x-tile-cache"], "stale")
        before = len(self.requests)
        offline = self.client.get(sub_url)
        self.assertEqual(len(self.requests), before)
        self.assertEqual(offline.headers["cache-control"], "no-cache")
        self.assertEqual(offline.json()["root"]["refine"], "ADD")
        self.assertEqual(len(offline.json()["root"]["children"]), 1)

        self.upstream_response = httpx.Response(200, json=root)
        self.client.get(root_url)
        self.assertEqual(self.client.get(sub_url).json(), sub)

        self.upstream_response = httpx.Response(503)
        self.assertEqual(self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}missing.glb").status_code, 503)
        self.assertEqual(self.client.get(sub_url).json()["root"]["refine"], "ADD")

        self.upstream_response = httpx.Response(200, json=root)
        self.client.get(root_url)
        with patch.object(tiles.tile_http_client, "get", side_effect=httpx.ConnectError("offline")):
            self.assertEqual(self.client.get(root_url).headers["x-tile-cache"], "stale")
            self.assertEqual(self.client.get(sub_url).json()["root"]["refine"], "ADD")

    def test_3d_tile_strips_cesium_authorization_header_for_google_tiles(self):
        self.upstream_response = httpx.Response(
            200,
            content=b'{"asset":{"version":"1.1"}}',
            headers={"content-type": "application/json"},
        )
        r_google = self.client.get(
            "/tiles/3d/tile.googleapis.com/v1/3dtiles/root.json?key=k1",
            headers={"Authorization": "Bearer cesium-ion-token"},
        )
        self.assertEqual(r_google.status_code, 200)
        self.assertNotIn("authorization", self.requests[-1].headers)

        r_ion = self.client.get(
            "/tiles/3d/api.cesium.com/v1/assets/2275207/endpoint",
            headers={"Authorization": "Bearer cesium-ion-token"},
        )
        self.assertEqual(r_ion.status_code, 200)
        self.assertEqual(self.requests[-1].headers.get("authorization"), "Bearer cesium-ion-token")

    def test_server_ion_token_is_shared_without_exposing_it_and_cache_is_reused(self):
        token = "server-test-secret"
        endpoint = {
            "type": "3DTILES", "externalType": "3DTILES",
            "options": {"url": "https://tile.googleapis.com/v1/3dtiles/root.json?key=provider-key"},
            "attributions": [{"html": "Test attribution", "collapsible": False}],
        }
        self.upstream_response = httpx.Response(200, json=endpoint, headers={"content-type": "application/json"})
        self.client.cookies.set("auth_token", "test-session")
        with patch.object(tiles, "CESIUM_ION_TOKEN", token), patch.object(tiles, "get_current_user", return_value=object()) as get_user:
            url = "/api/cesium-ion/auto/v1/assets/2275207/endpoint?access_token=server"
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), endpoint)
            self.assertNotIn(token, response.text)
            get_user.assert_called_with("test-session")
            self.assertEqual(self.requests[-1].url.params["access_token"], token)
            self.assertEqual(response.headers["cache-control"], "no-store")
            cache_path, metadata_path, _ = tiles.provider_3d_paths("api.cesium.com", "v1/assets/2275207/endpoint", "")
            self.assertNotIn(token, cache_path.read_text())
            self.assertNotIn(token, metadata_path.read_text())

            request_count = len(self.requests)
            cached = self.client.get("/api/cesium-ion/cache/v1/assets/2275207/endpoint")
            self.assertEqual(cached.status_code, 200)
            self.assertEqual(cached.json(), endpoint)
            self.assertEqual(len(self.requests), request_count)

            self.upstream_response = httpx.Response(503)
            stale = self.client.get(url)
            self.assertEqual(stale.status_code, 200)
            self.assertEqual(stale.headers["x-tile-cache"], "stale")
            self.assertEqual(stale.json(), endpoint)
            online = self.client.get("/api/cesium-ion/online/v1/assets/2275207/endpoint")
            self.assertEqual(online.status_code, 503)

    def test_server_ion_endpoint_requires_auth_and_rejects_leaked_token(self):
        url = "/api/cesium-ion/auto/v1/assets/2275207/endpoint"
        with patch.object(tiles, "CESIUM_ION_TOKEN", "server-test-secret"):
            with patch.object(tiles, "get_current_user", return_value=None):
                self.assertEqual(self.client.get(url).status_code, 401)
                self.assertEqual(self.requests, [])
            with patch.object(tiles, "get_current_user", return_value=object()):
                self.upstream_response = httpx.Response(200, json={
                    "externalType": "3DTILES",
                    "options": {"url": "https://tile.googleapis.com/v1/3dtiles/root.json?key=server-test-secret"},
                    "attributions": [],
                })
                response = self.client.get(url)
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("server-test-secret", response.text)
                path, _, _ = tiles.provider_3d_paths("api.cesium.com", "v1/assets/2275207/endpoint", "")
                self.assertFalse(path.exists())

    def test_server_ion_configuration_and_online_only(self):
        url = "/api/cesium-ion/{}/v1/assets/2275207/endpoint"
        with patch.object(tiles, "get_current_user", return_value=object()):
            with patch.object(tiles, "CESIUM_ION_TOKEN", ""):
                self.assertEqual(self.client.get(url.format("auto")).status_code, 503)
                self.assertEqual(self.requests, [])
            with patch.object(tiles, "CESIUM_ION_TOKEN", "server-test-secret"):
                self.assertEqual(self.client.get(url.format("cache")).status_code, 404)
                self.upstream_response = httpx.Response(200, json={
                    "externalType": "3DTILES",
                    "options": {"url": "https://tile.googleapis.com/v1/3dtiles/root.json"},
                    "attributions": [],
                })
                self.assertEqual(self.client.get(url.format("online")).headers["x-tile-cache"], "bypass")
                path, _, _ = tiles.provider_3d_paths("api.cesium.com", "v1/assets/2275207/endpoint", "")
                self.assertFalse(path.exists())

        with patch.dict("os.environ", {"CESIUM_ION_TOKEN": "server-test-secret"}):
            settings = self.client.get("/api/settings")
            self.assertTrue(settings.json()["cesium_ion_configured"])
            self.assertNotIn("server-test-secret", settings.text)

    def test_3d_cache_only_prunes_uncached_child_tiles_from_tileset_json(self):
        # Cache parent.glb and child1.glb, but NOT child2.glb
        self.upstream_response = httpx.Response(200, content=b"glb", headers={"content-type": "model/gltf-binary"})
        self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/parent.glb?session=s1")
        self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/child1.glb?session=s1")

        tileset_doc = {
            "asset": {"version": "1.1"},
            "root": {
                "refine": "REPLACE",
                "geometricError": 32.0,
                "content": {"uri": "/v1/3dtiles/datasets/abc/files/parent.glb?session=s1"},
                "children": [
                    {
                        "refine": "REPLACE",
                        "geometricError": 16.0,
                        "content": {"uri": "/v1/3dtiles/datasets/abc/files/child1.glb?session=s1"},
                    },
                    {
                        "refine": "REPLACE",
                        "geometricError": 16.0,
                        "content": {"uri": "/v1/3dtiles/datasets/abc/files/child2.glb?session=s1"},
                    },
                ],
            },
        }
        self.upstream_response = httpx.Response(
            200,
            content=json.dumps(tileset_doc).encode("utf-8"),
            headers={"content-type": "application/json"},
        )
        self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/sub.json?session=s1")

        # Keep the parent as coverage while refining the available child.
        r_partial = self.client.get("/tiles/3d-cache/tile.googleapis.com/v1/3dtiles/datasets/abc/files/sub.json")
        self.assertEqual(r_partial.status_code, 200)
        pruned_partial = r_partial.json()
        self.assertEqual(pruned_partial["root"]["refine"], "ADD")
        self.assertEqual(len(pruned_partial["root"]["children"]), 1)
        self.assertEqual(pruned_partial["root"]["children"][0]["content"]["uri"],
                         tileset_doc["root"]["children"][0]["content"]["uri"])
        self.assertEqual(pruned_partial["root"]["geometricError"], 32.0)

        # Once child2.glb is also cached, all children of parent.glb are retained
        self.upstream_response = httpx.Response(200, content=b"glb", headers={"content-type": "model/gltf-binary"})
        self.client.get("/tiles/3d/tile.googleapis.com/v1/3dtiles/datasets/abc/files/child2.glb?session=s1")
        r_full = self.client.get("/tiles/3d-cache/tile.googleapis.com/v1/3dtiles/datasets/abc/files/sub.json")
        pruned_full = r_full.json()
        self.assertEqual(pruned_full["root"]["refine"], "REPLACE")
        self.assertEqual(len(pruned_full["root"]["children"]), 2)

    def test_3d_cache_only_retains_descendants_and_resolves_stable_query_keys(self):
        prefix = "/v1/3dtiles/datasets/abc/files/"
        self.upstream_response = httpx.Response(200, content=b"glb", headers={"content-type": "model/gltf-binary"})
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}parent.glb")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}detail.glb?version=1&session=s1")
        tileset_doc = {
            "asset": {"version": "1.1"},
            "root": {
                "refine": "REPLACE", "geometricError": 32,
                "content": {"uri": "parent.glb"},
                "children": [{
                    "geometricError": 16, "content": {"uri": "missing.glb"},
                    "children": [{
                        "geometricError": 0,
                        "content": {"uri": f"https://tile.googleapis.com{prefix}detail.glb?version=1&session=s2"},
                    }],
                }],
            },
        }
        self.upstream_response = httpx.Response(
            200, json=tileset_doc, headers={"content-type": "application/json"},
        )
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}sub.json?version=1")
        result = self.client.get(f"/tiles/3d-cache/tile.googleapis.com{prefix}sub.json?version=1").json()["root"]
        self.assertEqual(result["refine"], "ADD")
        child = result["children"][0]
        self.assertNotIn("content", child)
        self.assertEqual(child["refine"], "REPLACE")
        self.assertEqual(child["children"][0]["content"], tileset_doc["root"]["children"][0]["children"][0]["content"])

    def test_3d_cache_only_retains_external_tileset_with_cached_descendant(self):
        self.upstream_response = httpx.Response(200, content=b"glb", headers={"content-type": "model/gltf-binary"})
        self.client.get("/tiles/3d/tile.googleapis.com/files/parent.glb")
        self.client.get("/tiles/3d/assets.ion.cesium.com/files/detail.glb?version=1")
        self.upstream_response = httpx.Response(200, json={
            "root": {
                "refine": "REPLACE", "geometricError": 8, "content": {"uri": "missing.glb"},
                "children": [{"geometricError": 0, "content": {"uri": "detail.glb?version=1"}}],
            },
        })
        self.client.get("/tiles/3d/assets.ion.cesium.com/files/sub.json?version=1")
        external_uri = "https://assets.ion.cesium.com/files/sub.json?version=1"
        self.upstream_response = httpx.Response(200, json={
            "root": {
                "refine": "REPLACE", "geometricError": 16, "content": {"uri": "parent.glb"},
                "children": [{"geometricError": 0, "content": {"uri": external_uri}}],
            },
        })
        self.client.get("/tiles/3d/tile.googleapis.com/files/main.json")
        root = self.client.get("/tiles/3d-cache/tile.googleapis.com/files/main.json").json()["root"]
        self.assertEqual(root["refine"], "ADD")
        self.assertEqual(root["children"][0]["content"]["uri"], external_uri)
        external_root = self.client.get("/tiles/3d-cache/assets.ion.cesium.com/files/sub.json?version=1").json()["root"]
        self.assertNotIn("content", external_root)
        self.assertEqual(external_root["children"][0]["content"]["uri"], "detail.glb?version=1")


if __name__ == "__main__":
    unittest.main()
