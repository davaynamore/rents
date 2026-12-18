#!/usr/bin/env python3
"""Rental search for Wroclaw and surroundings.

  run.py --dry-run [--pages N] [--source NAME ...]   collect, filter, merge duplicates, rank; print; send nothing
  run.py                                             same, then mail only NEW listings and push the site

State: ~/.rental-search/state.db (details cache + listings already seen).
Sources run in SOURCE_ORDER. The same offer on several portals is merged into the first one met,
so the order is also the preference for which portal's page is the "main" link.
"""
import argparse
import json
import subprocess
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import lib  # noqa: E402
import params as params_mod  # noqa: E402
from lib import Listing, hard_reject, meets_minimum, score  # noqa: E402
import notify  # noqa: E402
import src_gratka  # noqa: E402
import src_olx  # noqa: E402
import src_otodom  # noqa: E402

DB_PATH = os.path.join(HERE, "state.db")
OUT_DIR = os.path.join(HERE, "last")
DETAIL_TTL_S = 3 * 24 * 3600
ESTATES = ("flat", "house")


def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS details (source TEXT, id TEXT, fetched REAL, json TEXT, "
              "PRIMARY KEY (source, id))")
    c.execute("CREATE TABLE IF NOT EXISTS seen (source TEXT, id TEXT, first_seen REAL, "
              "PRIMARY KEY (source, id))")
    return c


def cached(c: sqlite3.Connection, li: Listing) -> Optional[Listing]:
    row = c.execute("SELECT fetched, json FROM details WHERE source=? AND id=?", (li.source, li.id)).fetchone()
    if row and time.time() - row[0] < DETAIL_TTL_S:
        d = json.loads(row[1])
        d.pop("total", None)
        known = set(Listing.__dataclass_fields__)
        return Listing(**{k: v for k, v in d.items() if k in known})  # tolerate older cache rows
    return None


def store(c: sqlite3.Connection, li: Listing) -> None:
    c.execute("INSERT OR REPLACE INTO details VALUES (?,?,?,?)",
              (li.source, li.id, time.time(), json.dumps(li.as_dict(), ensure_ascii=False)))
    c.commit()


def prefilter(li: Listing) -> str:
    """Cheap checks on list-page data only, to skip detail requests for hopeless listings."""
    if li.price_base is None:
        return "no price"
    if li.total > lib.MAX_TOTAL_PLN:
        return "total over budget"
    if li.rooms is not None and li.rooms < lib.MIN_ROOMS:
        return "too few rooms"
    return ""


def same_offer(a: Listing, b: Listing) -> bool:
    """Called for two listings with equal base price and area. Different portals only; a stated
    difference (district, or coordinates more than 1.5 km apart) means two different flats."""
    if a.source == b.source:
        return False  # one portal's own twins are separate offers (identical units of one agency)
    if a.district and b.district and a.district.casefold() != b.district.casefold():
        return False
    if None not in (a.lat, a.lon, b.lat, b.lon) and lib.haversine_km(a.lat, a.lon, b.lat, b.lon) > 1.5:
        return False
    return True


ABSORBED: Dict[Tuple[str, str], set] = {}  # (source, id) of a master -> portals whose copy it already holds


def find_master(candidates: List[Listing], li: Listing) -> Optional[Listing]:
    """One offer has at most ONE copy per portal. A master that already holds a copy from li's
    portal is a different flat with the same price and area (measured: one Otodom card had
    swallowed two Gratka offers on different streets)."""
    for m in candidates:
        if li.source not in ABSORBED.get((m.source, m.id), ()) and same_offer(m, li):
            return m
    return None


def dup_key(li: Listing) -> Optional[Tuple[int, int]]:
    """Same base price and the same area (to the metre) = the same offer on another portal."""
    if li.price_base is None or not li.area:
        return None
    return (int(li.price_base), int(round(li.area)))


# --- sources ---------------------------------------------------------------

def _otodom(pages: int) -> Iterable[Listing]:
    for estate in ESTATES:
        yield from src_otodom.iter_list(estate, lib.RADIUS_KM, lib.MAX_TOTAL_PLN, OTODOM_ROOMS[max(lib.MIN_ROOMS, 1) - 1:], max_pages=pages)


