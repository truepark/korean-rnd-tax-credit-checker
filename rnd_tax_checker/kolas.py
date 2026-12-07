"""Collect and persist the official KOLAS testing-institution list."""

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import psycopg
import requests
import xlrd
from bs4 import BeautifulSoup
from psycopg.rows import dict_row

SOURCE_URL = "https://www.knab.go.kr/usr/inf/srh/InfoTestInsttSearchList.do"
RETRY = timedelta(hours=1)
LOCK_KEY = 719248150
logger = logging.getLogger(__name__)


def _parse_page(response, page):
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "html.parser")
    count = re.search(r"검색결과\s*:\s*([0-9,]+)\s*건", soup.get_text(" ", strip=True))
    form = soup.select_one("form#frm")
    table = next((t for t in soup.select("table") if
                  [th.get_text(" ", strip=True).split(" ")[0] for th in t.select("thead th")][:4]
                  == ["인정번호", "기관명", "공인유효기간", "시도"]), None)
    if not count or form is None or table is None:
        raise ValueError("unexpected_list_structure")
    fields = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')}
    total = int(count[1].replace(",", ""))
    if fields.get("pageNo") != str(page) or fields.get("totalCount") != str(total):
        raise ValueError("pagination_metadata_mismatch")
    rows = []
    for tr in table.select("tbody > tr"):
        cells = tr.find_all("td", recursive=False)
        if len(cells) != 7:
            raise ValueError("unexpected_row_structure")
        number, name, period, region = (cell.get_text(" ", strip=True) for cell in cells[:4])
        link = cells[1].find("a", href=True)
        detail = re.fullmatch(r"javascript:detail\('([0-9]+)',\s*([0-9]+),\s*([0-9]+)\)",
                              link["href"] if link else "")
        dates = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", period)
        if not re.fullmatch(r"KT[0-9]+", number) or not all((name, region, detail, dates)):
            raise ValueError("invalid_institution_row")
        try:
            start, end = map(date.fromisoformat, dates.groups())
        except ValueError:
            raise ValueError("invalid_accreditation_period") from None
        if start > end:
            raise ValueError("invalid_accreditation_period")
        identity = (*detail.groups(), number, name, start.isoformat(), end.isoformat(), region)
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        rows.append({
            "record_key": key, "accreditation_no": number, "institution_name": name,
            "normalized_name": normalize_name(name), "business_registration_no": None,
            "accreditation_scope": None, "valid_from": start.isoformat(), "valid_to": end.isoformat(),
            "region": region, "address": None, "source_url": SOURCE_URL,
        })
    return fields, total, rows


def normalize_name(name):
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _apply_export_addresses(content, records):
    """Cross-check the list against the official export and attach unambiguous addresses."""
    workbook = xlrd.open_workbook(file_contents=content)
    if not workbook.nsheets:
        raise ValueError("empty_export_workbook")
    sheet = workbook.sheet_by_index(0)
    if not sheet.nrows or sheet.row_values(0)[:4] != ["인정번호", "기관명", "공인유효기간", "주소"]:
        raise ValueError("unexpected_export_columns")
    counts = Counter()
    addresses = defaultdict(set)
    for index in range(1, sheet.nrows):
        number, name, period, address = sheet.row_values(index)[:4]
        if not all(isinstance(value, str) for value in (number, name, period, address)):
            raise ValueError("invalid_export_row")
        key = (number.strip(), normalize_name(name), "".join(period.split()))
        counts[key] += 1
        addresses[key].add(address.strip())
    record_keys = [
        (row["accreditation_no"], normalize_name(row["institution_name"]), f'{row["valid_from"]}~{row["valid_to"]}')
        for row in records
    ]
    if counts != Counter(record_keys):
        raise ValueError("list_and_export_disagree")
    for row, key in zip(records, record_keys):
        if len(addresses[key]) == 1:
            row["address"] = next(iter(addresses[key])) or None


