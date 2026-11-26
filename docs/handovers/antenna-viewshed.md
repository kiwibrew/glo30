# Antenna-beam viewshed handover 04

`POST /api/v1/antenna-viewsheds` is implemented on the local `antenna-viewshed` branch, based on `b795b743ea98c469236de57b321e8545ad1eaef3`. It applies a hard-edged geometric beam to the existing terrain viewshed and accepts the same active-account credentials. No settings, migrations, or dependencies were added.

The processor runs GDAL once on the full terrain raster, then applies the horizontal and vertical bounds to the visible cell centres. Both sector edges are inclusive. The observer cell is excluded. GDAL 3.10.3 uses twice the projected CRS semi-major axis for curvature, which is 12,756,274 m in the WGS 84 working grid. The beam filter uses the same value and curvature coefficient. [GDAL 3.10.3 source](https://raw.githubusercontent.com/OSGeo/gdal/v3.10.3/alg/viewshed/viewshed_executor.cpp)

The returned area and pixel count come from the filtered raster. Nonempty masks use the existing polygonisation and vertex budget. Empty masks return HTTP 200 with zero area, zero pixels, and an empty `MultiPolygon`.

## Live Cook Strait probes

The requests ran on 27 November 2026 NZDT against the rebuilt local Compose service. All three used `[174.3160641, -41.20547377]`, a 6 m observer height, a 0 m target height, and a 10 km radius. Example 2 used the published Swagger request unchanged. The authenticated timings include HTTP processing.

| Request | HTTP | Visible pixels | Visible area | Elapsed |
| --- | ---: | ---: | ---: | ---: |
| Standard viewshed | 200 | 100,721 | 90.6489 km² | 0.158 s |
| Example 1, omnidirectional with −10° to +10° elevation | 200 | 100,176 | 90.1584 km² | 0.097 s |
| Example 2, 155° to 185° bearing and −20° to +10° elevation | 200 | 29,067 | 26.1603 km² | 0.082 s |

The omnidirectional mask retained only cells from the standard mask. It excluded 545 cells. Four were within 35 m, including the observer. Beyond 35 m, 94 were above +10° and 447 were below −10°. The lowest elevation angles continued to exclude cells as far away as 569.2 m, farther than the near-observer ring anticipated in the handover.

The returned omnidirectional polygon has about 0.049 m² outside the standard polygon. This is the WGS 84 geodesic area of the difference between the independently simplified GeoJSON geometries. Exact containment was verified on the raster before polygonisation.

The directional GeoJSON vertices farther than 1 km had WGS 84 geodesic bearings from **154.249526° to 185.648247°**. The extreme vertices were 1,415.6 m and 1,371.7 m from the observer, respectively. Both bearings are within 1° of the requested horizontal edges.

The [complete live responses](antenna-viewshed-probes.json) include the request bodies, timings, geometries, and diagnostics. The served OpenAPI response bytes had SHA-256 `929145db851dbfd57a79420d1e517b16ee7d7d35a257431151dd41e0ac4ab8c9`.

## Verification

Checks used Docker Compose with Python 3.14.10 and GDAL 3.10.3.

| Command | Result |
| --- | --- |
| `docker compose build app` | `Image glo30-app Built` |
| `docker compose run --rm app pytest` | 189 passed, 1 skipped, 126 warnings in 6.44 s |
| `docker compose run --rm app pytest --cov=app` | 189 passed, 1 skipped, 126 warnings in 7.69 s. Total coverage was 96% under the existing configuration, including tests. |
| `docker compose run --rm app ruff check .` | `All checks passed!` |
| `docker compose run --rm app ruff format --check .` | `62 files already formatted` |
| `docker compose run --rm app mypy app/` | No issues in 36 source files |

The 21 antenna tests cover the flat-ground annulus, the corrected −5° downtilt and 20° beam, the empty −10° downtilt and 10° beam, inclusive edges, north crossing, omnidirectional behavior, curvature, hill exclusion, ridge occlusion, and exact mask containment. API tests cover authentication, beam bounds, the configured radius limit, and the published example.

Existing tests passed unchanged. The standard Cook Strait response also matched byte-for-byte with the response produced by the base commit's processor and service through the same route. The skipped test is the opt-in S3 integration test. Pytest reported Rasterio's existing affine-transform pending deprecation warning.
