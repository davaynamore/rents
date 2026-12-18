"""Gratka and Morizon (one platform, two skins): list pages carry schema.org ld+json,
detail pages are server-rendered HTML with label / value pairs on separate lines.

The ld+json on a list page only has name, url, price and a truncated description: everything else
(rooms, floor, kitchen type, equipment, czynsz) comes from the detail page.
"""
import json
import re
import urllib.error
from typing import Dict, Iterator, List, Optional

import lib
from lib import Listing, http_get, strip_tags, fill_from_text

def base_url(site: str, estate: str) -> str:
    """First list page for the searched city. Rooms are filtered by the portal only for flats; houses
    have no rooms filter on either portal, so the engine's own rooms check does that job."""
    slug, rmin = lib.CITY_SLUG, lib.MIN_ROOMS
    if site == "gratka":
        if estate == "flat":
            return "https://gratka.pl/nieruchomosci/mieszkania/%s/wynajem?liczba-pokoi[min]=%d" % (slug, rmin)
        return "https://gratka.pl/nieruchomosci/domy/%s/wynajem" % slug
    if estate == "flat":
        return "https://www.morizon.pl/do-wynajecia/mieszkania/%s/?ps[number_of_rooms_from]=%d" % (slug, rmin)
    return "https://www.morizon.pl/do-wynajecia/domy/%s/" % slug


DETAIL_TIMEOUT_S = 90  # measured: 5 s on Gratka, 27 s on Morizon for one page

STOP_HEADINGS = {
    "Udogodnienia", "Wyposażenie", "Lokalizacja i najbliższa okolica", "Zadaj pytania ogłoszeniodawcy",
    "Informacje o budynku", "Parametry i stan nieruchomości", "Informacje o ogłoszeniodawcy",
    "Szczegóły ogłoszenia", "Finansowanie zakupu",
}


def parse_list(html: str, site: str, estate: str) -> List[Listing]:
    out: List[Listing] = []
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            graph = json.loads(block).get("@graph") or []
        except ValueError:
            continue
        for n in graph:
            if n.get("@type") != "Product":
                continue
            url = n.get("url") or ""
            m = re.search(r"(?:/ob/|mzn)(\d+)", url)
            offer = n.get("offers") or {}
            if not m or offer.get("price") is None:
                continue
            title = n.get("name") or ""
            am = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", title)
            out.append(Listing(
                source=site, id=m.group(1), url=url, title=title,
                area=float(am.group(1).replace(",", ".")) if am else None,
                price_base=float(offer["price"]), estate=estate,
                description=strip_tags(n.get("description") or ""),
            ))
    return out


def page_url(site: str, estate: str, page: int) -> str:
    """Page 1 must carry no `page` parameter: `page=1` answers 404 (measured on both portals)."""
    base = base_url(site, estate)
    if page == 1:
        return base
    return base + ("&" if "?" in base else "?") + "page=%d" % page


