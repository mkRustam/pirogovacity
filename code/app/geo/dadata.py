"""DaData Suggestions client.

Suggest and geolocate send ``DADATA_API_KEY`` as ``Authorization: Token``.
``DADATA_SECRET_KEY`` is stored in settings and is not sent. The key is
never written to logs or to the guest response.
"""

from typing import Any

import httpx
from fastapi import HTTPException

from app.config import Settings

SUGGEST_URL = "/suggestions/api/4_1/rs/suggest/address"
GEOLOCATE_URL = "/suggestions/api/4_1/rs/geolocate/address"
REVERSE_RADIUS_METERS = 50
REVERSE_COUNT = 1
SUGGEST_COUNT = 10
MAKHACHKALA_LOCATION = {"region": "Дагестан", "city": "Махачкала"}
_MISSING_KEY = "dadata api key is not configured"
_REQUEST_FAILED = "dadata request failed"


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _coord(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def map_suggestion(raw: object) -> dict[str, object] | None:
    """Normalize one DaData suggestion. Invalid rows are dropped."""
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, dict):
        data = {}
    street = _text(data.get("street_with_type")) or _text(data.get("street"))
    if not street:
        street = _text(data.get("settlement_with_type")) or _text(data.get("settlement"))
    block = _text(data.get("block")) or None
    return {
        "value": _text(raw.get("value")),
        "street": street,
        "house": _house_line(data),
        "block": block,
        "latitude": _coord(data.get("geo_lat")),
        "longitude": _coord(data.get("geo_lon")),
    }


def _house_line(data: dict[str, object]) -> str:
    """House number plus block, for iiko ``line1``."""
    house = _text(data.get("house"))
    block = _text(data.get("block"))
    if not house:
        return ""
    if not block:
        return house
    block_type = _text(data.get("block_type"))
    if block_type:
        return f"{house} {block_type} {block}"
    return f"{house} {block}"


def map_suggestions(payload: object) -> list[dict[str, object]]:
    if not isinstance(payload, dict):
        return []
    raw_items = payload.get("suggestions")
    if not isinstance(raw_items, list):
        return []
    items: list[dict[str, object]] = []
    for raw in raw_items:
        mapped = map_suggestion(raw)
        if mapped is not None:
            items.append(mapped)
    return items


def _api_key(settings: Settings) -> str:
    key = settings.DADATA_API_KEY.strip()
    if not key:
        raise HTTPException(status_code=503, detail=_MISSING_KEY)
    return key


async def _post(
    client: httpx.AsyncClient,
    settings: Settings,
    path: str,
    body: dict[str, Any],
) -> object:
    key = _api_key(settings)
    try:
        response = await client.post(
            path,
            json=body,
            headers={
                "Authorization": f"Token {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail=_REQUEST_FAILED) from None
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=_REQUEST_FAILED)
    try:
        return response.json()
    except ValueError:
        raise HTTPException(status_code=502, detail=_REQUEST_FAILED) from None


async def reverse_geocode(
    client: httpx.AsyncClient,
    settings: Settings,
    latitude: float,
    longitude: float,
) -> list[dict[str, object]]:
    """Nearest house within 50 meters, or an empty list."""
    payload = await _post(
        client,
        settings,
        GEOLOCATE_URL,
        {
            "lat": latitude,
            "lon": longitude,
            "radius_meters": REVERSE_RADIUS_METERS,
            "count": REVERSE_COUNT,
            "language": "ru",
        },
    )
    return map_suggestions(payload)[:REVERSE_COUNT]


async def suggest_address(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
) -> list[dict[str, object]]:
    """Address suggestions limited to Makhachkala."""
    payload = await _post(
        client,
        settings,
        SUGGEST_URL,
        {
            "query": query,
            "count": SUGGEST_COUNT,
            "language": "ru",
            "locations": [MAKHACHKALA_LOCATION],
        },
    )
    return map_suggestions(payload)
