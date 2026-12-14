"""Senát: senators, club memberships and individual votes.

Identity, birth dates, mandates and club memberships come from the psp.cz
open-data dump (poslanci.zip), which also records the Senate (organ type 79,
clubs type 90). Votes come from senat.cz's official per-senator RSS feed
(/senatori/hlasovani_rss.php?pid=<id>), which lists every vote the senator
took part in with their option and the result. The vote database pages under
/xqw/xervlet/ are not used: they are behind a firewall that rejects
non-browser clients.

Every senat.cz response a run reads is also kept in an archive
(data/senat-archive, with the fetch date in FETCHED_AT). Since November 2026
senat.cz rejects all requests from GitHub Actions; `ingest(offline=True)`
then replays the last archived run, as of its fetch date, so the Senate
stays on the site with its true "as of" date instead of disappearing.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
import shutil
import sqlite3
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import http
from ..db import Run, fold, merge_persons, resolve_person, set_photo
from .psp import PspData, _person, col, cz_date

log = logging.getLogger(__name__)
SENAT = "https://www.senat.cz"
# senat.cz reserves all rights to its content; the site only links to the
# portrait on senat.cz and names the source.
PHOTO_CREDIT = "Foto: Senát PČR"
TYP_SENAT = "79"
TYP_SEN_KLUB = "90"
PRAGUE = ZoneInfo("Europe/Prague")
OPTIONS = {"pro": "yes", "proti": "no", "zdržel se": "abstain", "zdržela se": "abstain",
           "nepřítomen": "absent", "nepřítomna": "absent", "nehlasoval": "not_voting",
           "nehlasovala": "not_voting", "omluven": "excused", "omluvena": "excused"}
OUTCOMES = {"Návrh byl přijat": "passed", "Návrh byl zamítnut": "rejected", "Zmatečné hlasování": "void"}
DESC_RE = re.compile(r"^\s*(\d+)\s+-\s+(.*)\s+-\s+([^;-]+?)\s*;\s*Senát odhlasoval:\s*(.*?)\s*$", re.S)
ARCHIVE = Path("data/senat-archive")
PRINT_RE = re.compile(r"^(N\s+)?\d+/\d+$")

# Motion names in the feed are abbreviated; spell out the ones that are not plain words.
MOTION_LABEL = {
    "vrátit PS": "vrátit Poslanecké sněmovně s pozměňovacími návrhy",
    "schválit s PN": "schválit s pozměňovacími návrhy",
    "nezabývat se": "nezabývat se (podle čl. 48 Ústavy je tím zákon přijat)",
    "vrátit k dopracování": "vrátit navrhovateli k dopracování",
}
# Motions that decide a print as a whole (the Senate's final word on it).
FINAL_MOTIONS = {"schválit", "zamítnout", "vrátit PS", "schválit s PN", "nezabývat se",
                 "dát souhlas k ratifikaci", "vyslovit souhlas", "vrátit k dopracování"}
PROCEDURAL_MOTIONS = {"procedurální návrh", "změna pořadu", "schválení pořadu", "určení ověřovatelů",
                      "určení zpravodaje"}
AMENDMENT_RE = re.compile(r"^(\d+)\.\s*pozměňovací návrh$")


def motion_label(m: str) -> str:
    if am := AMENDMENT_RE.match(m):
        return f"{am.group(1)}. pozměňovací návrh"
    return MOTION_LABEL.get(m, m)


class _Source:
    """senat.cz access for one run: live (recording every response into a
    fresh archive) or offline (replaying the archive as of its fetch date)."""

    def __init__(self, offline: bool = False, archive: Path | None = None):
        self.offline = offline
        self.archive = archive = archive or ARCHIVE
        if offline:
            stamp = archive / "FETCHED_AT"
            if not stamp.exists():
                raise SystemExit(f"no senat.cz archive in {archive}: nothing to replay")
            self.today = date.fromisoformat(stamp.read_text().strip()[:10])
            self.dir = archive
        else:
            self.today = date.today()
            self.dir = archive.with_name(archive.name + ".new")
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir.mkdir(parents=True)

    def get(self, url: str, cache: bool) -> bytes:
        path = self.dir / hashlib.sha1(url.encode()).hexdigest()
        if self.offline:
            if not path.exists():
                raise http.NotFound(f"{url} (not in the archive)")
            return path.read_bytes()
        kept = self.archive / path.name
        if cache and kept.exists():
            # pages that no longer change (past senator lists, old profiles)
            # come from the previous archive instead of senat.cz
            body = kept.read_bytes()
        else:
            body = http.get(url, cache=cache)
        path.write_bytes(body)
        return body

    def commit(self) -> None:
        """After a complete live run, the new archive replaces the old one."""
        if self.offline:
            return
        (self.dir / "FETCHED_AT").write_text(self.today.isoformat() + "\n")
        shutil.rmtree(self.archive, ignore_errors=True)
        self.dir.rename(self.archive)


_src: _Source  # set by ingest(); the fetch helpers below read through it


def current_term() -> int:
    """The Senate term (funkční období) senat.cz currently shows, e.g. 16."""
    page = _src.get(f"{SENAT}/senatori/index.php?lng=cz&par_2=2", cache=False).decode("utf-8", "replace")
    terms = [int(t) for t in re.findall(r"[?&](?:amp;)?O=(\d+)", page)]
    if not terms:
        raise RuntimeError(f"senat.cz senator list has no term links (page layout changed?): {page[:200]!r}")
    return max(terms)


def ingest(conn: sqlite3.Connection, psp_raw: str | Path, term: int | None = None, refresh: bool = True,
           offline: bool = False) -> None:
    global _src
    _src = _Source(offline)
    if offline:
        log.warning("senat.cz offline: replaying the archive fetched on %s", _src.today)
        refresh = False
    with Run(conn, "senat") as run:  # records the failure when senat.cz cannot be read at all
        term = term or current_term()
        run.detail = f"term {term}"
    with Run(conn, f"senat{term}") as run:
        d = PspData(psp_raw, "2025")  # any term: only organy/osoby/zarazeni are used
        # everyone who sat at any point of the term, including senators who
        # left mid-term; keep only those whose feed has votes in this term
        feeds, keep = {}, []
        for pid_web, name in senators_in_term():
            items = fetch_feed(pid_web, refresh)
            dates = [v["date"] for v in items or [] if v["term"] == str(term)]
            if dates:
                feeds[pid_web] = items
                keep.append((pid_web, name, date.fromisoformat(max(dates))))
            else:
                log.info("senator %s (%s): no votes in term %s, skipped", name, pid_web, term)
        senators = ingest_members(conn, d, term, keep)
        n_ev, n_votes = 0, 0
        for pid_web, person_id in senators.items():
            e, v = ingest_votes(conn, pid_web, person_id, term, feeds[pid_web])
            n_ev, n_votes = max(n_ev, e), n_votes + v
        conn.commit()
        total = conn.execute("SELECT count(*) FROM vote_event WHERE chamber='senat' AND term=?", (str(term),)).fetchone()[0]
        run.detail = f"{len(senators)} senators, {total} vote events, {n_votes} individual votes"
        if offline:
            run.detail += f"; archive as of {_src.today}"
        log.info("Senát %s: %s", term, run.detail)
    _src.commit()


def current_senators(on: date | None = None) -> list[tuple[str, str]]:
    """[(senat.cz id, display name)] from the official list page, as of `on` (default today)."""
    url = f"{SENAT}/senatori/index.php?lng=cz&par_2=2"
    if on:
        url += f"&ke_dni={on.day}.{on.month}.{on.year}"
    # past dates never change; today's list does
    page = _src.get(url, cache=on is not None and on < _src.today).decode("utf-8", "replace")
    return parse_list(page)


def senators_in_term(days: int = 800, step: int = 14) -> list[tuple[str, str]]:
    """Union of the senator lists sampled every `step` days over the last `days`
    days (a Senate term is two years). Covers senators who left mid-term; the
    caller drops those without votes in the term."""
    today = _src.today
    out: dict[str, str] = dict(current_senators())
    # sample on a fixed calendar grid (not "today minus n"), so the same past
    # days recur from run to run and their lists come from the archive
    last = today - timedelta(days=today.toordinal() % step or step)
    for back in range(0, days - step + 1, step):
        for pid, name in current_senators(last - timedelta(days=back)):
            out.setdefault(pid, name)
    return list(out.items())


def parse_list(page: str) -> list[tuple[str, str]]:
    seen, out = set(), []
    for pid, name in re.findall(r'href="[^"]*par_3=(\d+)[^"]*"[^>]*>(.*?)</a>', page, re.S):
        name = html.unescape(re.sub(r"<[^>]+>", "", name)).replace("\xa0", " ").strip()
        if pid not in seen and name:
            seen.add(pid)
            out.append((pid, name))
    return out


def ingest_members(conn: sqlite3.Connection, d: PspData, term: int,
                   senators: list[tuple[str, str, date]]) -> dict[str, int]:
    """Return {senat.cz id: person_id} for senators of the term. Each senator
    comes with the date of their last vote in the term; their profile is read
    as of that day, so senators who left (or were re-elected for a new seat
    since) get the mandate and club they held during this term."""
    se = sorted((r for r in d.organy.values() if r[2] == TYP_SENAT and (r[3] or "").startswith("SE")),
                key=lambda r: int(r[3][2:]))
    exact = [r for r in se if r[3] == f"SE{term}"]
    organ = (exact or se[-1:])[0][0]  # psp.cz may not have the newest Senate term yet
    seats = defaultdict(list)
    for z in d.zarazeni:
        if z[1] == organ and z[2] == "0":
            seats[z[0]].append((cz_date(col(z, 3)), cz_date(col(z, 4))))
    by_name = defaultdict(list)
    for id_osoba in seats:
        r = d.osoby[id_osoba]
        by_name[(fold(col(r, 3)), fold(col(r, 2)))].append(id_osoba)

    out: dict[str, int] = {}
    for pid_web, name, on in senators:
        ids = [i for (g, f), m in by_name.items() if fold(name) == f"{g} {f}" for i in m]
        url = f"{SENAT}/senatori/index.php?lng=cz&par_3={pid_web}"
        existing = conn.execute(
            "SELECT person_id FROM person_source WHERE source='senat' AND source_id=?", (pid_web,)
        ).fetchone()
        if len(ids) != 1:
            # psp.cz lags behind new Senate terms; keep the senator without a birth date
            # (so no cross-chamber link) until the dump catches up.
            log.warning("Senator %s (%s): %d psp.cz identity matches, using senat.cz only", name, pid_web, len(ids))
            given, _, family = name.partition(" ")
            out[pid_web] = existing[0] if existing else resolve_person(
                conn, "senat", pid_web, given_name=given, family_name=family, country="CZE", url=url)
            _profile_rows(conn, out[pid_web], pid_web, term, on)
            continue
        id_osoba = ids[0]
        person_id = _person(conn, d, id_osoba)
        if existing and existing[0] != person_id:
            merge_persons(conn, person_id, existing[0])
        conn.execute(
            "INSERT OR IGNORE INTO person_source (source, source_id, person_id, url) VALUES ('senat',?,?,?)",
            (pid_web, person_id, url),
        )
        out[pid_web] = person_id
        _profile_rows(conn, person_id, pid_web, term, on)
        for z in d.zarazeni:
            if z[0] == id_osoba and z[2] == "0" and d.organy.get(z[1], [None] * 3)[2] == TYP_SEN_KLUB:
                org = d.organy[z[1]]
                conn.execute(
                    "INSERT OR IGNORE INTO affiliation (person_id, chamber, kind, org_id, org_name, org_abbr, start_date, end_date)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (person_id, "senat", "club", f"psp:{org[0]}", org[4], col(org, 3),
                     cz_date(col(z, 3)), cz_date(col(z, 4))),
                )
    conn.commit()
    return out


def parse_profile(page: str) -> dict:
    """Party, constituency, nominating list and mandate dates from a profile page."""
    page = re.sub(r"<!--.*?-->", "", page, flags=re.S)
    out = {}
    # current senators' club (psp.cz stopped updating Senate clubs in 2014); no dates given
    if m := re.search(r'par_2=(\d+)">(Senátorský klub [^<]+)</a>', page):
        out["club_id"], out["club"] = m.group(1), html.unescape(m.group(2)).strip()
    t = html.unescape(re.sub(r"<[^>]+>", " ", page)).replace("\xa0", " ")
    t = re.sub(r"\s+", " ", t)
    if m := re.search(r"Politická příslušnost (.+?) Obvod", t):
        out["party"] = m.group(1).strip()
    if m := re.search(r'<img src="(/images/senatori/[^"]+)"', page):
        out["photo"] = m.group(1)
    if m := re.search(r"Obvod č\. (\d+)", t):
        out["district"] = m.group(1)
    if m := re.search(r"Zvolen za (.+?) v roce (\d{4})", t):
        out["elected_for"], out["elected_year"] = m.group(1).strip(), m.group(2)
    if m := re.search(r"Mandát (\d\d\.\d\d\.\d{4}) - (\d\d\.\d\d\.\d{4})?", t):
        out["start"], out["end"] = cz_date(m.group(1)), cz_date(m.group(2))
    return out


def _profile_rows(conn, person_id: int, pid_web: str, term: int, on: date) -> None:
    url = f"{SENAT}/senatori/index.php?lng=cz&ke_dni={on.day}.{on.month}.{on.year}&O={term}&par_3={pid_web}"
    # a profile as of a day more than a month back no longer changes
    page = _src.get(url, cache=(_src.today - on).days > 31).decode("utf-8", "replace")
    p = parse_profile(page)
    if not p.get("start"):
        log.warning("senator %s: no mandate on profile page", pid_web)
        return
    conn.execute(
        "INSERT OR IGNORE INTO mandate (person_id, chamber, term, start_date, end_date, constituency, source_ref)"
        " VALUES (?,?,?,?,?,?,?)",
        (person_id, "senat", str(term), p["start"], p.get("end"),
         f"obvod {p['district']}" if p.get("district") else None, f"senat:{pid_web}"),
    )
    if not p.get("party") and (not p.get("end") or p["end"] >= _src.today.isoformat()):
        # profiles "as of" a past day leave out the party; the current profile has it
        now = parse_profile(_src.get(f"{SENAT}/senatori/index.php?lng=cz&par_3={pid_web}", cache=False)
                            .decode("utf-8", "replace"))
        if now.get("start") == p["start"]:
            p["party"] = now.get("party")
    if p.get("photo"):
        set_photo(conn, person_id, "senat", SENAT + p["photo"], PHOTO_CREDIT, p["start"])
    if p.get("club"):
        conn.execute("DELETE FROM affiliation WHERE person_id=? AND chamber='senat' AND kind='club'"
                     " AND org_id LIKE 'senat:%'", (person_id,))
        conn.execute(
            "INSERT INTO affiliation (person_id, chamber, kind, org_id, org_name, org_abbr, start_date, end_date)"
            " VALUES (?,?,?,?,?,?,NULL,NULL)",
            (person_id, "senat", "club", f"senat:{p['club_id']}", p["club"],
             p["club"].removeprefix("Senátorský klub ").strip()),
        )
    for kind, name in (("party", p.get("party")), ("candidate_list", p.get("elected_for"))):
        if name:
            conn.execute(
                "INSERT OR IGNORE INTO affiliation (person_id, chamber, kind, org_id, org_name, org_abbr, start_date, end_date)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (person_id, "senat", kind, None, name, name, p["start"], None),
            )


def parse_feed(xml_bytes: bytes):
    """Yield dicts for each vote in a senator's RSS feed."""
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        guid = (it.findtext("guid") or "").strip()
        title = (it.findtext("title") or "").strip()
        desc = (it.findtext("description") or "").strip()
        m = DESC_RE.match(desc)
        parts = [p.strip() for p in title.split(" - ", 4)]
        if not m or len(parts) < 4:
            log.debug("unparsed feed item %s: %r", guid, desc[:80])
            continue
        if len(parts) == 5 and PRINT_RE.match(parts[3]):
            print_no, subject = parts[3], parts[4]
        else:
            print_no, subject = None, " - ".join(parts[3:])
        ts = parsedate_to_datetime(it.findtext("pubDate")).astimezone(PRAGUE)
        yield {
            "id": guid.removeprefix("SENAT_PCR_H"),
            "term": parts[0], "session": parts[1], "number": parts[2],
            "print": print_no, "title": subject,
            "motion": m.group(2).strip(), "option": OPTIONS.get(m.group(3).strip(), "other"),
            "outcome": OUTCOMES.get(m.group(4).strip(), "other"),
            "date": ts.date().isoformat(), "time": ts.strftime("%H:%M"),
        }


