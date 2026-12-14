"""European Parliament open data (https://data.europarl.europa.eu/en/developer-corner).

Ingests, for one parliamentary term:
  * Czech MEPs with birth date, mandate periods, EP group and national party;
  * every roll-call vote (all MEPs, so the spectrum model in step 3 can place
    Czech MEPs relative to the whole chamber);
  * per-MEP vote options, incl. 'excused', 'not_voting' (attended that day but
    did not vote) and, for Czech MEPs, 'absent'.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date
from urllib.parse import urlencode

from .. import http
from ..db import Run, resolve_person, set_photo

log = logging.getLogger(__name__)
API = "https://data.europarl.europa.eu/api/v2"
TERM_YEARS = {9: range(2019, 2025), 10: range(2024, date.today().year + 1)}
TERM_START = {9: "2019-07-02", 10: "2024-07-16"}
# EP legal notice: reuse allowed if the whole item is reproduced and the source is acknowledged.
PHOTO_CREDIT = "© Evropská unie – zdroj: Evropský parlament"
OUTCOME = {"ADOPTED": "passed", "REJECTED": "rejected"}


def _first(v) -> str:
    """A field the API usually gives as one string but sometimes as a list."""
    if isinstance(v, list):
        return next((x for x in v if isinstance(x, str)), "")
    return v or ""


def is_rollcall(dec: dict) -> bool:
    # one decision of MTG-PL-2026-11-23 lists both VOTE_ELECTRONIC_ROLLCALL and VOTE_ELECTRONIC
    m = dec.get("decision_method") or []
    return any(isinstance(x, str) and x.endswith("ROLLCALL") for x in (m if isinstance(m, list) else [m]))


def _get(path: str, cache: bool = True, **params):
    params = {"format": "application/ld+json", **params}
    try:
        return http.get_json(f"{API}/{path}?{urlencode(params)}", cache=cache).get("data", [])
    except http.NotFound:
        log.debug("404 %s %s", path, params)
        return []


def _paged(path: str, page: int = 500, cache: bool = True, **params):
    """Page through a listing. Some endpoints ignore limit/offset and return
    everything at once, so stop as soon as a page brings no new ids."""
    offset, seen = 0, set()
    while True:
        batch = [x for x in _get(path, cache=cache, limit=page, offset=offset, **params) if x["id"] not in seen]
        if not batch:
            return
        seen.update(x["id"] for x in batch)
        yield from batch
        offset += page


def _pid(ref: str) -> str:
    return ref.rsplit("/", 1)[-1]


def _org_label(org_id: str, _cache: dict = {}) -> tuple[str, str | None]:
    if org_id not in _cache:
        d = _get(f"corporate-bodies/{org_id}")
        d = d[0] if d else {}
        alt = d.get("altLabel", {})
        _cache[org_id] = (alt.get("cs") or alt.get("en") or d.get("label") or org_id, d.get("label"))
    return _cache[org_id]


def ingest_meps(conn: sqlite3.Connection, term: int) -> dict[str, int]:
    """Create persons for every MEP of the term; full detail for Czech MEPs."""
    ids: dict[str, int] = {}
    # listings and Czech MEPs' details change; never serve them from the cache
    cz = {m["identifier"] for m in _paged("meps", cache=False, **{"parliamentary-term": term, "country-of-representation": "CZ"})}
    for m in _paged("meps", cache=False, **{"parliamentary-term": term}):
        mid = m["identifier"]
        url = f"https://www.europarl.europa.eu/meps/en/{mid}"
        if mid not in cz:
            pid = ids[mid] = resolve_person(conn, "ep", mid, given_name=m.get("givenName"),
                                            family_name=m.get("familyName"), url=url)
            # EP group of every MEP: needed for group majorities and to read the spectrum
            for ms in (_get(f"meps/{mid}") or [{}])[0].get("hasMembership", []):
                if not ms.get("membershipClassification", "").endswith("EU_POLITICAL_GROUP"):
                    continue
                period = ms.get("memberDuring", {})
                start, end = period.get("startDate"), period.get("endDate")
                if end and end < TERM_START[term]:
                    continue
                oid = _pid(ms.get("organization", ""))
                name, abbr = _org_label(oid)
                conn.execute(
                    "INSERT OR IGNORE INTO affiliation (person_id, chamber, kind, org_id, org_name, org_abbr, start_date, end_date)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (pid, "ep", "ep_group", oid, name, abbr, start, end),
                )
            continue
        d = _get(f"meps/{mid}", cache=False)[0]
        gender = {"MALE": "M", "FEMALE": "F"}.get(d.get("hasGender", "").rsplit("/", 1)[-1])
        pid = resolve_person(conn, "ep", mid, given_name=d.get("givenName"),
                             family_name=d.get("familyName"), birth_date=d.get("bday"),
                             gender=gender, country="CZE", url=url)
        ids[mid] = pid
        if d.get("img"):
            set_photo(conn, pid, "ep", d["img"], PHOTO_CREDIT, TERM_START[term])
        for ms in d.get("hasMembership", []):
            period = ms.get("memberDuring", {})
            start, end = period.get("startDate"), period.get("endDate")
            org = ms.get("organization", "")
            klass = ms.get("membershipClassification", "").rsplit("/", 1)[-1]
            if ms.get("role", "").endswith("MEMBER_PARLIAMENT") and org.startswith("org/ep-"):
                conn.execute(
                    "INSERT OR IGNORE INTO mandate (person_id, chamber, term, start_date, end_date, constituency, source_ref)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (pid, "ep", org.split("-")[-1], start, end, "CZ", ms.get("identifier")),
                )
            elif klass in ("EU_POLITICAL_GROUP", "NATIONAL_POLITICAL_GROUP"):
                oid = _pid(org)
                name, abbr = _org_label(oid)
                kind = "ep_group" if klass == "EU_POLITICAL_GROUP" else "national_party"
                conn.execute(
                    "INSERT OR IGNORE INTO affiliation (person_id, chamber, kind, org_id, org_name, org_abbr, start_date, end_date)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (pid, "ep", kind, oid, name, abbr, start, end),
                )
    conn.commit()
    log.info("EP%s: %d MEPs (%d Czech)", term, len(ids), len(cz))
    return ids


def _title(item: dict, key: str = "activity_label") -> str | None:
    lab = item.get(key) or {}
    if isinstance(lab, str):
        return lab
    return lab.get("cs") or lab.get("en") or lab.get("mul") or next(iter(lab.values()), None)


# Procedure markers the EP appends to agenda titles (Rules of Procedure, Annex on
# the symbols used in the agenda): *** I/II/III ordinary legislative procedure
# readings, *** consent, * consultation; no marker = non-legislative.
PROCEDURE = (("***III", "řádný legislativní postup, 3. čtení"), ("***II", "řádný legislativní postup, 2. čtení"),
             ("***I", "řádný legislativní postup, 1. čtení"), ("***", "postup souhlasu"),
             ("*", "postup konzultace"))
# decision labels the EP uses for the vote on a whole text (en referenceText, lower case)
WHOLE_TEXT = ("single vote", "provisional agreement", "commission proposal", "proposal for a council decision",
              "draft council decision", "proposal for a decision", "draft decision")


def procedure(title: str | None) -> tuple[str | None, str | None]:
    """'Cadre … ***I' -> ('Cadre …', 'řádný legislativní postup, 1. čtení')."""
    t = (title or "").rstrip()
    for marker, label in PROCEDURE:
        if t.endswith(marker):
            return t[: -len(marker)].rstrip(), label
    return title, None


def _ref_en(dec: dict) -> str:
    ref = dec.get("referenceText") or {}
    # some decisions carry referenceText without an English label, or none at all
    en = ref.get("en") if isinstance(ref, dict) else ref
    return (en or "").strip().lower()


def motion(dec: dict) -> str | None:
    """What exactly was put to the vote, e.g. 'Pozměňovací návrh 12 · předložil: výbor'."""
    heading = _title(dec, "headingLabel")
    ref = _title(dec, "referenceText")
    who = _title(dec, "responsible_organization_label")
    parts = [p for p in (heading, ref if ref and heading and ref.lower() not in heading.lower() else None) if p]
    if not parts and ref:
        parts = [ref]
    text = " ".join(" – ".join(parts).split())
    if who and who.lower() in ("původní znění", "original text"):
        text = f"{text} (původní znění)" if text else "původní znění"
    elif who:
        text = f"{text} · předložil: {who}" if text else f"předložil: {who}"
    return text or None


def is_whole_text(dec: dict) -> bool:
    r = _ref_en(dec)
    return r == "motion for a resolution" or "as a whole" in r or r.startswith(WHOLE_TEXT)


def ingest_votes(conn: sqlite3.Connection, term: int, meps: dict[str, int], since: str | None = None,
                 failed: list[str] | None = None) -> int:
    """Ingest all plenary roll-call votes of a term. Returns number of vote events.
    Meetings that fail are skipped and listed in `failed`."""
    failed = [] if failed is None else failed
    cz_mandates = conn.execute(
        "SELECT m.person_id, m.start_date, m.end_date FROM mandate m WHERE chamber='ep' AND term=?",
        (str(term),),
    ).fetchall()
    since = since or TERM_START[term]
    today = date.today().isoformat()
    n = 0
    for year in TERM_YEARS[term]:
        # the current year's meeting list grows; past years are fixed
        for mtg in _get("meetings", cache=year < date.today().year, year=year, limit=500):
            day = mtg["activity_date"]
            if day < since or not mtg["activity_id"].startswith("MTG-PL"):
                continue
            # past meetings are immutable; re-fetch the last week to pick up late corrections
            cache = (date.fromisoformat(today) - date.fromisoformat(day)).days > 7
            # one malformed meeting must not cost the whole term: skip it, report it at the end
            conn.execute("SAVEPOINT meeting")
            try:
                n += _ingest_meeting(conn, term, mtg, meps, cz_mandates, cache)
            except Exception as e:
                conn.execute("ROLLBACK TO meeting")
                log.exception("EP meeting %s skipped", mtg["activity_id"])
                failed.append(f"{mtg['activity_id']}: {e!r}")
            conn.execute("RELEASE meeting")
        conn.commit()
    return n


def _ingest_meeting(conn, term, mtg, meps, cz_mandates, cache) -> int:
    mid, day = mtg["activity_id"], mtg["activity_date"]
    participants = {_pid(p) for p in mtg.get("had_participant_person", [])}
    excused = {_pid(p) for p in mtg.get("had_excused_person", [])}
    titles: dict[str, tuple[str | None, str | None, str]] = {}
    for item in _paged(f"meetings/{mid}/vote-results", cache=cache):
        docs = item.get("based_on_a_realization_of") or []
        for dec in item.get("consists_of", []):
            titles[_pid(dec)] = (_title(item), docs[0].rsplit("/", 1)[-1] if docs else None, item["activity_id"])
    n = 0
    for dec in _paged(f"meetings/{mid}/decisions", cache=cache):
        if not is_rollcall(dec):
            continue
        vid = dec.get("notation_votingId") or dec["activity_id"]
        ev = f"ep:{vid}"
        parent_title, doc, item_id = titles.get(dec["activity_id"], (None, None, None))
        agenda, proc = procedure(parent_title)
        conn.execute(
            "INSERT OR REPLACE INTO vote_event (id, chamber, term, date, time, session, number, title, title_detail,"
            " outcome, yes_count, no_count, abstain_count, present_count, doc_ref, url,"
            " agenda_id, agenda, stage, motion, key_vote)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev, "ep", str(term), day, (dec.get("activity_start_date") or "")[11:19] or None, mid,
             dec.get("activity_order"), parent_title, _title(dec),
             OUTCOME.get(_first(dec.get("decision_outcome")).rsplit("/", 1)[-1], "other"),
             dec.get("number_of_votes_favor"), dec.get("number_of_votes_against"),
             dec.get("number_of_votes_abstention"), dec.get("number_of_attendees"), doc,
             f"https://data.europarl.europa.eu/{dec['id']}",
             f"ep:{item_id}" if item_id else None, agenda, proc, motion(dec),
             "hlasování o celém textu" if is_whole_text(dec) else None),
        )
        options: dict[str, str] = {}
        for key, opt in (("had_voter_favor", "yes"), ("had_voter_against", "no"), ("had_voter_abstention", "abstain")):
            for p in dec.get(key, []):
                options[_pid(p)] = opt
        for p in participants - options.keys():
            options[p] = "not_voting"
        for p in excused - options.keys():
            options[p] = "excused"
        rows = []
        for mep, opt in options.items():
            pid = meps.get(mep)
            if pid is None:  # MEP not in the term list (rare data gaps): create a bare person
                pid = meps[mep] = resolve_person(conn, "ep", mep, given_name=None, family_name=None)
            rows.append((ev, pid, opt))
        voted = {pid for _, pid, _ in rows}
        for pid, start, end in cz_mandates:
            if pid not in voted and start <= day and (end is None or day <= end):
                rows.append((ev, pid, "absent"))
        conn.execute("DELETE FROM vote WHERE vote_event_id=?", (ev,))
        conn.executemany("INSERT INTO vote (vote_event_id, person_id, option) VALUES (?,?,?)", rows)
        n += 1
    return n


def ingest(conn: sqlite3.Connection, term: int = 10, since: str | None = None) -> None:
    with Run(conn, f"ep{term}") as run:
        meps = ingest_meps(conn, term)
        failed: list[str] = []
        n = ingest_votes(conn, term, meps, since, failed)
        run.detail = f"{len(meps)} MEPs, {n} roll-call votes"
        log.info("EP%s: %s", term, run.detail)
        if failed:  # the rest is committed and stays on the site; the run still reports the gap
            raise RuntimeError(f"{len(failed)} EP meeting(s) skipped: " + "; ".join(failed))