def _olx(pages: int) -> Iterable[Listing]:
    for estate in ESTATES:
        yield from src_olx.iter_list(estate, lib.RADIUS_KM, lib.MAX_TOTAL_PLN, max_pages=pages)


def _gratka_like(site: str) -> Callable[[int], Iterable[Listing]]:
    def collect(pages: int) -> Iterable[Listing]:
        for estate in ESTATES:
            yield from src_gratka.iter_list(site, estate, max_pages=pages)
    return collect


def _enrich_gratka_like(li: Listing) -> None:
    src_gratka.apply_detail(li, lib.http_get(li.url, timeout=src_gratka.DETAIL_TIMEOUT_S))


OTODOM_ROOMS = ["ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX"]
SOURCE_ORDER = ["otodom", "olx", "gratka", "morizon"]
SOURCES: Dict[str, Dict[str, Optional[Callable]]] = {
    "otodom": {"collect": _otodom, "enrich": lambda li: src_otodom.apply_detail(li, src_otodom.fetch_detail_raw(li))},
    "olx": {"collect": _olx, "enrich": None},  # the list page already carries everything
    "gratka": {"collect": _gratka_like("gratka"), "enrich": _enrich_gratka_like},
    "morizon": {"collect": _gratka_like("morizon"), "enrich": _enrich_gratka_like},
}


def run_source(name: str, pages: int, c: sqlite3.Connection, stats: Counter,
               index: Dict[Tuple[int, int], List[Listing]]) -> List[Listing]:
    out: List[Listing] = []
    src = SOURCES[name]
    emitted = set()
    try:
        for li in src["collect"](pages):
            stats[name + ": listed"] += 1
            if li.id in emitted:  # promoted ads repeat across list pages (seen on OLX)
                stats[name + ": repeated on another page"] += 1
                continue
            emitted.add(li.id)
            why = prefilter(li)
            if why:
                stats["drop(list): " + why] += 1
                continue
            key = dup_key(li)
            master = find_master(index.get(key, []), li) if key else None
            if master is not None:
                ABSORBED.setdefault((master.source, master.id), set()).add(li.source)
                if li.url not in master.also_on and li.url != master.url:
                    master.also_on.append(li.url)
                stats[name + ": merged into an earlier portal's copy"] += 1
                continue
            hit = cached(c, li)
            if hit is not None:
                li = hit
                stats[name + ": from cache"] += 1
            elif src["enrich"] is not None:
                try:
                    src["enrich"](li)
                except Exception as e:  # one broken page must not sink the whole run
                    stats[name + ": detail failed"] += 1
                    print("  detail failed %s: %s" % (li.url, e), file=sys.stderr)
                    continue
                store(c, li)
            else:
                lib.fill_from_text(li)
                store(c, li)
            if key is not None:
                index.setdefault(key, []).append(li)
            why = hard_reject(li)
            if why:
                stats["drop: " + re.sub(r"[\d.]+", "N", why)] += 1
                continue
            score(li)
            out.append(li)
    except Exception as e:
        # A source that is down or changed its layout is reported, not silent, and does not stop the others.
        stats[name + ": SOURCE FAILED"] += 1
        print("SOURCE FAILED %s: %s" % (name, e), file=sys.stderr)
    return out


def fmt(li: Listing) -> str:
    flags = ",".join(li.why) or "-"
    unk = ",".join(li.unknown) or "-"
    fl = "эт.%s" % li.floor if li.floor is not None else "эт.?"
    head = "%5.1f | %4.0f zł (czynsz %s) | %s%s | %sк %sм² %s | %s | не указано: %s" % (
        li.score, li.total or 0, "%.0f" % li.czynsz if li.czynsz is not None else "?",
        li.city, "".join(", " + p for p in (li.district, li.neighbourhood) if p), li.rooms or "?",
        "%.0f" % li.area if li.area else "?", fl, flags, unk)
    tail = "\n        [%s] %s" % (li.source, li.url)
    for u in li.also_on:
        tail += "\n        также: %s" % u
    return head + tail


