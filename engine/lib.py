"""Shared pieces of the rental search: HTTP, the Listing model, criteria and scoring.

Python 3.9 compatible on purpose: launchd runs /usr/bin/python3 (3.9), same as weather_digest.py.

Tri-state fields: True = the listing says so, None = the listing does not say,
False = the listing explicitly says the opposite. "Not stated" is never treated as "no":
sellers skip equipment fields all the time, and dropping those listings loses most of the market.
"""
import gzip
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUEST_DELAY_S = 0.7  # politeness: one request at a time, with a pause


def http_get(url: str, retries: int = 3, timeout: int = 40) -> str:
    """GET a page as text. Retries only transient failures (5xx, 429, network)."""
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "pl-PL,pl;q=0.9",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                time.sleep(REQUEST_DELAY_S)
                return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                raise  # 403/404 are not transient: do not hammer
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError("GET failed after %d tries: %s (%s)" % (retries, url, last))


# --- criteria -------------------------------------------------------------

# Criteria. These module values are the DEFAULTS; configure(params) replaces them for one run.
MAX_TOTAL_PLN = 4500  # rent + czynsz; media are usually extra and rarely stated
MIN_ROOMS = 3
RADIUS_KM = 15
CITY_SLUG, VOIVODESHIP = "wroclaw", "dolnoslaskie"  # url segments of the searched city
REQUIRED = ["furnished", "washer", "dishwasher", "ac", "separate_kitchen"]  # an explicit "no" on any of these drops the listing

# North / north-east first (the user's preference), by district and nearby villages.
# Names are Wroclaw's: used only when the searched city is Wroclaw. Elsewhere the bearing from the
# centre decides, and a listing with no coordinates is simply not marked.
_WROCLAW_NORTH_PLACES = [
    # Wroclaw: Psie Pole district and the north / north-east neighbourhoods
    "psie pole", "karłowice", "różanka", "sołtysowice", "swojczyce", "zalesie", "zacisze",
    "kowale", "lipa piotrowska", "widawa", "osobowice", "rędzin", "pilczyce", "kozanów",
    "maślice", "pawłowice", "żerniki", "marszowice", "polanowice", "poświętne", "wojnów",
    # north / north-east of the city
    "długołęka", "kiełczów", "wysoka", "domaszczyn", "wisznia mała", "oborniki śląskie",
    "trzebnica", "mirków", "zakrzów", "łozina", "szczodre",
]


NORTH_PLACES = list(_WROCLAW_NORTH_PLACES)


def configure(p) -> None:
    """Apply a params.Params to the criteria above. Call once, before the sources run."""
    global MAX_TOTAL_PLN, MIN_ROOMS, RADIUS_KM, REQUIRED, CENTER, NORTH_PLACES, CITY_SLUG, VOIVODESHIP
    MAX_TOTAL_PLN, MIN_ROOMS, RADIUS_KM = p.max_total, p.min_rooms, p.radius_km
    REQUIRED = list(p.required)
    CITY_SLUG, VOIVODESHIP = p.city_slug or CITY_SLUG, p.voivodeship or VOIVODESHIP
    if p.lat is not None and p.lon is not None:
        CENTER = (p.lat, p.lon)
    NORTH_PLACES = list(_WROCLAW_NORTH_PLACES) if p.city_slug == "wroclaw" else []


