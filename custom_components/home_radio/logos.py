"""Station logos served by Home Assistant itself — `/api/home_radio/logo/<station id>`.

The logos in the station list point at the stations' own sites. Some of those refuse images
embedded elsewhere (403), some are slow or come and go, and a few stations have no logo at all.
So HA fetches each logo once (with a browser User-Agent and no Referer), keeps it in memory and on
disk, and hands the card the copy. Stations with a missing or refused logo fall back to a known
good one (FALLBACK_LOGOS).

No auth: an <img> can't send a token. That's safe because the view only serves the logo of a
station that's in the list (looked up by id) — it can't be pointed at an arbitrary URL."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

import aiohttp
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

LOGO_PATH = "/api/home_radio/logo"
_MEM_KEY = f"{DOMAIN}_logos"
_MAX_BYTES = 2 * 1024 * 1024
_TIMEOUT = aiohttp.ClientTimeout(total=12)
_RETRY_FAILED_S = 30 * 60
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_E_RADIO = "https://cdn.e-radio.gr/logos/gr/big/"

# Used when a station has no logo, or its own logo can't be fetched.
FALLBACK_LOGOS: dict[str, str] = {
    "vanilla_radio": _E_RADIO + "vanillaradio.png",
    "fly_909": _E_RADIO + "flyfm.png",
    "sfaira": _E_RADIO + "sfera.png",
    "sfera_fm": _E_RADIO + "sfera.png",
    "melodia_fm": _E_RADIO + "melodia.png",
    "athens_party": _E_RADIO + "athensparty.png",
}


# Used instead of the station's own logo, where that one is poor (e.g. a tiny favicon).
OVERRIDE_LOGOS: dict[str, str] = {
    "diesi_fm": _E_RADIO + "diesi.png",
}


def logo_urls(station: dict[str, str]) -> list[str]:
    """Where to get [station]'s logo, best first."""
    sid = station.get("id", "")
    urls = (OVERRIDE_LOGOS.get(sid), station.get("logo"), FALLBACK_LOGOS.get(sid))
    return list(dict.fromkeys(u for u in urls if u))


def display_logo(station: dict[str, str]) -> str:
    urls = logo_urls(station)
    return urls[0] if urls else ""


def _find_station(hass: HomeAssistant, station_id: str) -> dict[str, str] | None:
    for data in hass.data.get(DOMAIN, {}).values():
        for station in data["stations"].stations:
            if station["id"] == station_id:
                return station
    return None


def _cache_dir(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(".storage", "home_radio_logos"))


def _name(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()


async def _fetch(hass: HomeAssistant, url: str) -> tuple[bytes, str] | None:
    session = async_get_clientsession(hass)
    try:
        async with session.get(url, headers={"User-Agent": _BROWSER_UA, "Accept": "image/*"},
                               timeout=_TIMEOUT) as resp:
            ctype = resp.headers.get("Content-Type", "").split(";")[0].strip()
            if resp.status != 200 or not ctype.startswith("image/"):
                _LOGGER.debug("home_radio: logo %s -> %s %s", url, resp.status, ctype)
                return None
            if (resp.content_length or 0) > _MAX_BYTES:
                return None
            body = await resp.read()
            if not body or len(body) > _MAX_BYTES:
                return None
            return body, ctype
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("home_radio: logo %s failed: %s", url, err)
        return None


async def async_get_logo(hass: HomeAssistant, url: str) -> tuple[bytes, str] | None:
    """The image at [url]: from memory, then disk, then the web (and then kept)."""
    mem: dict[str, tuple[bytes, str] | float] = hass.data.setdefault(_MEM_KEY, {})
    hit = mem.get(url)
    if isinstance(hit, tuple):
        return hit
    if isinstance(hit, float) and hass.loop.time() - hit < _RETRY_FAILED_S:
        return None  # failed a moment ago: don't hammer the site on every dashboard refresh

    base = _cache_dir(hass) / _name(url)

    def _read() -> tuple[bytes, str] | None:
        try:
            return base.with_suffix(".img").read_bytes(), base.with_suffix(".type").read_text().strip()
        except OSError:
            return None

    got = await hass.async_add_executor_job(_read)
    if got is None:
        got = await _fetch(hass, url)
        if got is not None:
            body, ctype = got

            def _write() -> None:
                base.parent.mkdir(parents=True, exist_ok=True)
                base.with_suffix(".img").write_bytes(body)
                base.with_suffix(".type").write_text(ctype)

            try:
                await hass.async_add_executor_job(_write)
            except OSError as err:
                _LOGGER.debug("home_radio: can't keep logo %s: %s", url, err)
    mem[url] = got if got is not None else hass.loop.time()
    return got


class StationLogoView(HomeAssistantView):
    url = LOGO_PATH + "/{station_id}"
    name = "api:home_radio:logo"
    requires_auth = False

    async def get(self, request: web.Request, station_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        station = _find_station(hass, station_id)
        if station is None:
            return web.Response(status=404)
        for url in logo_urls(station):
            got = await async_get_logo(hass, url)
            if got is not None:
                body, ctype = got
                return web.Response(body=body, content_type=ctype,
                                    headers={"Cache-Control": "public, max-age=86400"})
        return web.Response(status=404)


async def async_prefetch(hass: HomeAssistant, stations: list[dict[str, str]]) -> None:
    """Warms the cache in the background so the first dashboard load already has every logo."""
    for station in stations:
        for url in logo_urls(station):
            if await async_get_logo(hass, url) is not None:
                break
        await asyncio.sleep(0)
