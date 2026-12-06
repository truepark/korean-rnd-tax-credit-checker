import os
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
import pytest
import requests
from psycopg import sql
from psycopg.rows import dict_row

from rnd_tax_checker import kolas


def response(page, total, ids):
    rows = "".join(
        f"<tr><td>KT1</td><td><a href=\"javascript:detail('02',1,{i})\">기관 {i}</a></td>"
        "<td>2025-01-01 ~ 2029-12-31</td><td>서울</td><td></td><td></td><td></td></tr>"
        for i in ids
    )
    html = f"""
        <form id="frm"><input type="hidden" name="pageNo" value="{page}">
        <input type="hidden" name="totalCount" value="{total}">
        <p>검색결과 : {total}건</p>
        <table><thead><tr><th>인정번호<br>(ACC.NO)</th><th>기관명</th>
        <th>공인유효기간</th><th>시도</th></tr></thead><tbody>{rows}</tbody></table></form>
    """
    return Mock(content=html.encode())


def collect(first, *rest):
    with patch.object(kolas.requests, "Session") as session, patch.object(kolas.time, "sleep"):
        client = session.return_value.__enter__.return_value
        client.get.side_effect = [first, first]
        client.post.side_effect = rest
        return kolas.collect()


def test_collect_distinct_rows_with_same_accreditation():
    data = collect(response(1, 11, range(10)), response(2, 11, [10]))
    assert data["complete"]
    assert data["pages_verified"] == 2
    assert data["reported_count"] == data["collected_count"] == len(data["records"]) == 11
    assert {r["accreditation_no"] for r in data["records"]} == {"KT1"}
    assert all(r["business_registration_no"] is None for r in data["records"])
    assert all(r["valid_from"] == "2025-01-01" for r in data["records"])


@pytest.mark.parametrize(("second", "error", "duplicates"), [
    (response(1, 11, [10]), "pagination_metadata_mismatch", 0),
    (response(2, 11, [0]), "duplicate_source_record", 1),
    (response(2, 11, []), "unexpected_page_size", 0),
    (response(2, 12, [10, 11]), "reported_count_changed", 0),
    (Mock(content=b"<html>Service unavailable</html>"), "unexpected_list_structure", 0),
    (requests.HTTPError(), "HTTPError", 0),
])
def test_collect_rejects_incomplete_pages(second, error, duplicates):
    data = collect(response(1, 11, range(10)), second)
    assert not data["complete"]
    assert data["error_code"] == error
    assert data["duplicate_count"] == duplicates
    assert data["pages_verified"] == 1


def test_collect_rechecks_first_page():
    with patch.object(kolas.requests, "Session") as session:
        client = session.return_value.__enter__.return_value
        client.get.side_effect = [response(1, 1, [1]), response(1, 1, [2])]
        data = kolas.collect()
    assert not data["complete"]
    assert data["error_code"] == "source_changed"


@pytest.fixture
def postgres(monkeypatch):
    url = os.getenv("KOLAS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("KOLAS_TEST_DATABASE_URL missing")
    schema = "test_kolas_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        def connect():
            return psycopg.connect(url, row_factory=dict_row, options=f"-c search_path={schema}")

        monkeypatch.setenv("RNDIA_DATABASE_URL", "test")
        monkeypatch.setattr(kolas, "_connect", connect)
        try:
            yield connect
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_snapshot_transactions(postgres, monkeypatch):
    initial = collect(response(1, 1, [1]))
    get_collection = Mock(return_value=initial)
    monkeypatch.setattr(kolas, "collect", get_collection)
    assert kolas.refresh() == timedelta(days=7)
    active = kolas.snapshot_status()
    assert active["collected_count"] == 1
    assert not active["stale"]
    kolas.refresh()
    get_collection.assert_called_once()

    def expire():
        with postgres() as conn:
            conn.execute("UPDATE kolas_snapshot_state SET expires_at=now(), next_refresh_at=now()")

    expire()
    get_collection.return_value = dict(initial, complete=False, status="validation_failed", error_code="test")
    assert kolas.refresh() == kolas.RETRY
    assert kolas.snapshot_status()["stale"]
    assert kolas.snapshot_status()["active_run_id"] == active["active_run_id"]

    expire()
    get_collection.return_value = dict(initial, records=[initial["records"][0], initial["records"][0]])
    assert kolas.refresh() == kolas.RETRY
    assert kolas.snapshot_status()["last_error_code"] == "storage_failed"
    assert kolas.snapshot_status()["active_run_id"] == active["active_run_id"]
    with postgres() as conn:
        assert conn.execute("SELECT count(*) AS n FROM kolas_institutions").fetchone()["n"] == 1

    expire()
    get_collection.return_value = initial
    assert kolas.refresh() == timedelta(days=7)
    current = kolas.snapshot_status()
    assert current["active_run_id"] != active["active_run_id"]
    assert current["last_error_code"] is None
    with postgres() as conn:
        assert conn.execute("SELECT run_id FROM kolas_institutions").fetchall() == [
            {"run_id": current["active_run_id"]}
        ]


def test_refresh_lock(postgres, monkeypatch):
    get_collection = Mock()
    monkeypatch.setattr(kolas, "collect", get_collection)
    with postgres() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (kolas.LOCK_KEY,))
        assert kolas.refresh() == kolas.RETRY
    get_collection.assert_not_called()


def test_rndia_seven_day_cache(monkeypatch):
    import remote_mcp_server as server

    now = 2000000000
    source = Mock(return_value={
        "status": "confirmed",
        "metadata": {"status": "confirmed", "columns": ["사업자등록번호", "업체명", "승인일자", "만료일자"]},
        "records": [["0123456789", "기관", "2025-01-01", "2029-12-31"]],
    })
    clock = Mock(return_value=now)
    monkeypatch.setattr(server, "_RNDIA_CACHE", None)
    monkeypatch.setattr(server, "_RNDIA_LAST_ATTEMPT", 0)
    monkeypatch.setattr(server, "_RNDIA_LAST_ERROR", None)
    monkeypatch.setattr(server, "_RNDIA_DB_OK", False)
    monkeypatch.setattr(server, "_rndia_db", Mock(return_value=None))
    monkeypatch.setattr(server, "_rndia_fetch_sync", source)
    monkeypatch.setattr(server.time, "time", clock)
    assert server._rndia_diagnostic_sync()["refresh_interval_days"] == 7
    clock.return_value += 7 * 86400 - 1
    assert server._search_rndia_sync("012-34-56789", "2026-12-07")["status"] == "matched"
    assert source.call_count == 1
    clock.return_value += 1
    server._rndia_diagnostic_sync()
    assert source.call_count == 2