def from_dict(d: dict) -> Listing:
    d = dict(d)
    d.pop("total", None)
    known = set(Listing.__dataclass_fields__)
    return Listing(**{k: v for k, v in d.items() if k in known})


def carry_over(found: List[Listing], failed: List[str], result_path: str) -> int:
    """A source that failed today keeps yesterday's listings in the result, so the page and the
    result do not lose a whole portal for a day. They are not 'new': they were seen before."""
    if not failed or not os.path.exists(result_path):
        return 0
    have = {(x.source, x.id) for x in found}
    n = 0
    for d in json.load(open(result_path, encoding="utf-8")):
        if d.get("source") in failed and (d["source"], d["id"]) not in have:
            have.add((d["source"], d["id"]))  # the file itself may hold a repeat (written before the per-page dedupe)
            found.append(from_dict(d))
            n += 1
    return n


def deliver(c: sqlite3.Connection, found: List[Listing], failed: List[str], preview: bool) -> None:
    """Mail the listings not seen before, then mark them seen. Marked only after the send
    succeeded: a failed send is retried by the next run instead of being lost."""
    cfg = notify.load_config()
    seen = {(r[0], r[1]) for r in c.execute("SELECT source, id FROM seen")}
    initial = not seen
    new = [x for x in found if (x.source, x.id) not in seen]
    print("== mail: %d new of %d%s" % (len(new), len(found), " (first run)" if initial else ""))
    if not new:
        return
    msg = notify.build_message(cfg, new, len(found), failed, cfg["site_url"], initial)
    if preview:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(os.path.join(OUT_DIR, "mail.eml"), "wb") as f:
            f.write(bytes(msg))
        print("== mail preview written to last/mail.eml, nothing sent, nothing marked as seen")
        return
    notify.send(cfg, msg)
    try:
        if not notify.file_into_label(cfg, msg["Message-ID"]):
            print("LABEL FAILED: the mail was sent but not put into the label", file=sys.stderr)
    except Exception as e:  # filing is a convenience; it must never undo or repeat the send
        print("LABEL FAILED: %s" % e, file=sys.stderr)
    now = time.time()
    c.executemany("INSERT OR IGNORE INTO seen VALUES (?,?,?)", [(x.source, x.id, now) for x in new])
    c.commit()
    print("== mail sent to %s, %d marked as seen" % (cfg["to"], len(new)))


ENGINE_FILES = ["lib.py", "params.py", "run.py", "notify.py", "build_page.py",
                "src_otodom.py", "src_olx.py", "src_gratka.py"]


def sync_engine(repo: str) -> None:
    """Copy the engine into the site repository: the cloud workflow runs exactly these files.
    The files here stay the single source; the copy is rewritten on every publish, never edited."""
    import shutil
    dst = os.path.join(repo, "engine")
    os.makedirs(dst, exist_ok=True)
    for name in ENGINE_FILES:
        shutil.copyfile(os.path.join(HERE, name), os.path.join(dst, name))