def _collect_addresses(session, fields, records):
    try:
        time.sleep(0.5)
        response = session.post(SOURCE_URL, data={**fields, "xlsDownloadYn": "Y"}, timeout=20)
        response.raise_for_status()
        if len(response.content) > 5_000_000:
            return "unavailable"
        _apply_export_addresses(response.content, records)
    except (requests.RequestException, xlrd.XLRDError):
        return "unavailable"
    return "checked"


def collect():
    result = {
        "source": SOURCE_URL, "status": "source_unavailable", "complete": False,
        "identity_verified": False, "tax_eligibility": "requires_separate_review",
        "started_at": datetime.now(timezone.utc), "reported_count": None,
        "total_pages": None, "pages_verified": 0, "pages": [], "duplicate_count": 0,
        "error_code": None, "records": [],
    }
    seen = set()
    deadline = time.monotonic() + 180
    try:
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": SOURCE_URL})
            fields, total, first = _parse_page(session.get(SOURCE_URL, timeout=20), 1)
            result["reported_count"] = total
            if not 0 < total <= 2000:
                raise ValueError("unexpected_reported_count")
            pages = (total + 9) // 10
            result["total_pages"] = pages
            for page in range(1, pages + 1):
                result["pages"].append({"page": page, "status": "failed", "collected_count": 0})
                rows = first
                if page > 1:
                    if time.monotonic() >= deadline:
                        raise ValueError("collection_deadline")
                    time.sleep(0.5)
                    payload = {**fields, "pageNo": str(page), "xlsDownloadYn": "N"}
                    _, observed, rows = _parse_page(session.post(SOURCE_URL, data=payload, timeout=20), page)
                    if observed != total:
                        raise ValueError("reported_count_changed")
                keys = {row["record_key"] for row in rows}
                duplicates = len(rows) - len(keys - seen)
                result["pages"][-1]["collected_count"] = len(rows)
                result["duplicate_count"] += duplicates
                if duplicates:
                    raise ValueError("duplicate_source_record")
                if len(rows) != min(10, total - (page - 1) * 10):
                    raise ValueError("unexpected_page_size")
                result["records"].extend(rows)
                seen.update(keys)
                result["pages"][-1]["status"] = "verified"
                result["pages_verified"] = page
            _, final_total, final_rows = _parse_page(session.get(SOURCE_URL, timeout=20), 1)
            if final_total != total or final_rows != first:
                raise ValueError("source_changed")
            result["address_export_status"] = _collect_addresses(session, fields, result["records"])
            result.update(status="complete", complete=True)
    except requests.RequestException as exc:
        result["error_code"] = type(exc).__name__
    except ValueError as exc:
        result.update(status="validation_failed", error_code=str(exc))
    result.update(completed_at=datetime.now(timezone.utc), collected_count=len(seen))
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS kolas_collection_runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at timestamptz NOT NULL,
    completed_at timestamptz NOT NULL,
    reported_count integer,
    collected_count integer NOT NULL,
    pages_verified integer NOT NULL,
    complete boolean NOT NULL,
    status text NOT NULL,
    source_url text NOT NULL,
    error_code text
);
CREATE TABLE IF NOT EXISTS kolas_institutions (
    run_id bigint NOT NULL REFERENCES kolas_collection_runs,
    record_key text NOT NULL,
    accreditation_no text NOT NULL,
    institution_name text NOT NULL,
    normalized_name text NOT NULL,
    business_registration_no text,
    accreditation_scope text,
    valid_from date NOT NULL,
    valid_to date NOT NULL,
    region text NOT NULL,
    address text,
    source_url text NOT NULL,
    collected_at timestamptz NOT NULL,
    PRIMARY KEY (run_id, record_key)
);
CREATE TABLE IF NOT EXISTS kolas_snapshot_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    active_run_id bigint REFERENCES kolas_collection_runs,
    last_success_at timestamptz,
    expires_at timestamptz,
    next_refresh_at timestamptz NOT NULL,
    last_error_code text
);
"""

INSERT_RECORD = """
INSERT INTO kolas_institutions
    (run_id, record_key, accreditation_no, institution_name, normalized_name, business_registration_no,
     accreditation_scope, valid_from, valid_to, region, address, source_url, collected_at)