@dataclass
class Listing:
    source: str
    id: str
    url: str
    title: str = ""
    price_base: Optional[float] = None
    czynsz: Optional[float] = None
    rooms: Optional[int] = None
    area: Optional[float] = None
    floor: Optional[int] = None          # 0 = ground
    estate: str = "flat"                 # flat | house
    city: str = ""
    district: str = ""
    neighbourhood: str = ""
    furnished: Optional[bool] = None
    washer: Optional[bool] = None
    dishwasher: Optional[bool] = None
    ac: Optional[bool] = None
    parking: Optional[bool] = None
    garden: Optional[bool] = None
    terrace: Optional[bool] = None
    bathtub: Optional[bool] = None
    separate_kitchen: Optional[bool] = None
    lift: Optional[bool] = None
    description: str = ""
    posted: str = ""
    advertiser: str = ""
    score: float = 0.0
    why: List[str] = field(default_factory=list)       # what raised the score
    unknown: List[str] = field(default_factory=list)   # required but not stated
    from_text: List[str] = field(default_factory=list)  # set from free text only (weaker evidence)
    lat: Optional[float] = None
    lon: Optional[float] = None
    also_on: List[str] = field(default_factory=list)   # the same offer on other portals (urls)
    checked: str = ""        # YYYY-MM-DD of the last run in which the portal's own list still showed this listing
    inactive: bool = False   # the portal's detail data says the ad is no longer active

    @property
    def total(self) -> Optional[float]:
        if self.price_base is None:
            return None
        return self.price_base + (self.czynsz or 0)

    def as_dict(self) -> Dict:
        d = asdict(self)
        d["total"] = self.total
        return d


# Text cues. Polish, case-insensitive. Used on top of structured fields.
RE_AC = re.compile(r"klimatyzacj|klimatyzator|air.?condition", re.I)
RE_NO_AC = re.compile(r"bez klimatyzacji|brak klimatyzacji", re.I)
RE_DISH = re.compile(r"zmywark", re.I)
RE_WASH = re.compile(r"pralk", re.I)
RE_FURN = re.compile(r"umeblowan|wyposażon[ey] w meble|w pełni wyposażon", re.I)
RE_UNFURN = re.compile(r"nieumeblowan|bez mebli|puste mieszkanie", re.I)
RE_PARK = re.compile(r"parking|miejsce postojow|garaż|garaz|wiata", re.I)
RE_GARDEN = re.compile(
    r"(?<!botaniczn)\bogr[oó]d(?:ek|ku|em|u)?\b(?!\s+botaniczn)|\bogr[oó]dk\w+|\bz ogrodem", re.I)
RE_TERRACE = re.compile(r"taras", re.I)
RE_TUB = re.compile(r"\bwann[aąyęie]", re.I)
RE_SEP_KITCHEN = re.compile(
    r"(osobn|oddzieln|zamkni[eę]t)\w*\s+kuchni|kuchni\w*\s+(osobna|oddzielna|zamknięta|jest osobn)", re.I
)
RE_ANNEX = re.compile(r"aneks|kuchnia otwarta|otwarta kuchnia|salon z kuchni", re.I)
# Worker / room-by-the-bed accommodation: the price is per place, the "3 rooms" are shared dorms.
RE_WORKERS = re.compile(r"pracownicz|dla pracownik|za osob[ęe]|za łóżk|za miejsce|dla \d+\s*-?\s*\d*\s*os[óo]b", re.I)
MIN_PLAUSIBLE_TOTAL_PLN = 1500  # a 3-room home below this is a per-bed or per-room price, not a flat
RE_ROOMS = re.compile(r"\b(\d)\s*-?\s*(?:pok\b|pok\.|pokoj|pokojow)", re.I)
RE_LIFT = re.compile(r"\bwind[aęy]\b|\bwindą\b", re.I)


CENTER = (51.1100, 17.0326)  # Rynek, Wroclaw


def distance_km(lat: float, lon: float) -> float:
    dy = (lat - CENTER[0]) * 111.2
    dx = (lon - CENTER[1]) * 111.2 * math.cos(math.radians(CENTER[0]))
    return math.hypot(dx, dy)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dy = (lat2 - lat1) * 111.2
    dx = (lon2 - lon1) * 111.2 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, dy)


