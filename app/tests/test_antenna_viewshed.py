import math
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import pytest_asyncio
import rasterio
from httpx import AsyncClient
from pyproj import CRS
from rasterio.transform import from_origin
from shapely.geometry.base import BaseGeometry

from app.config import Settings, settings
from app.models.user import User
from app.schemas.viewshed import AntennaViewshedRequest, ViewshedRequest
from app.services.s3_tiles import S3TileService
from app.services.viewshed import ViewshedProcessor

ENDPOINT = "/api/v1/antenna-viewsheds"
SWAGGER_EXAMPLE = {
    "observer_coordinates": [174.3160641, -41.20547377],
    "observer_height_agl_m": 6,
    "target_height_agl_m": 0,
    "radius_m": 10_000,
    "azimuth_deg": 170,
    "horizontal_beamwidth_deg": 30,
    "vertical_beamwidth_deg": 30,
    "downtilt_deg": 5,
}
RESOLUTION = 30


def antenna_request(**overrides: float) -> AntennaViewshedRequest:
    return AntennaViewshedRequest.model_validate(
        SWAGGER_EXAMPLE
        | {
            "observer_height_agl_m": 30,
            "radius_m": 1_200,
            "azimuth_deg": 0,
            "horizontal_beamwidth_deg": 360,
            "vertical_beamwidth_deg": 20,
            "downtilt_deg": 0,
        }
        | overrides
    )


def local_crs() -> CRS:
    request = antenna_request()
    return ViewshedProcessor._local_crs(request.longitude, request.latitude)


def write_local_dem(path: Path, dem: np.ndarray) -> None:
    height, width = dem.shape
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=1,
        width=width,
        height=height,
        dtype="float32",
        crs=local_crs(),
        transform=from_origin(
            -width * RESOLUTION / 2, height * RESOLUTION / 2, RESOLUTION, RESOLUTION
        ),
        nodata=-9999,
    ) as dataset:
        dataset.write(dem, 1)


@pytest.fixture
def flat_dem(tmp_path: Path) -> Path:
    path = tmp_path / "flat.tif"
    write_local_dem(path, np.full((671, 671), 100, dtype=np.float32))
    return path


@pytest.fixture
def polygonized_masks(monkeypatch: pytest.MonkeyPatch) -> list[np.ndarray]:
    masks = []
    polygonize = ViewshedProcessor._polygonize

    def record(self: ViewshedProcessor, visible: np.ndarray, affine: Any) -> BaseGeometry:
        masks.append(visible.copy())
        return polygonize(self, visible, affine)

    monkeypatch.setattr(ViewshedProcessor, "_polygonize", record)
    return masks


