# Internal raster service contract

Scope: first tiler increment for
[Drone Pilot Upload #45](https://github.com/precision-sustainable-ag/drone-pilot-upload/issues/45).
This is an internal service contract, not the public viewer route or final
App 1 publication schema. The processing API and frontend must be adapted
before integrated operation. Do not launch legacy public-facing tilers.

## Configuration and trust

- COG_STORAGE_PATH: required absolute storage root containing site-id.
- TILER_ALLOWED_ORGANIZATIONS: required comma-separated canonical lowercase
  organization GUIDs; no wildcard.
- TILER_SERVICE_TOKEN: required 64 lowercase hexadecimal characters, generated
  randomly for each allocation (e.g. secrets.token_hex(32)). Supply privately
  to both services. Never commit, log or forward to browsers.
- PORT: internal port, default 8000. main.py binds 127.0.0.1, disables access
  logs and proxy-header interpretation; the later launcher must preserve these
  settings. Mount only the authorized data read-only.

The token authenticates the processing API, not end users. Browser authorization,
flight visibility, publication readiness and the choice of product reference are
the processing API's responsibility. The tiler has no MongoDB access and cannot
independently establish publication readiness. Loopback is not authentication.
The organization scope limits the tiler's independent filesystem authority.

## HTTP interface

Only GET operations are registered; no factory routes, automatic documentation,
CORS, redirects or arbitrary rendering parameters.

| Route | Result |
| --- | --- |
| /health | 200 JSON {"status":"ok"} after configuration startup; no credential or data details |
| /metadata | Authenticated JSON raster metadata |
| /tiles/{z}/{x}/{y}.png | Authenticated image/png, 256 by 256 |

Both raster operations require Authorization: Bearer <allocation token> and
exactly one of each query parameter:

- organization_id: canonical organization GUID.
- flight_id: canonical flight GUID.
- artifact: flight-relative POSIX path, percent-encoded once for HTTP transport.

Use the HTTP client's query-parameter encoder, not string concatenation.
Unknown and duplicate parameters are rejected. After standard HTTP decoding,
only ASCII alphanumeric, underscore, dash and dot path segments beginning with
an alphanumeric character are accepted. Empty segments, traversal, absolute
paths, URI schemes, backslashes, GDAL VSI references and residual percent
escapes are rejected. Canonical paths are under
site-id/<organization_id>/flights/<flight_id>/<artifact>. Symlinks anywhere
below site-id are rejected, including otherwise in-root symlinks. The operator
may configure a trusted root alias; the service canonicalizes it at startup.
Only regular files with basename odm_orthophoto.tif or
odm_orthophoto_cog.tif are supported in this increment. This is a provisional
orthophoto filename allowlist, not a requirement on the future descriptor in
#41. The original TIFF is supported for controlled integration experiments,
not automatic publication or fallback. No COG validation is implied by name.

Metadata returns geographic_bounds (WGS84 west/south/east/north from actual CRS),
minzoom, maxzoom, crs, width, height and band_count. It never returns the
filesystem reference. Tile coordinates are XYZ within WebMercatorQuad; PNG
rendering uses RGB bands 1/2/3 and bilinear reading/reprojection, with the
rio-tiler mask used for transparency. Only uint8 RGB or RGBA GeoTIFFs with
a CRS are supported. External sidecars are disabled; producer-managed internal
masks/alpha and overviews are expected. This visualization policy is not a
scientific resampling or measurement contract.

200: valid tile request for an authorized, readable raster, including a
fully transparent 256 by 256 RGBA PNG when tile rendering raises
TileOutsideBounds. This represents no coverage, not a missing artifact.
Partially covered tiles retain their original RGB and alpha rendering.
400: malformed reference, query or coordinates.
401: missing/invalid service credential.
404: outside organization scope or absent/disallowed filesystem object.
422: unreadable or unsupported raster.
500: unexpected service error (generic response).
Responses are non-cacheable (Cache-Control: no-store). The later proxy must
preserve the intended status and image bytes without exposing internal details.

## Limits and deployment assumptions

The filesystem root and producer-generated artifacts must be trusted and not
adversarially mutated during resolution/opening. Canonical checks plus read-only
mounts do not protect against host-side concurrent replacement, hard links,
malicious TIFF content or compromised producer processes. Do not bind arbitrary
user upload trees. The fixed driver and local path checks are not a general
sandbox for untrusted GDAL inputs. OS-level permissions and allocation
isolation, OOD authenticated routing, and log confidentiality require separate
verification. No external cache or performance claim; synchronous FastAPI
handlers keep blocking raster operations off the event loop, but worker and
storage capacity must be measured later.

Observed Atlas feasibility: Python 3.14.10, rio-tiler 9.4.14, Rasterio 1.5.2,
GDAL 3.12.2, PROJ 9.8.1, NumPy 2.5.5, PyProj 3.8.0, Morecantile 7.1.0.
Synthetic raster and one actual App 1 orthophoto rendered successfully using
rio-tiler directly. HTTP, alpha boundaries, dependency additions and Ceres
are not established by those experiments. Direct dependencies are pinned;
transitive lock and image digest are deferred to packaging.
