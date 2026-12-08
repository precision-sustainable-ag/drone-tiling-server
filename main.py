"""Restricted internal RGB raster service for Drone Data Viewer."""

import hmac
import logging
import math
import os
import re
import stat
import struct
import zlib
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import morecantile
import rasterio
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from rasterio.crs import CRS
from rasterio.enums import ColorInterp
from rasterio.errors import RasterioError
from rio_tiler.errors import RioTilerError, TileOutsideBounds
from rio_tiler.io import Reader

LOG = logging.getLogger(__name__)
TMS = morecantile.tms.get("WebMercatorQuad")
TOKEN_PATTERN = re.compile(r"[0-9a-f]{64}")
SEGMENT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ORTHOPHOTO_NAMES = {"odm_orthophoto.tif", "odm_orthophoto_cog.tif"}
QUERY_KEYS = {"organization_id", "flight_id", "artifact"}


def transparent_tile():
    """Build a deterministic 256x256 RGBA PNG with zero alpha."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data +
                struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))

    # Each scanline starts with filter type zero, followed by zero RGBA bytes.
    header = struct.pack(">IIBBBBB", 256, 256, 8, 6, 0, 0, 0)
    pixels = bytes(256 * (1 + 256 * 4))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


EMPTY_TILE_PNG = transparent_tile()


def canonical_guid(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError, TypeError):
        return False


@dataclass(frozen=True)
class Settings:
    site_root: Path
    organizations: frozenset[str]
    token: str = field(repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        raw_root = env.get("COG_STORAGE_PATH", "")
        organizations = frozenset(
            item.strip()
            for item in env.get("TILER_ALLOWED_ORGANIZATIONS", "").split(",")
            if item.strip()
        )
        token = env.get("TILER_SERVICE_TOKEN", "")
        if not raw_root or not Path(raw_root).is_absolute():
            raise RuntimeError("COG_STORAGE_PATH must be an absolute directory")
        if not organizations or not all(map(canonical_guid, organizations)):
            raise RuntimeError("TILER_ALLOWED_ORGANIZATIONS requires canonical GUIDs")
        if not TOKEN_PATTERN.fullmatch(token):
            raise RuntimeError("TILER_SERVICE_TOKEN requires 64 lowercase hex characters")
        try:
            site_root = Path(raw_root).resolve(strict=True) / "site-id"
            if site_root.is_symlink() or not site_root.is_dir():
                raise OSError
        except (OSError, ValueError, RuntimeError):
            raise RuntimeError("Configured site-id directory is unavailable") from None
        return cls(site_root, organizations, token)


def authenticate(request: Request):
    settings = request.app.state.settings
    headers = request.headers.getlist("authorization")
    expected = "Bearer " + settings.token
    if (
        len(headers) != 1
        or not hmac.compare_digest(headers[0].encode("utf-8"), expected.encode("ascii"))
    ):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
    return settings


def resolve_artifact(settings, organization_id, flight_id, artifact):
    """Resolve a trusted producer's local TIFF; reject links beneath site-id."""
    if not canonical_guid(organization_id) or not canonical_guid(flight_id):
        raise HTTPException(400, "Invalid raster reference")
    if organization_id not in settings.organizations:
        raise HTTPException(404, "Raster unavailable")

    parts = artifact.split("/")
    if (
        len(artifact) > 512
        or not all(SEGMENT_PATTERN.fullmatch(part) for part in parts)
        or parts[-1] not in ORTHOPHOTO_NAMES
    ):
        raise HTTPException(400, "Invalid raster reference")

    flight_root = settings.site_root / organization_id / "flights" / flight_id
    components = [organization_id, "flights", flight_id, *parts]
    candidate = settings.site_root
    try:
        for index, part in enumerate(components):
            candidate = candidate / part
            mode = candidate.lstat().st_mode
            if index == len(components) - 1:
                if not stat.S_ISREG(mode):
                    raise OSError
            elif not stat.S_ISDIR(mode):
                raise OSError
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(flight_root):
            raise OSError
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(404, "Raster unavailable") from None
    return resolved


