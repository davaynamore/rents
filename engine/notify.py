"""Mail for new listings. Same sender and Keychain item as ~/.weather-digest (the password is read
from the Keychain at send time and is never printed or stored here).

  build_message(new, total, failed_sources, site_url, initial) -> EmailMessage
  send(msg)
"""
import email.header
import html
import imaplib
import json
import os
import smtplib
import ssl
import subprocess
import sys
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import make_msgid
from typing import List

from lib import Listing, meets_minimum

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
MAX_PER_BLOCK = 30  # the rest is on the site; a mail of 300 cards is not read


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def _safe_url(u: str) -> str:
    return u if u.startswith(("http://", "https://")) else "#"


def _line(li: Listing) -> str:
    where = ", ".join(x for x in (li.city, li.district, li.neighbourhood) if x)
    return "%.0f zł (czynsz %s) · %s · %s комн., %s м², эт. %s" % (
        li.total or 0, "%.0f" % li.czynsz if li.czynsz is not None else "?", where,
        li.rooms or "?", "%.0f" % li.area if li.area else "?", li.floor if li.floor is not None else "?")


def _feat(li: Listing) -> str:
    out = ["✓ " + w if not w.endswith("?") else w for w in li.why]
    if li.unknown:
        out.append("не указано: " + ", ".join(li.unknown))
    return " · ".join(out)


def _domain(u: str) -> str:
    try:
        return u.split("/")[2].replace("www.", "")
    except IndexError:
        return u


def _block_text(title: str, items: List[Listing]) -> str:
    if not items:
        return ""
    out = ["", "== %s (%d) ==" % (title, len(items))]
    for i, li in enumerate(items[:MAX_PER_BLOCK], 1):
        out += ["%d. %s" % (i, _line(li)), "   " + _feat(li), "   " + li.url]
        out += ["   также: " + u for u in li.also_on]
    if len(items) > MAX_PER_BLOCK:
        out.append("... и ещё %d на странице" % (len(items) - MAX_PER_BLOCK))
    return "\n".join(out)


def _block_html(title: str, items: List[Listing]) -> str:
    if not items:
        return ""
    e = html.escape
    rows = ["<h3 style='margin:18px 0 6px'>%s (%d)</h3>" % (e(title), len(items))]
    for li in items[:MAX_PER_BLOCK]:
        links = ["<a href='%s'>%s</a>" % (e(_safe_url(li.url), quote=True), e(li.source))]
        links += ["<a href='%s'>%s</a>" % (e(_safe_url(u), quote=True), e(_domain(u))) for u in li.also_on]
        rows.append("<div style='border:1px solid #ddd;border-radius:8px;padding:8px 10px;margin:6px 0'>"
                    "<b>%s</b><br><span style='color:#555'>%s</span><br>%s</div>"
                    % (e(_line(li)), e(_feat(li)), " · ".join(links)))
    if len(items) > MAX_PER_BLOCK:
        rows.append("<p>... и ещё %d на странице</p>" % (len(items) - MAX_PER_BLOCK))
    return "\n".join(rows)


def build_message(cfg: dict, new: List[Listing], total: int, failed: List[str], site_url: str,
                  initial: bool) -> EmailMessage:
    confirmed = sorted((x for x in new if meets_minimum(x)), key=lambda x: -x.score)
    unconfirmed = sorted((x for x in new if not meets_minimum(x)), key=lambda x: -x.score)
    head = ("Первая выборка: " if initial else "Новые варианты: ") + "%d (полностью подходят по минимуму: %d)" % (
        len(new), len(confirmed))
    notes = []
    if initial:
        notes.append("Это первая выборка, всё найденное сейчас. Дальше письмо приходит только когда появляются новые.")
    if failed:
        notes.append("Не отработали источники: %s. Их варианты в этом прогоне не учтены." % ", ".join(failed))
    notes.append("Все %d вариантов, фильтры и избранное: %s" % (total, site_url))

    msg = EmailMessage()
    msg["Message-ID"] = make_msgid(domain="rental-search.local")  # how the mail is found again to be labelled
    msg["Subject"] = "Вроцлав, аренда: %d новых, %s" % (len(new), datetime.now().strftime("%d.%m.%Y"))
    msg["From"] = cfg["smtp_user"]
    msg["To"] = cfg["to"]
    text = "\n".join([head] + [""] + notes) + _block_text("Минимум подтверждён: 3+ комнаты и отдельная кухня", confirmed) \
        + _block_text("Кухня или комнаты не указаны: проверьте вручную", unconfirmed)
    msg.set_content(text)
    e = html.escape
    body = ["<div style='font:15px/1.4 -apple-system,Segoe UI,sans-serif;max-width:720px'>",
            "<h2 style='margin:0 0 8px'>%s</h2>" % e(head)]
    for n in notes:
        if site_url in n:
            body.append("<p>Все %d вариантов, фильтры и избранное: <a href='%s'>%s</a></p>" % (
                total, e(site_url, quote=True), e(site_url)))
        else:
            body.append("<p>%s</p>" % e(n))
    body.append(_block_html("Минимум подтверждён: 3+ комнаты и отдельная кухня", confirmed))
    body.append(_block_html("Кухня или комнаты не указаны: проверьте вручную", unconfirmed))
    body.append("</div>")
    msg.add_alternative("\n".join(body), subtype="html")
    return msg


