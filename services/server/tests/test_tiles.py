import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main, tiles, virtual_cameras
from app.tile_3d_index import Google3DIndex


class TileCacheTests(unittest.TestCase):
    def setUp(self):
        tiles._index_stop.clear()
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

    def test_server_ion_endpoint_accepts_only_valid_renderer_credential(self):
        url = "/api/cesium-ion/auto/v1/assets/2275207/endpoint"
        self.upstream_response = httpx.Response(200, json={
            "externalType": "3DTILES",
            "options": {"url": "https://tile.googleapis.com/v1/3dtiles/root.json?key=provider-key"},
            "attributions": [],
        })
        with patch.object(tiles, "CESIUM_ION_TOKEN", "server-test-secret"), \
             patch.object(tiles, "get_current_user", return_value=None), \
             patch.object(virtual_cameras, "_renderer_secret", "renderer-test-secret"):
            self.client.cookies.set("virtual_camera_renderer", "wrong")
            self.assertEqual(self.client.get(url).status_code, 401)
            self.client.cookies.set("virtual_camera_renderer", "renderer-test-secret")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("server-test-secret", response.text)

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

    def test_3d_cache_only_recovers_compatible_older_descriptor_content(self):
        prefix = "/v1/3dtiles/datasets/example/files/"
        self.upstream_response = httpx.Response(200, content=b"old detail")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}old.glb?version=1")
        self.upstream_response = httpx.Response(200, content=b"current parent")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}parent.glb")

        def descriptor(parent, detail, *, error=4, version=1):
            return {"asset": {"version": "1.1"}, "root": {
                "boundingVolume": {"box": [1, 2, 3]}, "geometricError": 8,
                "content": {"uri": parent}, "children": [{
                    "boundingVolume": {"box": [4, 5, 6]}, "geometricError": error,
                    "content": {"uri": f"{detail}?version={version}"},
                }],
            }}

        old = descriptor("old-parent.glb", "old.glb")
        current = descriptor("parent.glb", "new.glb")
        self.upstream_response = httpx.Response(200, json=old)
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}old.json")
        self.upstream_response = httpx.Response(200, json=current)
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}current.json")
        requests_before = len(self.requests)
        response = self.client.get(f"/tiles/3d-cache/tile.googleapis.com{prefix}current.json")
        self.assertEqual(len(self.requests), requests_before)
        self.assertEqual(response.status_code, 200)
        root = response.json()["root"]
        self.assertEqual(root["content"]["uri"], "parent.glb")
        recovered_uri = root["children"][0]["content"]["uri"]
        self.assertEqual(recovered_uri, f"https://tile.googleapis.com{prefix}old.glb?version=1")
        self.assertEqual(self.client.get(f"/tiles/3d-cache/tile.googleapis.com{prefix}old.glb?version=1").content,
                         b"old detail")
        self.assertEqual(self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}current.json").json(), current)

        for incompatible in (descriptor("parent.glb", "new.glb", error=3),
                             descriptor("parent.glb", "new.glb", version=2)):
            self.upstream_response = httpx.Response(200, json=incompatible)
            self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}incompatible.json")
            result = self.client.get(f"/tiles/3d-cache/tile.googleapis.com{prefix}incompatible.json").json()
            self.assertNotIn("children", result["root"])

        self.upstream_response = httpx.Response(200, content=b"later detail")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}later.glb?version=1")
        self.upstream_response = httpx.Response(200, json=descriptor("parent.glb", "later.glb"))
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}later.json")
        self.upstream_response = httpx.Response(200, json=descriptor("parent.glb", "another-missing.glb"))
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}later-current.json")
        later = self.client.get(f"/tiles/3d-cache/tile.googleapis.com{prefix}later-current.json").json()
        self.assertEqual(later["root"]["children"][0]["content"]["uri"],
                         f"https://tile.googleapis.com{prefix}later.glb?version=1")

    def test_3d_recovery_does_not_stat_every_missing_tile_in_every_version(self):
        prefix = "v1/3dtiles/datasets/example/files/"
        count = 80
        for version in range(16):
            descriptor = {
                "root": {
                    "boundingVolume": {"box": [1, 2, 3]}, "geometricError": 8,
                    "children": [
                        {"geometricError": 1, "content": {"uri": f"v{version}-tile{i}.glb"}}
                        for i in range(count)
                    ],
                },
            }
            path, _, _ = tiles.provider_3d_paths("tile.googleapis.com", f"{prefix}v{version}.json", "")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(descriptor))

        with patch.object(tiles, "provider_3d_paths", wraps=tiles.provider_3d_paths) as paths:
            response = self.client.get(f"/tiles/3d-cache/tile.googleapis.com/{prefix}v0.json")
        self.assertEqual(response.status_code, 200)
        self.assertLess(paths.call_count, count * 3)

    def test_3d_recovery_indexes_new_geometry_after_descriptor_scan(self):
        prefix = "/v1/3dtiles/datasets/example/files/"
        for name, uri in (("old", "old.glb"), ("current", "missing.glb")):
            self.upstream_response = httpx.Response(200, json={
                "root": {"boundingVolume": {"box": [1, 2, 3]}, "geometricError": 1,
                         "content": {"uri": uri}},
            })
            self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}{name}.json")
        route = f"/tiles/3d-cache/tile.googleapis.com{prefix}current.json"
        self.assertNotIn("content", self.client.get(route).json()["root"])
        self.upstream_response = httpx.Response(200, content=b"newly cached geometry")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}old.glb")
        self.assertEqual(self.client.get(route).json()["root"]["content"]["uri"],
                         f"https://tile.googleapis.com{prefix}old.glb")
        with patch.object(tiles, "prune_uncached_3d_tileset_bytes",
                          wraps=tiles.prune_uncached_3d_tileset_bytes) as prune:
            self.assertIn("content", self.client.get(route).json()["root"])
            prune.assert_not_called()
            cached_tile, _, _ = tiles.provider_3d_paths("tile.googleapis.com", f"{prefix}old.glb", "")
            cached_tile.unlink()
            self.assertNotIn("content", self.client.get(route).json()["root"])
            prune.assert_called_once()

    def test_concurrent_cached_descriptor_requests_share_recovery(self):
        prefix = "v1/3dtiles/datasets/example/files/"
        self.upstream_response = httpx.Response(200, content=b"geometry")
        self.client.get(f"/tiles/3d/tile.googleapis.com/{prefix}tile.glb")
        self.upstream_response = httpx.Response(200, json={
            "root": {"boundingVolume": {"box": [1, 2, 3]}, "geometricError": 1,
                     "content": {"uri": "tile.glb"}},
        })
        self.client.get(f"/tiles/3d/tile.googleapis.com/{prefix}sub.json")
        path, _, _ = tiles.provider_3d_paths("tile.googleapis.com", f"{prefix}sub.json", "")
        raw = path.read_bytes()
        tiles.cached_google_descriptors()
        with patch.object(tiles, "prune_uncached_3d_tileset_bytes",
                          wraps=tiles.prune_uncached_3d_tileset_bytes) as prune:
            with ThreadPoolExecutor(max_workers=8) as executor:
                results = list(executor.map(
                    lambda _: tiles.recovered_google_tileset_bytes(raw, "tile.googleapis.com", path),
                    range(8),
                ))
            self.assertTrue(all(result == results[0] for result in results))
            prune.assert_called_once()

    def test_persistent_index_survives_restart_without_scanning_descriptors(self):
        prefix = "/v1/3dtiles/datasets/example/files/"
        self.upstream_response = httpx.Response(200, content=b"cached geometry")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}old.glb?session=secret")
        for name, uri in (("old", "old.glb?session=secret"), ("current", "missing.glb?session=new")):
            self.upstream_response = httpx.Response(200, json={
                "root": {"boundingVolume": {"box": [1, 2, 3]}, "geometricError": 1,
                         "content": {"uri": uri}},
            })
            self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}{name}.json")
        route = f"/tiles/3d-cache/tile.googleapis.com{prefix}current.json"
        self.assertIn("content", self.client.get(route).json()["root"])

        database = self.directory / "cache" / "google-3d-index.sqlite3"
        with sqlite3.connect(database) as connection:
            blobs = [row[0] for row in connection.execute("SELECT references_blob FROM descriptors")]
        self.assertTrue(blobs)
        self.assertTrue(all(b"secret" not in zlib.decompress(blob) for blob in blobs))

        with tiles._persistent_index_lock:
            tiles._persistent_index.close()
            tiles._persistent_index = None
        tiles._descriptor_index_root = None
        tiles._recovery_cache.clear()
        with patch("app.tile_3d_index.os.walk", side_effect=AssertionError("unexpected full scan")):
            recovered = self.client.get(route).json()["root"]["content"]["uri"]
        self.assertEqual(recovered, f"https://tile.googleapis.com{prefix}old.glb")
        tiles._recovery_cache.clear()
        old_path, _, _ = tiles.provider_3d_paths("tile.googleapis.com", f"{prefix}old.json", "")
        read_bytes = Path.read_bytes

        def guarded_read(path):
            if path == old_path:
                raise AssertionError("candidate descriptor was reparsed")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", guarded_read):
            self.assertEqual(self.client.get(route).json()["root"]["content"]["uri"],
                             f"https://tile.googleapis.com{prefix}old.glb")

    def test_auto_writes_update_persistent_index_before_cached_only_request(self):
        prefix = "/v1/3dtiles/datasets/example/files/"
        self.upstream_response = httpx.Response(200, content=b"new geometry")
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}tile.glb")
        self.upstream_response = httpx.Response(200, json={
            "root": {"boundingVolume": {"box": [1, 2, 3]}, "geometricError": 1,
                     "content": {"uri": "tile.glb"}},
        })
        self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}sub.json")
        database = self.directory / "cache" / "google-3d-index.sqlite3"
        with sqlite3.connect(database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM descriptors").fetchone()[0], 1)
        status = self.client.get("/api/tile-cache/3d-index").json()
        self.assertFalse(status["ready"])
        self.assertEqual((status["files"], status["descriptors"]), (2, 1))
        tiles.cached_google_descriptors()
        self.assertTrue(self.client.get("/api/tile-cache/3d-index").json()["ready"])

    def test_persistent_index_reconciles_external_changes_and_interrupted_scan(self):
        cache = self.directory / "cache"
        root = cache / "3d" / "tile.googleapis.com" / "files"
        root.mkdir(parents=True)
        old = root / "old.glb"
        old.write_bytes(b"old")
        index = Google3DIndex(cache)
        self.addCleanup(index.close)
        stop = threading.Event()
        stop.set()
        self.assertFalse(index.reconcile(stop))
        self.assertFalse(index.complete())
        stop.clear()
        self.assertTrue(index.reconcile(stop))
        self.assertIn("files/old.glb", index.snapshot()[1])
        with patch.object(index, "_read_entry", side_effect=AssertionError("unchanged file was reparsed")):
            self.assertTrue(index.reconcile(stop))
        old.unlink()
        new = root / "new.glb"
        new.write_bytes(b"new")
        self.assertTrue(index.reconcile(stop))
        self.assertEqual(index.snapshot()[1], {"files/new.glb"})
        new.write_bytes(b"replacement with an older timestamp")
        os.utime(new, ns=(1_000_000_000, 1_000_000_000))
        self.assertTrue(index.reconcile(stop))
        with sqlite3.connect(cache / "google-3d-index.sqlite3") as connection:
            self.assertEqual(connection.execute(
                "SELECT mtime_ns, size FROM files WHERE path='files/new.glb'"
            ).fetchone(), (new.stat().st_mtime_ns, new.stat().st_size))
        previous = new.stat()
        new.write_bytes(b"x" * previous.st_size)
        os.utime(new, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertTrue(index.reconcile(stop))
        with sqlite3.connect(cache / "google-3d-index.sqlite3") as connection:
            self.assertEqual(connection.execute(
                "SELECT ctime_ns FROM files WHERE path='files/new.glb'"
            ).fetchone()[0], new.stat().st_ctime_ns)

    def test_existing_index_schema_upgrades_without_reparsing(self):
        cache = self.directory / "cache"
        root = cache / "3d" / "tile.googleapis.com" / "files"
        root.mkdir(parents=True)
        tile = root / "existing.glb"
        tile.write_bytes(b"geometry")
        stat = tile.stat()
        with sqlite3.connect(cache / "google-3d-index.sqlite3") as connection:
            connection.executescript("""
                CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE files (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL);
                CREATE TABLE descriptors (path TEXT PRIMARY KEY, shape TEXT NOT NULL, references_blob BLOB NOT NULL);
                INSERT INTO metadata VALUES ('complete', '1');
                PRAGMA user_version=1;
            """)
            connection.execute("INSERT INTO files VALUES (?, ?, ?)",
                               ("files/existing.glb", stat.st_mtime_ns, stat.st_size))
        index = Google3DIndex(cache)
        self.addCleanup(index.close)
        with patch.object(index, "_read_entry", side_effect=AssertionError("unchanged file was reparsed")):
            self.assertTrue(index.reconcile(threading.Event()))
        with sqlite3.connect(cache / "google-3d-index.sqlite3") as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.execute(
                "SELECT ctime_ns FROM files WHERE path='files/existing.glb'"
            ).fetchone()[0], tile.stat().st_ctime_ns)

    def test_external_descriptor_change_is_reconciled_for_recovery(self):
        prefix = "/v1/3dtiles/datasets/example/files/"
        self.upstream_response = httpx.Response(200, content=b"geometry")
        for name in ("old.glb", "new.glb"):
            self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}{name}")

        def doc(uri):
            return {"root": {"boundingVolume": {"box": [1, 2, 3]}, "geometricError": 1,
                             "content": {"uri": uri}}}

        for name, uri in (("old", "old.glb"), ("current", "missing.glb")):
            self.upstream_response = httpx.Response(200, json=doc(uri))
            self.client.get(f"/tiles/3d/tile.googleapis.com{prefix}{name}.json")
        route = f"/tiles/3d-cache/tile.googleapis.com{prefix}current.json"
        self.assertEqual(self.client.get(route).json()["root"]["content"]["uri"],
                         f"https://tile.googleapis.com{prefix}old.glb")
        path, _, _ = tiles.provider_3d_paths("tile.googleapis.com", f"{prefix}old.json", "")
        path.write_text(json.dumps(doc("new.glb")))
        tiles.reconcile_google_index()
        self.assertEqual(self.client.get(route).json()["root"]["content"]["uri"],
                         f"https://tile.googleapis.com{prefix}new.glb")

    def test_existing_index_remains_readable_while_reconciling(self):
        cache = self.directory / "cache"
        root = cache / "3d" / "tile.googleapis.com" / "files"
        root.mkdir(parents=True)
        (root / "existing.glb").write_bytes(b"existing")
        index = Google3DIndex(cache)
        self.addCleanup(index.close)
        stop = threading.Event()
        self.assertTrue(index.reconcile(stop))
        (root / "new.glb").write_bytes(b"new")
        started = threading.Event()
        release = threading.Event()
        original_read = index._read_entry

        def slow_read(path):
            started.set()
            if not release.wait(5):
                raise TimeoutError("reconciliation test timed out")
            return original_read(path)

        with patch.object(index, "_read_entry", side_effect=slow_read):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(index.reconcile, stop)
                try:
                    self.assertTrue(started.wait(5))
                    self.assertTrue(index.status()["ready"])
                    self.assertIn("files/existing.glb", index.snapshot()[1])
                finally:
                    release.set()
                self.assertTrue(future.result(timeout=5))

    def test_startup_preindexes_cache_in_background(self):
        path, _, _ = tiles.provider_3d_paths("tile.googleapis.com", "files/tile.glb", "")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"geometry")
        app = FastAPI()
        app.include_router(tiles.router)
        with TestClient(app) as client:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = client.get("/api/tile-cache/3d-index").json()
                if status["ready"]:
                    break
                time.sleep(0.01)
            self.assertTrue(status["ready"])
            self.assertEqual(status["files"], 1)


if __name__ == "__main__":
    unittest.main()
