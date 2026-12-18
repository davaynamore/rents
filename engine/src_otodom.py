"""Otodom: list pages and detail pages both carry the whole payload in __NEXT_DATA__."""
import json
import re
import urllib.parse
from typing import Dict, Iterator, List, Optional

import lib
from lib import Listing, http_get, strip_tags, fill_from_text

BASE = "https://www.otodom.pl"
ROOMS = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5, "SIX": 6, "SEVEN": 7,
         "EIGHT": 8, "NINE": 9, "TEN": 10}
FLOORS = {"GROUND": 0, "FIRST": 1, "SECOND": 2, "THIRD": 3, "FOURTH": 4, "FIFTH": 5,
          "SIXTH": 6, "SEVENTH": 7, "EIGHTH": 8, "NINTH": 9, "TENTH": 10}


def next_data(html: str) -> Dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise RuntimeError("Otodom: __NEXT_DATA__ not found (page layout changed or blocked)")
    return json.loads(m.group(1))


def list_url(estate: str, page: int, radius_km: int, price_max: int, rooms: List[str]) -> str:
    kind = {"flat": "mieszkanie", "house": "dom"}[estate]
    q = {
        "distanceRadius": radius_km,
        "roomsNumber": "[" + ",".join(rooms) + "]",
        "priceMax": price_max,
        "limit": 72,
        "page": page,
        "by": "LATEST",
        "direction": "DESC",
    }
    # voivodeship/county/commune/city: for a city with county rights all three names are the city itself
    return "%s/pl/wyniki/wynajem/%s/%s/%s/%s/%s?%s" % (
        BASE, kind, lib.VOIVODESHIP, lib.CITY_SLUG, lib.CITY_SLUG, lib.CITY_SLUG, urllib.parse.urlencode(q, safe="[],"))


def _loc(item: Dict):
    """(city, district, neighbourhood). Otodom's 'district' level is one of Wroclaw's 5 old districts;
    the finer names (Maslice, Zalesie, ...) sit one level lower as 'residential'."""
    city = district = hood = ""
    for loc in ((item.get("location") or {}).get("reverseGeocoding") or {}).get("locations") or []:
        lvl = loc.get("locationLevel")
        if lvl == "city_or_village":
            city = loc.get("name", "")
        elif lvl == "district":
            district = loc.get("name", "")
        elif lvl == "residential":
            hood = loc.get("name", "")
    return city, district, hood


def parse_item(item: Dict, estate: str) -> Listing:
    city, district, hood = _loc(item)
    price = (item.get("totalPrice") or {}).get("value")  # verified equal to the detail page's base price
    czynsz = (item.get("rentPrice") or {}).get("value")
    adv = item.get("extendedAdvertiserType") or ""
    return Listing(
        source="otodom",
        id=str(item["id"]),
        url="%s/pl/oferta/%s" % (BASE, item["slug"]),
        title=item.get("title") or "",
        price_base=float(price) if price is not None else None,
        czynsz=float(czynsz) if czynsz is not None else None,
        rooms=ROOMS.get(item.get("roomsNumber") or ""),
        area=item.get("areaInSquareMeters"),
        floor=FLOORS.get(item.get("floorNumber") or ""),
        estate=estate,
        city=city,
        district=district,
        neighbourhood=hood,
        posted=(item.get("dateCreated") or "")[:10],
        advertiser=adv,
    )


def iter_list(estate: str, radius_km: int, price_max: int, rooms: List[str],
              max_pages: int = 20) -> Iterator[Listing]:
    page, total_pages = 1, 1
    while page <= min(total_pages, max_pages):
        d = next_data(http_get(list_url(estate, page, radius_km, price_max, rooms)))
        ads = d["props"]["pageProps"]["data"]["searchAds"]
        total_pages = ads["pagination"]["totalPages"]
        for it in ads["items"]:
            yield parse_item(it, estate)
        page += 1


def fetch_detail_raw(li: Listing) -> Dict:
    return next_data(http_get(li.url))["props"]["pageProps"]["ad"]


def apply_detail(li: Listing, ad: Dict) -> None:
    """Merge structured detail fields into the listing, then fall back to the text."""
    t = ad.get("target") or {}
    equip = set(t.get("Equipment_types") or [])
    extras = set(t.get("Extras_types") or [])
    li.description = strip_tags(ad.get("description") or "")
    # Measured on live ads: an active ad carries status == "active" and no shouldShowExpiredAdPage.
    # The value of a removed ad was NOT observed; anything other than "active" is treated as inactive.
    if ad.get("shouldShowExpiredAdPage") or (ad.get("status") not in (None, "active")):
        li.inactive = True
    co = (ad.get("location") or {}).get("coordinates") or {}
    if co.get("latitude") is not None and co.get("longitude") is not None:
        li.lat, li.lon = float(co["latitude"]), float(co["longitude"])
    # Structured fields are positive-only: a missing value means "not stated".
    if "furniture" in equip:
        li.furnished = True
    if "washing_machine" in equip:
        li.washer = True
    if "dishwasher" in equip:
        li.dishwasher = True
    if "air_conditioning" in equip or "air_conditioning" in extras:
        li.ac = True
    if "garage" in extras or "parking" in extras or "parking_space" in extras:
        li.parking = True
    if "garden" in extras:
        li.garden = True
    if "terrace" in extras:
        li.terrace = True
    if "separate_kitchen" in extras:
        li.separate_kitchen = True
    if "lift" in extras or "elevator" in extras:
        li.lift = True
    if li.czynsz is None and t.get("Rent") is not None:
        li.czynsz = float(t["Rent"])
    fill_from_text(li)


def vocab(ad: Dict) -> Dict[str, List[str]]:
    t = ad.get("target") or {}
    return {k: list(t.get(k) or []) for k in
            ("Equipment_types", "Extras_types", "Media_types", "Security_types", "Floor_no")}