def fetch_feed(pid_web: str, refresh: bool) -> list[dict] | None:
    url = f"{SENAT}/senatori/hlasovani_rss.php?pid={pid_web}"
    for attempt in range(3):
        try:
            return list(parse_feed(_src.get(url, cache=not refresh and attempt == 0)))
        except ET.ParseError as e:  # truncated transfer: fetch again
            log.warning("feed %s unreadable (%s), attempt %d", pid_web, e, attempt + 1)
        except http.NotFound:
            return None
    log.error("feed %s skipped after 3 attempts", pid_web)
    return None


def ingest_votes(conn, pid_web: str, person_id: int, term: int, items: list[dict]) -> tuple[int, int]:
    n_ev = n = 0
    for v in items:
        if v["term"] != str(term):
            continue
        # the feed guid is per senator; a vote is identified by term, session and number
        ev = f"senat:{term}:{v['session']}:{v['number']}"
        bill_id = None
        if v["print"]:
            bill_id = f"senat:{term}:{v['print'].replace(' ', '')}"
            conn.execute(
                "INSERT OR IGNORE INTO bill (id, chamber, term, number, title, url) VALUES (?,?,?,?,?,?)",
                (bill_id, "senat", str(term), v["print"], v["title"],
                 f"{SENAT}/xqw/xervlet/pssenat/historie?action=detail&value={v['print'].split('/')[0].replace('N ', 'N')}"),
            )
        final = bool(v["print"]) and v["motion"] in FINAL_MOTIONS
        cur = conn.execute(
            "INSERT OR IGNORE INTO vote_event (id, chamber, term, date, time, session, number, title, title_detail,"
            " outcome, bill_id, url, agenda_id, agenda, motion, key_vote) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev, "senat", str(term), v["date"], v["time"], v["session"], v["number"], v["title"],
             None, v["outcome"], bill_id,
             f"{SENAT}/xqw/xervlet/pssenat/hlasy?O={term}&S={v['session']}",
             f"senat:{term}:{v['session']}:{v['print'] or v['title']}",
             f"{v['title']} (senátní tisk {v['print']})" if v["print"] else None,
             motion_label(v["motion"]),
             f"závěrečné hlasování o tisku: {motion_label(v['motion'])}" if final else None),
        )
        n_ev += cur.rowcount
        conn.execute(
            "INSERT OR REPLACE INTO vote (vote_event_id, person_id, option) VALUES (?,?,?)",
            (ev, person_id, v["option"]),
        )
        n += 1
    return n_ev, n