def is_north_or_northeast(lat: float, lon: float) -> bool:
    """Bearing from the centre between NNW (-20 deg) and ENE (80 deg), at least 1.5 km out.

    Geographic, so it works for any source that has coordinates; sources without them fall back
    to NORTH_PLACES names. The centre itself is neither north nor south.
    """
    dy = (lat - CENTER[0]) * 111.2
    dx = (lon - CENTER[1]) * 111.2 * math.cos(math.radians(CENTER[0]))
    if math.hypot(dx, dy) < 1.5:
        return False
    bearing = math.degrees(math.atan2(dx, dy))  # 0 = north, 90 = east
    return -20.0 <= bearing <= 80.0


SIDES = ("n", "ne", "e", "se", "s", "sw", "w", "nw")  # compass sector codes, clockwise from north
CENTRE_SIDE = "c"  # not a compass sector: the listing is within CENTRE_RADIUS_KM of the centre
CENTRE_RADIUS_KM = 1.5


def side_of(lat: Optional[float], lon: Optional[float]) -> str:
    """Which of 8 compass sectors (45 deg each, centred on the compass points) the listing lies in, seen from
    the centre. CENTRE_SIDE when it is within CENTRE_RADIUS_KM of the centre (no compass side there);
    "" when there are no coordinates."""
    if lat is None or lon is None:
        return ""
    dy = (lat - CENTER[0]) * 111.2
    dx = (lon - CENTER[1]) * 111.2 * math.cos(math.radians(CENTER[0]))
    if math.hypot(dx, dy) < CENTRE_RADIUS_KM:
        return CENTRE_SIDE
    bearing = math.degrees(math.atan2(dx, dy)) % 360.0  # 0 = north, 90 = east
    return SIDES[int((bearing + 22.5) // 45) % 8]


def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s.replace("&nbsp;", " ")).strip()


NEGATION = re.compile(r"\b(bez|brak|nie ma|nie posiada)\s*\S{0,14}$", re.I)


def has(rx: "re.Pattern", text: str) -> bool:
    """True if rx matches somewhere NOT directly after a negation ("bez zmywarki", "brak klimatyzacji")."""
    for m in rx.finditer(text):
        before = text[max(0, m.start() - 24):m.start()]
        if not NEGATION.search(before):
            return True
    return False


def fill_from_text(li: Listing) -> None:
    """Fill tri-state fields the structured data left empty, from title+description.

    A positive cue sets True and records the field in li.from_text (weaker evidence than a form field).
    Nothing is ever set to False from silence; only "bez klimatyzacji" / "nieumeblowane" set False.
    """
    t = "%s %s" % (li.title, li.description)

    def pos(attr: str, rx: "re.Pattern") -> None:
        if getattr(li, attr) is None and has(rx, t):
            setattr(li, attr, True)
            li.from_text.append(attr)

    if li.ac is None and RE_NO_AC.search(t) and not has(RE_AC, t):  # has() skips negated mentions
        li.ac = False
    pos("ac", RE_AC)
    pos("dishwasher", RE_DISH)
    pos("washer", RE_WASH)
    if li.furnished is None and RE_UNFURN.search(t):
        li.furnished = False
    pos("furnished", RE_FURN)
    pos("parking", RE_PARK)
    pos("garden", RE_GARDEN)
    pos("terrace", RE_TERRACE)
    pos("bathtub", RE_TUB)
    pos("lift", RE_LIFT)
    if li.rooms is None:
        m = RE_ROOMS.search(t)
        if m:
            li.rooms = int(m.group(1))
            li.from_text.append("rooms")
    if li.separate_kitchen is None:
        if has(RE_SEP_KITCHEN, t):
            li.separate_kitchen = True
            li.from_text.append("separate_kitchen")
        elif RE_ANNEX.search(t):
            li.separate_kitchen = False


REJECT_REASON = {
    "furnished": "unfurnished",
    "ac": "no air conditioning",
    "separate_kitchen": "kitchenette (aneks), not a separate kitchen",
}


def hard_reject(li: Listing) -> Optional[str]:
    """Reason to drop the listing, or None. Only drops on stated facts, never on silence."""
    if li.total is None:
        return "no price"
    if li.total > MAX_TOTAL_PLN:
        return "total %.0f > %d" % (li.total, MAX_TOTAL_PLN)
    if li.rooms is not None and li.rooms < MIN_ROOMS:
        return "rooms %s < %d" % (li.rooms, MIN_ROOMS)
    if li.total < MIN_PLAUSIBLE_TOTAL_PLN:
        return "implausibly cheap total %.0f (price per bed/room?)" % li.total
    if RE_WORKERS.search("%s %s" % (li.title, li.description)):
        return "worker / shared accommodation"
    if li.lat is not None and li.lon is not None and distance_km(li.lat, li.lon) > RADIUS_KM:
        return "outside the %d km radius" % RADIUS_KM
    if li.inactive:
        return "the portal says the ad is no longer active"
    for attr in REQUIRED:  # only an explicit "no" drops a listing; silence never does
        if attr == "ground_or_lift":
            if li.estate == "flat" and li.floor is not None and li.floor > 0 and li.lift is False:
                return "walk-up above the ground floor (no lift)"
        elif getattr(li, attr, None) is False:
            return REJECT_REASON.get(attr, "required option is stated as absent: " + attr)
    return None


def score(li: Listing) -> None:
    """Rank, and record what is required but not stated. Mutates li."""
    li.score, li.why, li.unknown = 0.0, [], []
    required = [
        ("furnished", "мебель"), ("washer", "стиральная"),
        ("dishwasher", "посудомойка"), ("ac", "кондиционер"),
        ("separate_kitchen", "отдельная кухня"),
    ]
    for attr, label in required:
        v = getattr(li, attr)
        if v is True:
            li.score += 3
        elif v is None:
            li.unknown.append(label)
    if li.estate == "flat":
        if li.floor == 0:
            li.score += 1
        elif li.floor is not None and li.floor > 0 and li.lift is None:
            li.unknown.append("лифт (этаж %d)" % li.floor)
        elif li.lift:
            li.score += 1
    def bonus(attr: str, points: float, label: str) -> None:
        if getattr(li, attr):
            weak = attr in li.from_text
            li.score += points / 2 if weak else points
            li.why.append(label + ("?" if weak else ""))  # "?" = only the free text says so

    bonus("garden", 5, "сад")
    bonus("terrace", 3, "терраса")
    bonus("parking", 3, "парковка")
    bonus("bathtub", 2, "ванна")
    # North / north-east: structured place fields only. The title is not used: "blisko Biskupina"
    # in a title says where the shops are, not where the flat is.
    place = ("%s %s %s" % (li.city, li.district, li.neighbourhood)).lower()
    north = (is_north_or_northeast(li.lat, li.lon) if li.lat is not None and li.lon is not None
             else any(p in place for p in NORTH_PLACES))
    if north:
        li.score += 3
        li.why.append("север/СВ")
    if li.estate == "flat" and li.floor is not None and li.floor >= 2 and li.lift is None:
        li.score -= 2  # a walk-up above the 1st floor is likely: the user asked for ground floor or a lift
    # Cheaper is mildly better; a large budget margin is worth a point or two.
    if li.total is not None:
        li.score += max(0.0, (MAX_TOTAL_PLN - li.total) / 1000.0)


def meets_minimum(li: Listing) -> bool:
    """3+ rooms AND a separate kitchen, both CONFIRMED by the listing.

    These two are the user's minimum ("less is not interesting"), so silence does not satisfy them.
    A listing that is silent on one of them is not dropped (hard_reject only drops stated facts):
    it goes to the last block of the mail, below everything confirmed. Computed on demand, never stored.
    """
    if li.rooms is None or li.rooms < MIN_ROOMS:
        return False
    return li.separate_kitchen is True if "separate_kitchen" in REQUIRED else True


def to_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)
