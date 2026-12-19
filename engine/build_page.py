#!/usr/bin/env python3
"""Build the static GitHub Pages site.

  build_page.py [--out site/]

Writes site/index.html (one self-contained file, no external requests) and site/.nojekyll.
The page embeds NO listings: only the default search parameters. A visitor's results are collected by a
search started from the page and kept in that visitor's own browser, so a fresh browser always starts empty.
The page is generated, never edited.
"""
import argparse
import html
import json
import os
import sqlite3
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
from lib import Listing, meets_minimum  # noqa: E402
from params import Params  # noqa: E402

SNIPPET_CHARS = 280  # a teaser only: the full text stays on the portal that owns it
CARD_FIELDS = [
    "source", "id", "url", "title", "rooms", "area", "floor", "estate", "city", "district", "neighbourhood",
    "furnished", "washer", "dishwasher", "ac", "parking", "garden", "terrace", "bathtub", "separate_kitchen",
    "lift", "posted", "score", "why", "unknown", "from_text", "also_on", "czynsz", "total", "checked",
]


def first_seen_dates() -> dict:
    """{ 'source:id': 'YYYY-MM-DD' } from the mail's seen-table: the day a listing first appeared.
    A listing not in the table has not been mailed yet, so the page treats it as new."""
    path = os.path.join(HERE, "state.db")
    if not os.path.exists(path):
        return {}
    try:
        c = sqlite3.connect(path)
        rows = c.execute("SELECT source, id, date(first_seen, 'unixepoch', 'localtime') FROM seen").fetchall()
        c.close()
    except sqlite3.Error:
        return {}
    return {"%s:%s" % (s, i): d for s, i, d in rows}


def card(d: dict, first_seen: dict) -> dict:
    known = set(Listing.__dataclass_fields__)
    li = Listing(**{k: v for k, v in d.items() if k in known})
    out = {k: d.get(k) for k in CARD_FIELDS}
    out["id"] = "%s:%s" % (d["source"], d["id"])
    out["side"] = lib.side_of(li.lat, li.lon)  # computed from the coordinates, which the card itself omits
    out["first_seen"] = first_seen.get(out["id"])  # None = not mailed yet = new
    out["minimum"] = meets_minimum(li)  # computed here, from the same rule the mail uses
    out["snippet"] = html.unescape(d.get("description") or "")[:SNIPPET_CHARS].strip()  # portals send &gt; etc.; the page escapes on output
    return out


def embed(obj) -> str:
    """JSON for a <script type=application/json>: '<' is escaped so ad text can never close the tag."""
    return json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def build_data(rows: list, first_seen: dict, profile: Params, on_demand: bool) -> dict:
    """The object the page embeds. `profile` is what the rows were COLLECTED with: the page compares the
    user's parameters against it to tell a filter it can apply from a search that has to be run again."""
    listings = sorted((card(d, first_seen) for d in rows), key=lambda c: (not c["minimum"], -c["score"]))
    return {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sources": sorted({c["source"] for c in listings}),
        "profile": profile.public(),
        "run_id": os.environ.get("GITHUB_RUN_ID"),  # lets the page check a result belongs to the run it started
        "on_demand": on_demand,  # a user-triggered search: no "new since" information exists for it
        "listings": listings,
    }


def empty_data(profile: Params) -> dict:
    """What the published page embeds: the default parameters and no listings. `generated` stays empty so the
    build is byte-identical from day to day and the daily publish has nothing to commit."""
    return {"generated": "", "sources": [], "profile": profile.public(), "run_id": None, "on_demand": True, "listings": []}


def write_data(path: str, rows: list, profile: Params, on_demand: bool) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(build_data(rows, {} if on_demand else first_seen_dates(), profile, on_demand), f, ensure_ascii=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "site"))
    args = ap.parse_args()

    data = empty_data(Params())
    tpl = open(os.path.join(HERE, "site_template.html"), encoding="utf-8").read()
    marker = "/*__DATA__*/null"
    assert tpl.count(marker) == 1, "template data marker must appear exactly once"
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "index.html"), "w", encoding="utf-8") as f:
        f.write(tpl.replace(marker, embed(data)))
    open(os.path.join(args.out, ".nojekyll"), "w").close()
    print("site: no listings embedded -> %s" % os.path.join(args.out, "index.html"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