VALUES (%(run_id)s, %(record_key)s, %(accreditation_no)s, %(institution_name)s, %(normalized_name)s,
        %(business_registration_no)s, %(accreditation_scope)s, %(valid_from)s, %(valid_to)s,
        %(region)s, %(address)s, %(source_url)s, %(collected_at)s)
"""


def _connect():
    return psycopg.connect(os.environ["RNDIA_DATABASE_URL"], connect_timeout=10,
                           options="-c statement_timeout=10000", row_factory=dict_row)


def _save_run(conn, result):
    return conn.execute("""
        INSERT INTO kolas_collection_runs
            (started_at, completed_at, reported_count, collected_count, pages_verified,
             complete, status, source_url, error_code)
        VALUES (%(started_at)s, %(completed_at)s, %(reported_count)s, %(collected_count)s,
                %(pages_verified)s, %(complete)s, %(status)s, %(source)s, %(error_code)s)
        RETURNING run_id
    """, result).fetchone()["run_id"]


def _publish(conn, result, ttl):
    run_id = _save_run(conn, result)
    completed = result["completed_at"]
    with conn.cursor() as cur:
        cur.executemany(INSERT_RECORD, (
            dict(record, run_id=run_id, collected_at=completed) for record in result["records"]
        ))
    conn.execute("""
        INSERT INTO kolas_snapshot_state (active_run_id, last_success_at, expires_at, next_refresh_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (singleton) DO UPDATE SET active_run_id=EXCLUDED.active_run_id,
            last_success_at=EXCLUDED.last_success_at, expires_at=EXCLUDED.expires_at,
            next_refresh_at=EXCLUDED.next_refresh_at, last_error_code=NULL
    """, (run_id, completed, completed + ttl, completed + ttl))
    conn.execute("DELETE FROM kolas_institutions WHERE run_id <> %s", (run_id,))


def refresh():
    """Run one due refresh. The transaction lock also works with pooled connections."""
    try:
        if not os.getenv("RNDIA_DATABASE_URL"):
            return timedelta(days=1)
        ttl = timedelta(days=max(7, int(os.getenv("KOLAS_REFRESH_INTERVAL_DAYS", "7"))))
        with _connect() as conn:
            if not conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                                (LOCK_KEY,)).fetchone()["acquired"]:
                return RETRY
            conn.execute(SCHEMA)
            state = conn.execute("SELECT next_refresh_at FROM kolas_snapshot_state").fetchone()
            now = datetime.now(timezone.utc)
            if state and state["next_refresh_at"] > now:
                return state["next_refresh_at"] - now
            result = collect()
            if result["complete"]:
                try:
                    with conn.transaction():
                        _publish(conn, result, ttl)
                except psycopg.Error as exc:
                    logger.warning("KOLAS publish failed: %s sqlstate=%s", type(exc).__name__, exc.sqlstate)
                    result.update(complete=False, status="storage_failed", error_code="storage_failed")
            if not result["complete"]:
                _save_run(conn, result)
                conn.execute("""
                    INSERT INTO kolas_snapshot_state (next_refresh_at, last_error_code) VALUES (%s, %s)
                    ON CONFLICT (singleton) DO UPDATE SET next_refresh_at=EXCLUDED.next_refresh_at,
                        last_error_code=EXCLUDED.last_error_code
                """, (result["completed_at"] + RETRY, result["error_code"]))
            conn.execute("""
                DELETE FROM kolas_collection_runs
                WHERE run_id NOT IN (SELECT run_id FROM kolas_collection_runs ORDER BY run_id DESC LIMIT 30)
                  AND NOT EXISTS (SELECT 1 FROM kolas_snapshot_state WHERE active_run_id=run_id)
            """)
        logger.info("KOLAS refresh: status=%s reported=%s collected=%s pages=%s addresses=%s error=%s",
                    result["status"], result["reported_count"], result["collected_count"],
                    result["pages_verified"], result.get("address_export_status"), result["error_code"])
        return ttl if result["complete"] else RETRY
    except (psycopg.Error, ValueError, OverflowError) as exc:
        logger.warning("KOLAS refresh failed: %s sqlstate=%s", type(exc).__name__, getattr(exc, "sqlstate", None))
        return RETRY


def snapshot_status():
    if not os.getenv("RNDIA_DATABASE_URL"):
        return {"status": "source_unavailable", "source": SOURCE_URL, "stale": None}
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT s.active_run_id, s.last_success_at::text, s.next_refresh_at::text,
                       s.expires_at <= CURRENT_TIMESTAMP AS stale, s.last_error_code,
                       r.reported_count, r.collected_count, r.pages_verified
                FROM kolas_snapshot_state s
                LEFT JOIN kolas_collection_runs r ON r.run_id=s.active_run_id
            """).fetchone()
    except psycopg.Error:
        row = None
    return {"status": "available" if row and row["active_run_id"] else "source_unavailable",
            "source": SOURCE_URL, "stale": None, **(row or {})}