def requested_artifact(request: Request):
    settings = authenticate(request)
    pairs = request.query_params.multi_items()
    if len(pairs) != len(QUERY_KEYS) or {key for key, _ in pairs} != QUERY_KEYS:
        raise HTTPException(400, "Invalid raster parameters")
    return resolve_artifact(settings, **dict(pairs))


@contextmanager
def open_rgb(path):
    # Only the GTiff driver; do not discover external sidecars. Published
    # inputs are trusted, immutable local files, not arbitrary uploaded TIFFs.
    try:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", PROJ_NETWORK="OFF"):
            with rasterio.open(path, "r", driver="GTiff") as dataset:
                colors = (ColorInterp.red, ColorInterp.green, ColorInterp.blue)
                if (
                    dataset.driver != "GTiff"
                    or dataset.crs is None
                    or dataset.colorinterp not in (colors, colors + (ColorInterp.alpha,))
                    or any(dtype != "uint8" for dtype in dataset.dtypes)
                ):
                    raise HTTPException(422, "Unsupported RGB raster")
                with Reader(None, dataset=dataset, tms=TMS) as src:
                    yield src
    except TileOutsideBounds:
        raise HTTPException(404, "Tile outside raster") from None
    except (RasterioError, RioTilerError, OSError, ValueError):
        LOG.warning("Raster operation failed")
        raise HTTPException(422, "Raster unreadable") from None


def tile_coordinates(z, x, y):
    values = (z, x, y)
    if any(not re.fullmatch(r"(0|[1-9][0-9]{0,9})", value) for value in values):
        raise HTTPException(400, "Invalid tile coordinates")
    z, x, y = map(int, values)
    if not TMS.minzoom <= z <= TMS.maxzoom or not (0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(400, "Invalid tile coordinates")
    return z, x, y


def create_app():
    @asynccontextmanager
    async def lifespan(application):
        application.state.settings = Settings.from_env()
        yield

    application = FastAPI(
        title="Internal RGB raster service",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )

    @application.middleware("http")
    async def no_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.exception_handler(Exception)
    async def unexpected_error(request, exc):
        LOG.error("Unexpected raster service error: %s", type(exc).__name__)
        return JSONResponse(
            {"detail": "Raster service error"}, status_code=500,
            headers={"Cache-Control": "no-store"},
        )

    @application.get("/health")
    def health(request: Request):
        if request.query_params:
            raise HTTPException(400, "Invalid health parameters")
        return {"status": "ok"}

    @application.get("/metadata")
    def metadata(request: Request):
        path = requested_artifact(request)
        with open_rgb(path) as src:
            bounds = src.get_geographic_bounds(CRS.from_epsg(4326))
            if not all(math.isfinite(value) for value in bounds):
                raise HTTPException(422, "Invalid raster bounds")
            return {
                "geographic_bounds": list(bounds),
                "minzoom": src.minzoom,
                "maxzoom": src.maxzoom,
                "crs": str(src.crs),
                "width": src.width,
                "height": src.height,
                "band_count": src.dataset.count,
            }

    @application.get("/tiles/{z}/{x}/{y}.png")
    def tile(request: Request, z: str, x: str, y: str):
        path = requested_artifact(request)
        z, x, y = tile_coordinates(z, x, y)
        with open_rgb(path) as src:
            try:
                image = src.tile(
                    x, y, z, tilesize=256, indexes=(1, 2, 3),
                    resampling_method="bilinear", reproject_method="bilinear",
                )
            except TileOutsideBounds:
                # An authorized, valid raster has no coverage here.
                # Do not translate missing files or other errors into imagery.
                return Response(EMPTY_TILE_PNG, media_type="image/png")
            return Response(image.render(img_format="PNG"), media_type="image/png")

    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")),
        access_log=False, proxy_headers=False,
    )
