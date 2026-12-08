"""In-process HTTP regression tests; no live service or database."""

import os
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import morecantile
import numpy as np
import rasterio
from fastapi.testclient import TestClient
from rasterio.enums import ColorInterp
from rasterio.errors import NotGeoreferencedWarning
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds

from main import Settings, create_app

ORG = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
FLIGHT = "33333333-3333-4333-8333-333333333333"
ARTIFACT = "odm/code/odm_orthophoto/odm_orthophoto.tif"
TOKEN = "a" * 64  # Test-only credential.
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TILE = morecantile.tms.get("WebMercatorQuad").tile(-79.69, 35.19, 18)
TILE_URL = f"/tiles/{TILE.z}/{TILE.x}/{TILE.y}.png"


class ServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.flight = self.root / "site-id" / ORG / "flights" / FLIGHT
        self.path = self.flight / ARTIFACT
        self.path.parent.mkdir(parents=True)
        self.params = dict(organization_id=ORG, flight_id=FLIGHT, artifact=ARTIFACT)
        self.env = dict(
            COG_STORAGE_PATH=str(self.root),
            TILER_ALLOWED_ORGANIZATIONS=ORG,
            TILER_SERVICE_TOKEN=TOKEN,
        )
        self.write_raster()
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        self.client = self.enterContext(TestClient(create_app()))

    def write_raster(self, path=None, crs="EPSG:3857", alpha=True, declare_alpha=True):
        path = path or self.path
        bounds = tuple(morecantile.tms.get("WebMercatorQuad").xy_bounds(TILE))
        if crs == "EPSG:32617":
            bounds = transform_bounds("EPSG:3857", crs, *bounds)
        data = np.empty((4 if alpha else 3, 256, 256), dtype=np.uint8)
        data[:3] = np.array([50, 150, 200], dtype=np.uint8)[:, None, None]
        if alpha:
            data[3, :, :128] = 255
            data[3, :, 128:] = 0
        # Declare TIFF ExtraSamples at creation time; writing colorinterp
        # afterward did not persist the fourth-band interpretation on Atlas.
        options = {"alpha": "NON-PREMULTIPLIED" if declare_alpha else "UNSPECIFIED"} if alpha else {}
        with rasterio.open(
            path, "w", driver="GTiff", width=256, height=256,
            count=len(data), dtype="uint8", crs=crs,
            transform=from_bounds(*bounds, 256, 256),
            photometric="RGB", **options,
        ) as dst:
            dst.write(data)
        with rasterio.open(path) as ds:
            colors = (ColorInterp.red, ColorInterp.green, ColorInterp.blue)
            if alpha:
                colors += (ColorInterp.alpha if declare_alpha else ColorInterp.undefined,)
            self.assertEqual(ds.colorinterp, colors)

    def get(self, url="/metadata", params=None, headers=AUTH):
        return self.client.get(
            url, params=self.params if params is None else params, headers=headers,
        )

    def test_health_and_only_expected_routes(self):
        response = self.client.get("/health")
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response.headers["cache-control"], "no-store")
        for url in ("/docs", "/openapi.json", "/validate/test", "/cog/info", "/metadata/"):
            with self.subTest(url=url):
                self.assertEqual(self.get(url).status_code, 404)
        self.assertEqual(self.client.post("/metadata").status_code, 405)

    def test_metadata_does_not_expose_path(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["crs"], "EPSG:3857")
        self.assertEqual(data["width"], 256)
        self.assertEqual(data["height"], 256)
        self.assertEqual(data["band_count"], 4)
        self.assertLessEqual(data["minzoom"], data["maxzoom"])
        self.assertNotIn("url", data)
        self.assertNotIn(str(self.root), response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_metadata_uses_actual_projected_crs(self):
        self.write_raster(crs="EPSG:32617", alpha=False)
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        with rasterio.open(self.path) as ds:
            expected = transform_bounds(ds.crs, "EPSG:4326", *ds.bounds)
        self.assertEqual(response.json()["crs"], "EPSG:32617")
        np.testing.assert_allclose(response.json()["geographic_bounds"], expected, atol=1e-7)

    def test_png_preserves_rgb_and_transparent_coverage(self):
        response = self.get(TILE_URL)
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertTrue(response.content.startswith(b"\x89PNG\r\n\x1a\n"))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NotGeoreferencedWarning)
            with MemoryFile(response.content) as mem, mem.open() as img:
                self.assertEqual((img.width, img.height, img.count), (256, 256, 4))
                pixels = img.read()
        self.assertEqual(pixels[:, 128, 64].tolist(), [50, 150, 200, 255])
        self.assertEqual(int(pixels[3, 128, 192]), 0)

    def test_undefined_fourth_band_is_rejected(self):
        self.write_raster(declare_alpha=False)
        for url in ("/metadata", TILE_URL):
            response = self.get(url)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json(), {"detail": "Unsupported RGB raster"})

    def test_authentication_required(self):
        for headers in ({}, {"Authorization": "Bearer wrong"},
                        [("Authorization", AUTH["Authorization"])] * 2):
            with self.subTest(headers_type=type(headers)):
                self.assertEqual(self.get(headers=headers).status_code, 401)
                self.assertEqual(self.get(TILE_URL, headers=headers).status_code, 401)

    def test_scope_and_missing_file(self):
        for params in (dict(self.params, organization_id=OTHER),
                       dict(self.params, flight_id=OTHER)):
            response = self.get(params=params)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(str(self.root), response.text)
        self.path.unlink()
        self.assertEqual(self.get().status_code, 404)

    def test_invalid_and_duplicate_parameters(self):
        for artifact in ("../odm_orthophoto.tif", "/odm_orthophoto.tif",
                         "https://example.invalid/odm_orthophoto.tif",
                         "/vsicurl/example.invalid/odm_orthophoto.tif",
                         "odm/../odm_orthophoto.tif", "odm//odm_orthophoto.tif",
                         "odm\\odm_orthophoto.tif", "%2e%2e/odm_orthophoto.tif",
                         "odm/other.tif", "odm/\x00/odm_orthophoto.tif"):
            with self.subTest(artifact=artifact):
                self.assertEqual(self.get(params=dict(self.params, artifact=artifact)).status_code, 400)
        for params in (list(self.params.items()) + [("artifact", ARTIFACT)],
                       dict(self.params, url="unexpected"), {"artifact": ARTIFACT},
                       dict(self.params, organization_id="../other")):
            self.assertEqual(self.get(params=params).status_code, 400)

    def test_symlink_file_and_directory_rejected(self):
        other = self.root / "outside.tif"
        self.path.rename(other)
        self.path.symlink_to(other)
        self.assertEqual(self.get().status_code, 404)
        self.path.unlink()
        self.path.parent.rmdir()
        outside_dir = self.root / "outside-dir"
        outside_dir.mkdir()
        other.rename(outside_dir / self.path.name)
        self.path.parent.symlink_to(outside_dir, target_is_directory=True)
        self.assertEqual(self.get().status_code, 404)

    def test_bad_raster_and_tile_coordinates(self):
        for url in ("/tiles/999/0/0.png", "/tiles/0/1/0.png",
                    "/tiles/0/-1/0.png", "/tiles/a/0/0.png"):
            self.assertEqual(self.get(url).status_code, 400)
        self.path.write_bytes(b"not a TIFF")
        response = self.get()
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(str(self.root), response.text)

    def test_outside_raster_is_transparent(self):
        url = "/tiles/18/0/0.png"
        response = self.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.get(url).content, response.content)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", NotGeoreferencedWarning)
            with MemoryFile(response.content) as mem, mem.open() as img:
                self.assertEqual((img.width, img.height, img.count), (256, 256, 4))
                self.assertEqual(img.colorinterp[-1], ColorInterp.alpha)
                self.assertFalse(np.any(img.read(4)))

    def test_outside_tile_does_not_hide_errors(self):
        url = "/tiles/18/0/0.png"
        self.assertEqual(self.get(url, headers={}).status_code, 401)
        self.assertEqual(self.get(url, params=dict(self.params, organization_id=OTHER)).status_code, 404)
        self.write_raster(declare_alpha=False)
        self.assertEqual(self.get(url).status_code, 422)
        self.path.write_bytes(b"not a TIFF")
        self.assertEqual(self.get(url).status_code, 422)
        self.path.unlink()
        response = self.get(url)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_cog_filename_is_supported(self):
        cog = self.path.with_name("odm_orthophoto_cog.tif")
        self.path.rename(cog)
        response = self.get(params=dict(self.params, artifact=str(cog.relative_to(self.flight))))
        self.assertEqual(response.status_code, 200, response.text)
        # Filename acceptance does not certify actual COG layout.


class ConfigurationTests(unittest.TestCase):
    def test_configuration_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "site-id").mkdir()
            valid = dict(COG_STORAGE_PATH=tmp, TILER_ALLOWED_ORGANIZATIONS=ORG,
                         TILER_SERVICE_TOKEN=TOKEN)
            settings = Settings.from_env(valid)
            self.assertNotIn(TOKEN, repr(settings))
            for key, value in (("COG_STORAGE_PATH", ""), ("COG_STORAGE_PATH", "relative"),
                               ("TILER_ALLOWED_ORGANIZATIONS", ""),
                               ("TILER_ALLOWED_ORGANIZATIONS", "sandhills"),
                               ("TILER_SERVICE_TOKEN", ""), ("TILER_SERVICE_TOKEN", "short")):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(RuntimeError):
                        Settings.from_env(dict(valid, **{key: value}))
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(RuntimeError):
                    with TestClient(create_app()):
                        pass


if __name__ == "__main__":
    unittest.main()
