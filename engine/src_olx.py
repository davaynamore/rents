"""OLX: the list page embeds the whole listing (full description, params, coordinates) in
window.__PRERENDERED_STATE__, so no per-listing request is needed. The JSON API
(/api/v1/offers) answers 403 to a plain client; the HTML page answers 200.
"""
import json
import re
import sys
import urllib.parse
from typing import Dict, Iterator, List, Optional

import lib
from lib import Listing, http_get, strip_tags, fill_from_text

BASE = "https://www.olx.pl/nieruchomosci/%s/wynajem/%s/"
ROOMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def list_url(estate: str, page: int, radius_km: int, price_max: int) -> str:
    kind = {"flat": "mieszkania", "house": "domy"}[estate]
    q = [("search[filter_float_price:to]", price_max)]
    if estate == "flat":  # the house category has no rooms filter: with it the page comes back without a listing
        names = ["one", "two", "three", "four"]  # "four" is 4 and more
        q += [("search[filter_enum_rooms][%d]" % i, n) for i, n in enumerate(names[max(lib.MIN_ROOMS, 1) - 1:])]
    q += [("search[dist]", radius_km), ("page", page)]
    return (BASE % (kind, lib.CITY_SLUG)) + "?" + urllib.parse.urlencode(q)


def state(html: str) -> Dict:
    m = re.search(r'window\.__PRERENDERED_STATE__\s*=\s*"(.*?)";\s*\n', html, re.S)
    if not m:
        raise RuntimeError("OLX: __PRERENDERED_STATE__ not found (layout changed, or blocked)")
    # the state is a JSON string literal that itself holds JSON
    return json.loads(json.loads('"' + m.group(1) + '"'))


def params(ad: Dict) -> Dict[str, Dict]:
    return {p["key"]: p for p in ad.get("params") or []}


def num(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return None


def parse_ad(ad: Dict, estate: str) -> Optional[Listing]:
    price = ((ad.get("price") or {}).get("regularPrice") or {}).get("value")
    if price is None or not ad.get("url"):
        return None
    p = params(ad)

    def val(key: str):
        return (p.get(key) or {}).get("normalizedValue")

    loc = ad.get("location") or {}
    mp = ad.get("map") or {}
    floor_raw = val("floor_select") or ""
    fm = re.match(r"floor_(\d+)$", floor_raw)
    li = Listing(
        source="olx",
        id=str(ad["id"]),
        url=ad["url"],
        title=ad.get("title") or "",
        price_base=float(price),
        czynsz=num(val("rent")),
        rooms=ROOMS.get(val("rooms") or ""),
        area=num(val("m")),
        floor=int(fm.group(1)) if fm else None,
        estate=estate,
        city=loc.get("cityName") or "",
        district=loc.get("districtName") or "",
        lat=mp.get("lat"),
        lon=mp.get("lon"),
        description=strip_tags((ad.get("description") or "").replace("<br />", " ")),
        posted=(ad.get("createdTime") or "")[:10],
        advertiser="business" if ad.get("isBusiness") else "private",
    )
    # Explicit answers: OLX forms store "no" / "Nie" as a real value, unlike silence.
    if val("furniture") == "yes":
        li.furnished = True
    elif val("furniture") == "no":
        li.furnished = False
    if val("winda") == "Tak":
        li.lift = True
    elif val("winda") == "Nie":
        li.lift = False
    park = val("parking")
    if isinstance(park, list) and park:
        li.parking = False if park == ["brak"] else True
    fill_from_text(li)
    return li


def iter_list(estate: str, radius_km: int, price_max: int, max_pages: int = 20) -> Iterator[Listing]:
    total_pages = 1
    page = 1
    while page <= min(total_pages, max_pages):
        lst = (state(http_get(list_url(estate, page, radius_km, price_max), timeout=90)).get("listing") or {}).get("listing")
        if lst is None:
            msg = "OLX %s page %d: no listing block in the page state" % (estate, page)
            if estate == "flat" and page == 1:
                raise RuntimeError(msg + " (layout changed, or blocked)")
            print(msg, file=sys.stderr)  # a house search with no hits looks like this; visible, not fatal
            return
        total_pages = lst.get("totalPages") or 1
        for ad in lst.get("ads") or []:
            li = parse_ad(ad, estate)
            if li:
                yield li
        page += 1
