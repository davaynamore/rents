"""Search parameters. The defaults are the original brief; every field can be changed from the page.

  Params.load(path)            read a params json (missing keys keep their defaults)
  resolve_city(p)              fill centre, voivodeship slug and city slug (Open-Meteo geocoding, no key)
"""
import json
import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

# Options a user can require. Each is a tri-state field of Listing (True / None / False);
# "ground_or_lift" is derived: a flat above the ground floor must have a lift.
OPTIONS = ["furnished", "washer", "dishwasher", "ac", "separate_kitchen",
           "garden", "terrace", "parking", "bathtub", "ground_or_lift"]
DEFAULT_REQUIRED = ["furnished", "washer", "dishwasher", "ac", "separate_kitchen"]

VOIVODESHIPS = {
    "dolnoslaskie": "dolnoslaskie", "kujawsko-pomorskie": "kujawsko-pomorskie", "lubelskie": "lubelskie",
    "lubuskie": "lubuskie", "lodzkie": "lodzkie", "malopolskie": "malopolskie", "mazowieckie": "mazowieckie",
    "opolskie": "opolskie", "podkarpackie": "podkarpackie", "podlaskie": "podlaskie", "pomorskie": "pomorskie",
    "slaskie": "slaskie", "swietokrzyskie": "swietokrzyskie", "warminsko-mazurskie": "warminsko-mazurskie",
    "wielkopolskie": "wielkopolskie", "zachodniopomorskie": "zachodniopomorskie",
}
WROCLAW_CENTER = (51.1100, 17.0326)  # Rynek, kept exactly so the default search is unchanged


def slugify(s: str) -> str:
    s = s.replace("ł", "l").replace("Ł", "L")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


@dataclass
class Params:
    city: str = "Wrocław"
    min_rooms: int = 3
    max_total: int = 4500
    radius_km: int = 15
    required: List[str] = field(default_factory=lambda: list(DEFAULT_REQUIRED))
    max_pages: int = 20
    # filled by resolve_city
    city_slug: str = ""
    voivodeship: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None

    @staticmethod
    def load(path: Optional[str]) -> "Params":
        p = Params()
        if path:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            p = Params.from_dict(raw)
        return p

    @staticmethod
    def from_dict(raw: Dict) -> "Params":
        """Validated copy: a value out of range or of the wrong type is rejected, never coerced silently."""
        p = Params()
        if "city" in raw:
            city = str(raw["city"]).strip()
            if not (1 <= len(city) <= 60) or not re.fullmatch(r"[\w .'\-ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+", city):
                raise ValueError("city: 1-60 letters, spaces or hyphens")
            p.city = city
        for key, lo, hi in (("min_rooms", 1, 6), ("max_total", 500, 50000), ("radius_km", 1, 60), ("max_pages", 1, 40)):
            if key in raw:
                v = raw[key]
                if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                    raise ValueError("%s: integer %d..%d" % (key, lo, hi))
                setattr(p, key, v)
        if "required" in raw:
            req = raw["required"]
            if not isinstance(req, list) or any(r not in OPTIONS for r in req):
                raise ValueError("required: a list of %s" % OPTIONS)
            p.required = [o for o in OPTIONS if o in req]  # canonical order, no repeats
        return p

    def public(self) -> Dict:
        """What the page shows and compares: the user-controlled fields only."""
        d = asdict(self)
        return {k: d[k] for k in ("city", "min_rooms", "max_total", "radius_km", "required")}


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "rental-search/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def resolve_city(p: Params) -> Params:
    p.city_slug = slugify(p.city)
    if p.city_slug == "wroclaw":
        p.lat, p.lon = WROCLAW_CENTER
        p.voivodeship = "dolnoslaskie"
        return p
    q = urllib.parse.urlencode({"name": p.city, "count": 10, "language": "pl", "format": "json", "countryCode": "PL"})
    res = (_get_json("https://geocoding-api.open-meteo.com/v1/search?" + q).get("results") or [])
    towns = [r for r in res if str(r.get("feature_code", "")).startswith("PPL")] or res
    if not towns:
        raise ValueError("city not found: %s" % p.city)
    best = max(towns, key=lambda r: r.get("population") or 0)
    p.lat, p.lon = float(best["latitude"]), float(best["longitude"])
    p.city_slug = slugify(best.get("name") or p.city)
    adm = slugify(best.get("admin1") or "").replace("wojewodztwo-", "")
    p.voivodeship = VOIVODESHIPS.get(adm, "")
    return p