def refresh_forever():
    while True:
        time.sleep(max(1, refresh().total_seconds()))


def lookup(number, day, names=()):
    """Match official identifiers and keep name-based candidates separate."""
    result = {
        "business_registration_no": number, "transaction_date": day.isoformat(),
        "source_url": SOURCE_URL, "source_status": "source_unavailable",
        "identity_status": "source_unavailable", "identity_verified": False,
        "accreditation_status": "unknown", "collected_at": None, "stale": None,
        "records": [], "tax_eligibility": "requires_separate_review",
    }
    if not os.getenv("RNDIA_DATABASE_URL"):
        return result
    normalized = sorted({normalize_name(name) for name in names if name and name.strip()})
    try:
        with _connect() as conn:
            snapshot = conn.execute("""
                SELECT s.last_success_at, s.expires_at <= CURRENT_TIMESTAMP AS stale,
                    EXISTS (
                        SELECT 1 FROM kolas_institutions i
                        WHERE i.run_id=s.active_run_id AND i.business_registration_no IS NULL
                    ) AS incomplete_identifiers,
                    COALESCE((
                        SELECT jsonb_agg(to_jsonb(matches) ORDER BY accreditation_no, record_key)
                        FROM (
                            SELECT record_key, accreditation_no, institution_name,
                                business_registration_no, accreditation_scope, valid_from, valid_to,
                                region, address, source_url
                            FROM kolas_institutions i
                            WHERE i.run_id=s.active_run_id
                              AND (i.business_registration_no=%s OR
                                   ((%s OR i.business_registration_no IS NULL) AND i.normalized_name=ANY(%s)))
                        ) matches
                    ), '[]'::jsonb) AS records
                FROM kolas_snapshot_state s WHERE s.active_run_id IS NOT NULL
            """, (number, number is None, normalized)).fetchone()
    except psycopg.Error:
        return result
    if not snapshot:
        return result
    matches = snapshot["records"]
    exact = [r for r in matches if number and r["business_registration_no"] == number]
    records = exact or matches
    stale = snapshot["stale"]
    if exact:
        identity = "verified"
    elif len(records) > 1:
        identity = "ambiguous"
    elif records:
        identity = "candidate_match"
    elif stale or (number and snapshot["incomplete_identifiers"]):
        identity = "insufficient_data"
    else:
        identity = "not_found"
    for record in records:
        start = date.fromisoformat(record["valid_from"])
        end = date.fromisoformat(record["valid_to"])
        record["accreditation_status"] = (
            "expired" if day > end else "not_yet_valid" if day < start else "within_period"
        )
    statuses = {record["accreditation_status"] for record in records}
    result.update(
        source_status="stale" if stale else "available", identity_status=identity,
        identity_verified=bool(exact), records=records,
        accreditation_status=next(iter(statuses)) if len(statuses) == 1 else "mixed" if statuses else "unknown",
        collected_at=snapshot["last_success_at"].isoformat(), stale=stale,
    )
    return result