SUBJECT_PREFIX = "Вроцлав, аренда"


def _imap(cfg: dict) -> imaplib.IMAP4_SSL:
    m = imaplib.IMAP4_SSL(cfg.get("imap_host", "imap.gmail.com"), 993, timeout=60)
    m.login(cfg["smtp_user"], smtp_password(cfg))
    return m


def _special_box(m: imaplib.IMAP4_SSL, flag: str) -> str:
    """A Gmail folder found by its special-use flag (\\All, \\Trash, ...): the folder names are localised."""
    typ, boxes = m.list()
    for b in boxes or []:
        line = b.decode("utf-8", "replace")
        if flag in line.split(")")[0]:
            return line.split(' "/" ', 1)[1].strip()  # already quoted, modified UTF-7
    raise RuntimeError("no %s folder in the IMAP listing" % flag)


def _all_mail_box(m: imaplib.IMAP4_SSL) -> str:
    return _special_box(m, "\\All")


def _label_uids(m: imaplib.IMAP4_SSL, uids, label: str, keep_in_inbox: bool) -> int:
    n = 0
    for uid in uids:
        typ, _ = m.uid("STORE", uid, "+X-GM-LABELS", '("%s")' % label)  # Gmail creates the label on first use
        if typ != "OK":
            continue
        if not keep_in_inbox:
            m.uid("STORE", uid, "-X-GM-LABELS", "(\\Inbox)")
        n += 1
    return n


def file_into_label(cfg: dict, message_id: str, wait_s: int = 60) -> bool:
    """Put the mail just sent into the Gmail label. A mail to oneself lands in the inbox a moment
    after the send, so the lookup retries. Best effort: the caller only warns on failure."""
    label = cfg.get("mail_label", "Rental search")
    keep = bool(cfg.get("mail_keep_in_inbox", False))
    m = _imap(cfg)
    try:
        m.select(_all_mail_box(m))
        deadline = time.time() + wait_s
        while True:
            typ, data = m.uid("SEARCH", None, "HEADER", "Message-ID", message_id)
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            if uids:
                return _label_uids(m, uids, label, keep) == len(uids)
            if time.time() > deadline:
                return False
            time.sleep(5)
            m.noop()
    finally:
        try:
            m.logout()
        except Exception:
            pass


def backfill_label(cfg: dict) -> int:
    """Label earlier mails of this search (found by sender = oneself and the subject prefix)."""
    label = cfg.get("mail_label", "Rental search")
    keep = bool(cfg.get("mail_keep_in_inbox", False))
    m = _imap(cfg)
    try:
        m.select(_all_mail_box(m))
        m.literal = SUBJECT_PREFIX.encode("utf-8")
        typ, data = m.uid("SEARCH", "CHARSET", "UTF-8", "FROM", cfg["smtp_user"], "SUBJECT")
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        mine = []
        for uid in uids:
            typ, d = m.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
            if typ != "OK" or not d or not isinstance(d[0], tuple):
                continue
            raw = d[0][1].decode("utf-8", "replace").replace("Subject:", "", 1).strip()
            subj = str(email.header.make_header(email.header.decode_header(raw)))
            if subj.startswith(SUBJECT_PREFIX):
                mine.append(uid)
        return _label_uids(m, mine, label, keep)  # All Mail only: what the user deleted stays deleted
    finally:
        try:
            m.logout()
        except Exception:
            pass


def smtp_password(cfg: dict) -> str:
    r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "weather-digest",
                        "-a", cfg["smtp_user"], "-w"], capture_output=True, text=True)
    pw = r.stdout.strip()
    if r.returncode != 0 or not pw:
        raise RuntimeError("SMTP password not found in the Keychain item 'weather-digest'")
    return pw


def send(cfg: dict, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(cfg.get("smtp_host", "smtp.gmail.com"), cfg.get("smtp_port", 465),
                          context=ctx, timeout=60) as s:
        s.login(cfg["smtp_user"], smtp_password(cfg))
        s.send_message(msg)
