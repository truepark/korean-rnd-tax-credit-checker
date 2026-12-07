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
    with (patch.object(kolas.requests, "Session") as session, patch.object(kolas.time, "sleep"),
          patch.object(kolas, "_collect_addresses", return_value="checked")):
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


def test_lookup_uses_only_official_number_for_verification(postgres, monkeypatch):
    from datetime import date

    batch = collect(response(1, 3, [1, 2, 3]))
    batch["records"][0]["business_registration_no"] = "0012345678"
    batch["records"][2]["normalized_name"] = batch["records"][1]["normalized_name"]
    monkeypatch.setattr(kolas, "collect", lambda: batch)
    kolas.refresh()

    day = date(2030, 1, 1)
    verified = kolas.lookup("0012345678", day, ["기관 2"])
    assert verified["identity_status"] == "verified"
    assert verified["identity_verified"]
    assert verified["accreditation_status"] == "expired"
    assert verified["tax_eligibility"] == "requires_separate_review"

    no_number = kolas.lookup("0012345679", day)
    assert no_number["identity_status"] == "insufficient_data"
    assert not no_number["records"]
    named = kolas.lookup(None, day, ["기관 1"])
    assert named["identity_status"] == "candidate_match"
    assert not named["identity_verified"]
    assert named["business_registration_no"] is None
    ambiguous_by_name = kolas.lookup(None, day, ["기관 2"])
    assert ambiguous_by_name["identity_status"] == "ambiguous"
    assert not ambiguous_by_name["identity_verified"]
    assert kolas.lookup(None, day, ["없는 기관"])["identity_status"] == "not_found"
    # A known conflicting number rules out the same-name candidate.
    assert kolas.lookup("0012345679", day, ["기관 1"])["identity_status"] == "insufficient_data"

    ambiguous = kolas.lookup("0012345679", day, ["기관 2"])
    assert ambiguous["identity_status"] == "ambiguous"
    assert not ambiguous["identity_verified"]

    with postgres() as conn:
        conn.execute("UPDATE kolas_institutions SET normalized_name='other' WHERE institution_name='기관 3'")
    candidate = kolas.lookup("0012345679", day, [" 기관  2 "])
    assert candidate["identity_status"] == "candidate_match"
    assert not candidate["identity_verified"]
    with postgres() as conn:
        conn.execute("UPDATE kolas_institutions SET business_registration_no='0012345680' WHERE business_registration_no IS NULL")
    assert kolas.lookup("0012345679", day)["identity_status"] == "not_found"


def test_lookup_without_source(monkeypatch):
    import remote_mcp_server as server

    monkeypatch.delenv("RNDIA_DATABASE_URL", raising=False)
    result = server._search_kolas_sync("001-23-45678", "2026-12-07")
    assert result["business_registration_no"] == "0012345678"
    assert result["identity_status"] == "source_unavailable"
    assert not result["identity_verified"]
    assert server._search_kolas_sync("00123abc5678")["source_status"] == "invalid_input"


def test_integrated_http_and_excel(monkeypatch):
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    from unittest.mock import AsyncMock

    from starlette.testclient import TestClient
    import remote_mcp_server as server

    number = "0012345678"
    koita = {"business_number": number, "status": "confirmed", "total_count": 1,
             "records": [{"company_name": "KOITA 기관"}]}
    rndia = {"business_number": number, "status": "matched", "records": [{"company_name": "RNDIA 기관"}]}
    kolas_result = {"source_status": "available", "identity_status": "candidate_match",
                    "identity_verified": False, "records": []}
    koita_lookup = AsyncMock(return_value=koita)
    rndia_lookup = AsyncMock(return_value=rndia)
    monkeypatch.setattr(server, "search_rnd_lab", koita_lookup)
    monkeypatch.setattr(server, "search_rndia", rndia_lookup)
    lookup = Mock(return_value=kolas_result)
    monkeypatch.setattr(kolas, "lookup", lookup)
    with TestClient(server.mcp.streamable_http_app()) as client:
        named_only = client.get("/search-kolas", params={"institution_name": "기관 예시"}).json()
        assert named_only == kolas_result
        assert lookup.call_args.args[0] is None
        assert lookup.call_args.args[2] == ("기관 예시",)
        koita_lookup.assert_not_called()
        rndia_lookup.assert_not_called()
        assert client.get("/search-kolas").json()["source_status"] == "invalid_input"
        result = client.get(f"/search-rnd-institutions/{number}").json()
        assert result["koita"] == koita
        assert result["rndia"] == rndia
        assert result["kolas"] == kolas_result
        assert lookup.call_args.args[2] == ["KOITA 기관", "RNDIA 기관"]
        named = client.get(f"/search-rnd-institutions/{number}", params={"institution_name": " 주식회사 예시 "})
        assert named.json()["kolas"] == kolas_result
        assert lookup.call_args.args[2] == ["KOITA 기관", "RNDIA 기관", "주식회사 예시"]
        assert named.json()["kolas"]["identity_verified"] is False
        assert client.get(f"/search-kolas/{number}?institution_name=Example").json() == kolas_result
        assert lookup.call_args.args[2] == ("Example",)
        assert "KOLAS 갱신일" in client.get("/integrated").text
        for width, last_column in [(16, "P"), (26, "Z"), (32, "AF")]:
            xlsx = client.post("/dashboard-export", json=[[number] + ["test"] * (width - 1)])
            assert xlsx.status_code == 200
            with zipfile.ZipFile(io.BytesIO(xlsx.content)) as book:
                sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
                cells = sheet.findall(".//{*}c")
                assert cells[0].attrib == {"r": "A1", "t": "inlineStr"}
                assert cells[0].find(".//{*}t").text == number
                assert cells[-1].attrib["r"] == last_column + "1"


def test_official_workbook_addresses_and_count_validation():
    data = collect(response(1, 2, [1, 2]))
    workbook = Mock()
    sheet = workbook.sheet_by_index.return_value
    sheet.nrows = 3
    sheet.row_values.side_effect = [
        ["인정번호", "기관명", "공인유효기간", "주소", "담당자", "전화번호", "팩스번호"],
        ["KT1", "기관 1", "2025-01-01 ~ 2029-12-31", "서울시 주소 1", "", "", ""],
        ["KT1", "기관 2", "2025-01-01 ~ 2029-12-31", "서울시 주소 2", "", "", ""],
    ]
    with patch.object(kolas.xlrd, "open_workbook", return_value=workbook):
        kolas._apply_export_addresses(b"test", data["records"])
    assert [row["address"] for row in data["records"]] == ["서울시 주소 1", "서울시 주소 2"]

    sheet.nrows = 2
    sheet.row_values.side_effect = [
        ["인정번호", "기관명", "공인유효기간", "주소"],
        ["KT1", "기관 1", "2025-01-01 ~ 2029-12-31", "서울시 주소 1"],
    ]
    with patch.object(kolas.xlrd, "open_workbook", return_value=workbook):
        with pytest.raises(ValueError, match="list_and_export_disagree"):
            kolas._apply_export_addresses(b"test", data["records"])