@pytest.mark.parametrize(
    ("height", "downtilt", "width", "inner_deg", "outer_deg"),
    [(300, 30, 10, 35, 25), (30, -5, 20, 5, None)],
)
def test_flat_dem_radial_footprint(
    flat_dem: Path,
    polygonized_masks: list[np.ndarray],
    height: float,
    downtilt: float,
    width: float,
    inner_deg: float,
    outer_deg: float | None,
) -> None:
    processor = ViewshedProcessor(Settings(_env_file=None, dem_resolution_m=RESOLUTION))
    request = antenna_request(
        observer_height_agl_m=height, downtilt_deg=downtilt, vertical_beamwidth_deg=width
    )

    result = processor.process([flat_dem], request, beam=request)

    (mask,) = polygonized_masks
    offsets = (np.arange(mask.shape[0]) - mask.shape[0] // 2) * RESOLUTION
    distance = np.hypot(offsets[:, None], offsets)
    inner = height / math.tan(math.radians(inner_deg))
    outer = request.radius_m if outer_deg is None else height / math.tan(math.radians(outer_deg))
    assert abs(float(distance[mask].min()) - inner) <= RESOLUTION
    assert abs(float(distance[mask].max()) - outer) <= RESOLUTION
    assert mask[(distance >= inner + RESOLUTION) & (distance <= outer - RESOLUTION)].all()
    assert not mask[(distance < inner - RESOLUTION) | (distance > outer + RESOLUTION)].any()
    assert result.visible_pixel_count == np.count_nonzero(mask)
    assert result.visible_area_sq_km == result.visible_pixel_count * RESOLUTION**2 / 1_000_000


def test_horizontal_sector_wrap_omnidirectional_and_inclusive_edges() -> None:
    processor = ViewshedProcessor(
        Settings(_env_file=None, dem_resolution_m=RESOLUTION, earth_curvature=False)
    )
    affine, width, height = processor._output_grid(1_200)
    dem = np.full((height, width), 100, dtype=np.float32)
    mid = width // 2
    crs = local_crs()

    def apply(azimuth: float, beamwidth: float) -> np.ndarray:
        visible = np.ones_like(dem, dtype=bool)
        request = antenna_request(
            observer_height_agl_m=0, azimuth_deg=azimuth, horizontal_beamwidth_deg=beamwidth
        )
        processor._apply_antenna_beam(visible, dem, affine, crs, request)
        return visible

    north = apply(350, 30)
    assert north[mid - 30, mid - 13 : mid + 3].all()  # Bearings 336.6° through 3.8°
    assert not north[mid - 30, mid - 14]  # Bearing 335.0° rounded, just outside
    assert not north[mid - 30, mid + 3]  # Bearing 5.7°

    sector = apply(0, 90)
    assert sector[mid - 1, mid - 1 : mid + 2].all()  # Both ±45° edges
    assert not sector[mid - 1, mid - 2]
    assert not sector[mid - 1, mid + 2]

    all_bearings = apply(0, 360)
    np.testing.assert_array_equal(all_bearings, apply(271, 360))
    assert np.count_nonzero(all_bearings) == dem.size - 1
    assert not all_bearings[mid, mid]


def test_vertical_sector_includes_both_edges_and_uses_target_height() -> None:
    processor = ViewshedProcessor(
        Settings(_env_file=None, dem_resolution_m=RESOLUTION, earth_curvature=False)
    )
    affine, width, height = processor._output_grid(60)
    dem = np.full((height, width), 100, dtype=np.float32)
    visible = np.ones_like(dem, dtype=bool)
    mid = width // 2
    dem[mid - 1, mid] = 90  # -45° after adding the 10 m target height
    dem[mid + 1, mid] = 150  # +45°
    dem[mid, mid - 1] = 89
    dem[mid, mid + 1] = 151
    request = antenna_request(target_height_agl_m=10, vertical_beamwidth_deg=90)

    processor._apply_antenna_beam(visible, dem, affine, local_crs(), request)

    assert visible[mid - 1, mid]
    assert visible[mid + 1, mid]
    assert not visible[mid, mid - 1]
    assert not visible[mid, mid + 1]


@pytest.mark.parametrize("earth_curvature", [True, False])
def test_vertical_sector_uses_gdal_curvature_drop(earth_curvature: bool) -> None:
    processor = ViewshedProcessor(
        Settings(
            _env_file=None,
            dem_resolution_m=RESOLUTION,
            earth_curvature=earth_curvature,
            refraction_coefficient=0.25,
        )
    )
    affine, width, height = processor._output_grid(300)
    dem = np.full((height, width), 100, dtype=np.float32)
    visible = np.ones_like(dem, dtype=bool)
    drop = 0.75 * 300**2 / (2 * 6_378_137)
    request = antenna_request(
        target_height_agl_m=30,
        vertical_beamwidth_deg=0.0000001,
        downtilt_deg=math.degrees(math.atan2(drop, 300)),
    )

    processor._apply_antenna_beam(visible, dem, affine, local_crs(), request)

    assert bool(visible[0, width // 2]) is earth_curvature


def test_terrain_mask_keeps_only_cells_visible_inside_beam(
    tmp_path: Path, polygonized_masks: list[np.ndarray]
) -> None:
    processor = ViewshedProcessor(Settings(_env_file=None, dem_resolution_m=RESOLUTION))
    request = antenna_request()
    _, width, height = processor._output_grid(request.radius_m)
    dem = np.full((height, width), 100, dtype=np.float32)
    mid = width // 2
    hill = (mid - 10, mid)
    ridge = (mid, mid + 10)
    behind_ridge = (mid, mid + 20)
    dem[hill] = 280
    dem[mid - 3 : mid + 4, mid + 10] = 280
    path = tmp_path / "terrain.tif"
    write_local_dem(path, dem)

    processor.process([path], ViewshedRequest.model_validate(request.model_dump()))
    beam_result = processor.process([path], request, beam=request)

    standard, beam = polygonized_masks
    assert standard[hill] and not beam[hill]
    assert standard[ridge] and not beam[ridge]
    assert request.beam_lower_elevation_deg < math.degrees(math.atan2(-30, 600))
    assert not standard[behind_ridge] and not beam[behind_ridge]
    assert 0 < beam_result.visible_pixel_count < np.count_nonzero(standard)
    assert not (beam & ~standard).any()


@pytest_asyncio.fixture
async def auth(create_test_user: Callable[..., Awaitable[User]]) -> dict[str, str]:
    await create_test_user()
    return {"Authorization": "Bearer test-bearer-token"}


@pytest.fixture
def flat_tiles(flat_dem: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_tiles(
        _self: S3TileService, longitude: float, latitude: float, radius_m: float
    ) -> list[Path]:
        assert [longitude, latitude] == SWAGGER_EXAMPLE["observer_coordinates"]
        assert radius_m > 0
        return [flat_dem]

    monkeypatch.setattr(S3TileService, "get_tiles", get_tiles)


async def test_antenna_viewshed_requires_active_account(
    client: AsyncClient, create_test_user: Callable[..., Awaitable[User]]
) -> None:
    anonymous = await client.post(ENDPOINT, json=SWAGGER_EXAMPLE)
    await create_test_user(is_active=False)
    inactive = await client.post(
        ENDPOINT, json=SWAGGER_EXAMPLE, headers={"Authorization": "Bearer test-bearer-token"}
    )

    assert anonymous.status_code == 401
    assert anonymous.headers["www-authenticate"] == "Bearer"
    assert inactive.status_code == 403


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("azimuth_deg", -0.1),
        ("azimuth_deg", 360),
        ("horizontal_beamwidth_deg", 0),
        ("horizontal_beamwidth_deg", 360.1),
        ("vertical_beamwidth_deg", 0),
        ("vertical_beamwidth_deg", 180.1),
        ("downtilt_deg", -90.1),
        ("downtilt_deg", 90.1),
    ],
)
async def test_invalid_beam_bounds(
    client: AsyncClient, auth: dict[str, str], field: str, value: float
) -> None:
    response = await client.post(ENDPOINT, json=SWAGGER_EXAMPLE | {field: value}, headers=auth)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]


@pytest.mark.parametrize(
    ("azimuth", "horizontal", "vertical", "downtilt", "lower", "upper"),
    [(0, 360, 180, -90, 0, 90), (359.9, 0.1, 0.1, 90, -90, -89.95)],
)
@pytest.mark.usefixtures("flat_tiles")
async def test_valid_beam_bounds_and_clamped_edges(
    client: AsyncClient,
    auth: dict[str, str],
    azimuth: float,
    horizontal: float,
    vertical: float,
    downtilt: float,
    lower: float,
    upper: float,
) -> None:
    response = await client.post(
        ENDPOINT,
        json=SWAGGER_EXAMPLE
        | {
            "radius_m": 10,
            "azimuth_deg": azimuth,
            "horizontal_beamwidth_deg": horizontal,
            "vertical_beamwidth_deg": vertical,
            "downtilt_deg": downtilt,
        },
        headers=auth,
    )

    assert response.status_code == 200
    properties = response.json()["properties"]
    assert properties["beam_lower_elevation_deg"] == pytest.approx(lower)
    assert properties["beam_upper_elevation_deg"] == pytest.approx(upper)
    assert properties["visible_pixel_count"] == 0  # The grid contains only the observer


@pytest.mark.usefixtures("flat_tiles")
async def test_published_swagger_example_is_accepted(
    client: AsyncClient, auth: dict[str, str]
) -> None:
    schema = await client.get("/openapi.json", headers=auth)
    assert schema.status_code == 200
    document = schema.json()
    operation = document["paths"][ENDPOINT]["post"]
    assert operation["tags"] == ["Viewsheds"]
    request_schema = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    example = document["components"]["schemas"][request_schema.split("/")[-1]]["example"]
    assert example == SWAGGER_EXAMPLE

    response = await client.post(ENDPOINT, json=example, headers=auth)

    assert response.status_code == 200
    feature = response.json()
    assert feature["type"] == "Feature"
    assert feature["geometry"]["type"] in {"Polygon", "MultiPolygon"}
    properties = feature["properties"]
    assert {field: properties[field] for field in example} == example
    assert properties["beam_lower_elevation_deg"] == -20
    assert properties["beam_upper_elevation_deg"] == 10
    assert properties["visible_pixel_count"] > 0


@pytest.mark.usefixtures("flat_tiles")
async def test_uptilt_above_flat_ground_returns_empty_without_polygonizing(
    client: AsyncClient, auth: dict[str, str], polygonized_masks: list[np.ndarray]
) -> None:
    response = await client.post(
        ENDPOINT,
        json=antenna_request(downtilt_deg=-10, vertical_beamwidth_deg=10).model_dump(mode="json"),
        headers=auth,
    )

    assert response.status_code == 200
    feature = response.json()
    assert feature["properties"]["visible_pixel_count"] == 0
    assert feature["properties"]["visible_area_sq_km"] == 0
    assert feature["geometry"] == {"type": "MultiPolygon", "coordinates": []}
    assert polygonized_masks == []


async def test_antenna_viewshed_reuses_configured_radius_limit(
    client: AsyncClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_radius_m", 900)

    response = await client.post(ENDPOINT, json=SWAGGER_EXAMPLE, headers=auth)

    assert response.status_code == 422
    assert response.json()["detail"] == "radius_m must not exceed 900 metres"