def iter_list(site: str, estate: str, max_pages: int = 20) -> Iterator[Listing]:
    seen = set()
    for page in range(1, max_pages + 1):
        try:
            html = http_get(page_url(site, estate, page), timeout=DETAIL_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            if e.code == 404 and page > 1:  # both portals answer 404 for a page past the last one (measured: houses have 1 page)
                return
            raise
        items = parse_list(html, site, estate)
        fresh = [li for li in items if li.id not in seen]
        if not fresh:  # a page past the end repeats the last one or is empty
            if page == 1:
                raise RuntimeError("%s/%s: no listings parsed on the first page (layout changed?)" % (site, estate))
            return
        for li in fresh:
            seen.add(li.id)
            yield li


def page_lines(html: str) -> List[str]:
    h = re.sub(r"<svg.*?</svg>", " ", html, flags=re.S)
    h = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", h, flags=re.S)
    return [l.strip() for l in re.sub(r"<[^>]+>", "\n", h).split("\n") if l.strip()]


def value_after(lines: List[str], label: str) -> Optional[str]:
    """First line equal to `label` that is followed by a value; the value is the next line."""
    for i, l in enumerate(lines[:-1]):
        if l == label:
            return lines[i + 1]
    return None


def section(lines: List[str], heading: str) -> List[str]:
    """Items listed under `heading` (e.g. Wyposażenie) up to the next known heading."""
    for i, l in enumerate(lines):
        if l == heading:
            items = []
            for x in lines[i + 1:]:
                if x in STOP_HEADINGS:
                    break
                items.append(x)
                if len(items) > 30:
                    break
            return items
    return []


def num(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    m = re.search(r"\d[\d\s]*(?:[.,]\d+)?", s.replace("\xa0", " "))
    return float(m.group(0).replace(" ", "").replace(",", ".")) if m else None


def apply_detail(li: Listing, html: str) -> None:
    lines = page_lines(html)
    rooms = num(value_after(lines, "Liczba pokoi"))
    li.rooms = int(rooms) if rooms else li.rooms
    li.area = num(value_after(lines, "Pow. całkowita")) or li.area

    floor = value_after(lines, "Piętro")
    if floor:
        if re.search(r"parter", floor, re.I):
            li.floor = 0
        else:
            f = num(floor)
            li.floor = int(f) if f is not None else None
        if re.search(r"z wind", floor, re.I):
            li.lift = True

    kitchen = value_after(lines, "Typ kuchni") or ""
    if re.search(r"osobn|oddzieln", kitchen, re.I):
        li.separate_kitchen = True
    elif re.search(r"aneks|otwart|połączon", kitchen, re.I):
        li.separate_kitchen = False

    costs = value_after(lines, "Dodatkowe koszty") or ""
    m = re.search(r"Czynsz administracyjny:\s*([\d\s]+)", costs)
    if m:
        li.czynsz = num(m.group(1))

    equip = " ".join(section(lines, "Wyposażenie") + section(lines, "Udogodnienia"))
    if re.search(r"\bMeble\b|Umeblowan", equip):
        li.furnished = True
    if re.search(r"Pralk", equip):
        li.washer = True
    if re.search(r"Zmywark", equip):
        li.dishwasher = True
    if re.search(r"Klimatyzacj", equip):
        li.ac = True
    if re.search(r"Winda", equip):
        li.lift = True
    if re.search(r"Parking|Garaż|Miejsce postojowe", equip):
        li.parking = True
    if re.search(r"Ogród|Ogródek", equip):
        li.garden = True
    if re.search(r"Taras", equip):
        li.terrace = True
    if re.search(r"Wanna", equip):
        li.bathtub = True

    # Location: "<street> , dolnośląskie , <city> , <district> [, <neighbourhood>]".
    if "Lokalizacja i najbliższa okolica" in lines:
        i = lines.index("Lokalizacja i najbliższa okolica")
        toks = []
        for x in lines[i + 1:i + 14]:
            if x.startswith("Sprawdź"):
                break
            if x != ",":
                toks.append(x)
        if "dolnośląskie" in toks:
            j = toks.index("dolnośląskie")
            li.city = toks[j + 1] if len(toks) > j + 1 else ""
            li.district = toks[j + 2] if len(toks) > j + 2 else ""
            li.neighbourhood = toks[j + 3] if len(toks) > j + 3 else ""

    # Full description (the list page only had a truncated one), plus the short tag lines
    # that precede it ("winda", "kuchnia osobna", "miejsce parkingowe").
    if "Opis nieruchomości" in lines and "Pokaż cały opis" in lines:
        k = lines.index("Opis nieruchomości")
        end = lines.index("Pokaż cały opis", k)
        start = k
        while start > 0 and k - start < 8 and len(lines[start - 1]) < 40:
            start -= 1
        li.description = " ".join(lines[start:k] + lines[k + 1:end])
    d = value_after(lines, "Data dodania")
    m = re.match(r"(\d\d)\.(\d\d)\.(\d{4})$", d or "")
    if m:
        li.posted = "%s-%s-%s" % (m.group(3), m.group(2), m.group(1))
    fill_from_text(li)