def publish_site() -> None:
    """Rebuild the page and push it. Best effort: a failure here is reported, it never undoes the mail."""
    cfg = notify.load_config()
    repo = cfg["site_repo_dir"]
    git = ["/usr/bin/git", "-C", repo]
    sync_engine(repo)
    subprocess.run([sys.executable, os.path.join(HERE, "build_page.py"), "--out", repo], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    if subprocess.run(git + ["diff", "--cached", "--quiet"]).returncode == 0:
        print("== site: nothing changed")
        return
    subprocess.run(git + ["commit", "-q", "-m", "chore: refresh listings"], check=True)
    subprocess.run(git + ["push", "-q"], check=True)
    print("== site pushed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pages", type=int, default=None, help="max list pages per source and estate type (default: from the params)")
    ap.add_argument("--params", help="path of a params json (city, min_rooms, max_total, radius_km, required)")
    ap.add_argument("--params-json", help="the same as a json string (used by the cloud workflow)")
    ap.add_argument("--on-demand", action="store_true",
                    help="a search asked for from the page: no mail, no seen-marking, no site push; writes --data-out")
    ap.add_argument("--data-out", help="write the page data (the same object the site embeds) to this path")
    ap.add_argument("--source", choices=SOURCE_ORDER, action="append")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--mail-preview", action="store_true", help="build the mail into last/mail.eml, send nothing")
    ap.add_argument("--no-publish", action="store_true", help="do not rebuild and push the site")
    ap.add_argument("--sync-engine", action="store_true", help="only copy the engine into the site repository and exit")
    args = ap.parse_args()
    if args.sync_engine:
        sync_engine(notify.load_config()["site_repo_dir"])
        print("engine copied")
        return 0

    try:
        if args.params_json:
            p = params_mod.Params.from_dict(json.loads(args.params_json))
        else:
            p = params_mod.Params.load(args.params)
        params_mod.resolve_city(p)
    except (ValueError, json.JSONDecodeError, OSError) as e:
        print("BAD PARAMS: %s" % e, file=sys.stderr)
        return 2
    lib.configure(p)
    pages = args.pages or p.max_pages
    print("== search: %s | %d+ rooms | up to %d zł | %d km | required: %s" % (
        p.city, p.min_rooms, p.max_total, p.radius_km, ",".join(p.required) or "-"))
    c = db()
    stats: Counter = Counter()
    index: Dict[Tuple[int, int], List[Listing]] = {}
    found: List[Listing] = []
    chosen = args.source or SOURCE_ORDER
    for name in [n for n in SOURCE_ORDER if n in chosen]:
        found += run_source(name, pages, c, stats, index)
    failed = [n for n in SOURCE_ORDER if stats.get(n + ": SOURCE FAILED")]
    today = datetime.now().strftime("%Y-%m-%d")
    for x in found:
        x.checked = today  # listed by the portal itself in this very run; carried-over ones keep their old date
    if failed and not args.on_demand:
        print("== carried over from the previous result: %d listings of %s" % (
            carry_over(found, failed, os.path.join(OUT_DIR, "result.json")), failed))
    # Order of the mail: minimum confirmed first, then by score; unconfirmed minimum goes last.
    found.sort(key=lambda x: (not meets_minimum(x), -x.score))

    os.makedirs(OUT_DIR, exist_ok=True)
    result_name = "result_ondemand.json" if args.on_demand else "result.json"  # the daily result is never overwritten by a page-triggered search
    with open(os.path.join(OUT_DIR, result_name), "w", encoding="utf-8") as f:
        f.write(lib.to_json([x.as_dict() for x in found]))
    if args.data_out:
        import build_page
        build_page.write_data(args.data_out, [x.as_dict() for x in found], p, on_demand=args.on_demand)
        print("== page data written to %s" % args.data_out)

    print("== counters")
    for k, v in sorted(stats.items()):
        print("  %-52s %d" % (k, v))
    by_src = Counter(x.source for x in found)
    confirmed = [x for x in found if meets_minimum(x)]
    print("== passed filters: %d (minimum confirmed: %d, kitchen/rooms not stated: %d)  by source: %s" % (
        len(found), len(confirmed), len(found) - len(confirmed), dict(by_src)))
    print("== A. minimum confirmed (3+ rooms, separate kitchen), top %d by score" % args.top)
    for li in confirmed[:args.top]:
        print(fmt(li))
    rest = [x for x in found if not meets_minimum(x)]
    print("== B. kitchen or rooms NOT STATED: check by hand, top %d" % min(len(rest), 8))
    for li in rest[:8]:
        print(fmt(li))
    if args.dry_run or args.on_demand:
        if args.on_demand and len(failed) == len(chosen):
            print("ALL SOURCES FAILED", file=sys.stderr)
            return 1
        return 0
    if len(failed) == len(chosen):
        print("ALL SOURCES FAILED: no mail, site left as it was", file=sys.stderr)
        return 1
    rc = 0
    try:
        deliver(c, found, failed, args.mail_preview)
    except Exception as e:
        print("MAIL FAILED: %s (nothing marked as seen, the next run retries)" % e, file=sys.stderr)
        rc = 1
    if not args.no_publish and not args.mail_preview:
        try:
            publish_site()
        except Exception as e:
            print("SITE FAILED: %s" % e, file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
