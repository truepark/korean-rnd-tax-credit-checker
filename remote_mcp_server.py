from __future__ import annotations

import os
import logging
from starlette.concurrency import run_in_threadpool

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from rnd_tax_checker import kolas
from rnd_tax_checker.rnd_or_kr import lookup_rnd_lab

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

PORT = int(os.getenv("PORT", "10000"))

mcp = FastMCP(
    "korean-rnd-tax-credit-checker",
    host="0.0.0.0",
    port=PORT,
    stateless_http=True,
    json_response=True,
)


def _search_rnd_lab_sync(business_number: str) -> dict:
    """사업자번호로 rnd.or.kr 기업부설연구소/연구개발전담부서 등록 여부를 공식 조회한다.

    사용자가 하이픈을 포함해 입력해도 내부에서 숫자 10자리로 정규화한다.
    POST 직접조회가 우선이며, 필요 시 브라우저 자동화 fallback을 사용한다.
    """
    try:
        return lookup_rnd_lab(business_number, headless=True).to_dict()
    except ValueError as exc:
        return {"status": "invalid_input", "business_number": business_number, "total_count": None, "records": [], "error": str(exc), "lookup_method": ""}


@mcp.tool()
async def search_rnd_lab(business_number: str) -> dict:
    """Look up official KOITA research lab registration by business number."""
    return await run_in_threadpool(_search_rnd_lab_sync, business_number)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "service": "korean-rnd-tax-credit-checker-mcp"})


@mcp.custom_route("/search-rnd-lab/{business_number}", methods=["GET"])
async def search_rnd_lab_http(request: Request) -> JSONResponse:
    business_number = request.path_params["business_number"]
    result = await search_rnd_lab(business_number)
    return JSONResponse(result)


@mcp.custom_route("/html-probe", methods=["GET"])
async def html_probe(_: Request) -> HTMLResponse:
    logger.info("RND HTML probe requested")
    return HTMLResponse("<!doctype html><html lang='en'><head><meta charset='utf-8'><title>RND access probe</title></head><body><h1>RND HTML probe OK</h1><p>Static connectivity test; no research lookup performed.</p></body></html>", headers={"Cache-Control": "no-store"})



@mcp.custom_route("/", methods=["GET"])
async def dashboard(_: Request) -> HTMLResponse:
    return HTMLResponse("""<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RND 통합 조회</title><style>
body{font:16px system-ui,sans-serif;background:#f4f6fa;color:#17243b;margin:0}main{max-width:1200px;margin:40px auto;padding:24px}section{background:white;padding:24px;border-radius:12px;margin:16px 0}textarea{box-sizing:border-box;width:100%;min-height:100px;padding:12px;font:inherit}button{background:#174b85;color:white;border:0;padding:12px 20px;border-radius:6px;margin:8px 8px 8px 0;cursor:pointer}button:disabled{opacity:.5}table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}th{background:#eaf0f7} .scroll{overflow:auto}small{color:#52647a}</style></head><body><main><h1>RND 통합 조회</h1><p><a href="/integrated">KOITA·RNDIA·KOLAS 통합 조회 열기</a></p><p>사업자등록번호로 기업부설연구소 및 최초 인정일을 확인합니다.</p><section><label for="numbers">사업자번호 (줄바꿈, 쉼표 또는 공백 구분, 최대 20개)</label><textarea id="numbers" placeholder="123-86-50786"></textarea><button id="run">KOITA 조회</button><button id="export" disabled>Excel 다운로드 (.xlsx)</button><p id="progress" role="status"></p><small>전문연구사업자 및 KOLAS는 통합 조회에서 확인할 수 있습니다. 조회 실패는 미등록이 아닙니다.</small></section><section class="scroll"><table><thead><tr id="head"></tr></thead><tbody id="rows"></tbody></table></section><p><a href="https://www.rnd.or.kr/user/infoservice/search5.do">KOITA 공식 조회</a> · 기관 인정 여부만으로 세액공제 적격성이 확정되지 않습니다.</p></main><script>
const cols=['사업자번호','조회상태','등록건수','기업명','연구소명','규모','연구분야','구분','최초 인정일','회사주소','연구소주소','상세상태','오류','조회방식','조회시각','출처'];
const byId=id=>document.getElementById(id);let rows=[];
function cell(parent,tag,value){const el=document.createElement(tag);el.textContent=value??'';parent.appendChild(el);}
cols.forEach(c=>cell(byId('head'),'th',c));
function add(row){rows.push(row);const tr=document.createElement('tr');row.forEach(v=>cell(tr,'td',v));byId('rows').appendChild(tr);}
byId('run').onclick=async()=>{const raw=byId('numbers').value.trim().split(/[\\s,;]+/).filter(Boolean);const nums=[...new Set(raw.map(x=>x.replace(/-/g,'')))];if(!nums.length||nums.length>20||nums.some(x=>!/^\\d{10}$/.test(x))){byId('progress').textContent='10자리 사업자번호를 최대 20개 입력하세요.';return;}rows=[];byId('rows').replaceChildren();byId('run').disabled=true;byId('export').disabled=true;try{for(const [i,n] of nums.entries()){byId('progress').textContent=(i+1)+' / '+nums.length+' 조회 중';try{const res=await fetch('/search-rnd-lab/'+n,{cache:'no-store',signal:AbortSignal.timeout(120000)});if(!res.ok)throw Error('HTTP '+res.status);const d=await res.json();const records=Array.isArray(d.records)?d.records:[];const confirmed=d.business_number===n&&d.status==='confirmed'&&records.length>0&&d.total_count===records.length;const zero=d.business_number===n&&d.status==='zero_results'&&d.total_count===0&&records.length===0;const status=confirmed?'공식 조회 확인':zero?'공식 검색 0건':'조회 실패/미확인';for(const r of confirmed?records:[{}])add([n,status,confirmed||zero?d.total_count:'',r.company_name,r.lab_name,r.scale,r.research_field,r.lab_type,r.detail_status==='confirmed'?r.first_recognition_date:'',r.company_address,r.lab_address,r.detail_status,d.error||(!confirmed&&!zero?'응답 검증 실패':''),d.lookup_method,new Date().toISOString(),d.source]);}catch(e){add([n,'조회 실패','','','','','','','','','','',String(e),'',new Date().toISOString(),'']);}}byId('progress').textContent='조회 완료: '+nums.length+'개 업체';}finally{byId('run').disabled=false;byId('export').disabled=!rows.length;}};
byId('export').onclick=async()=>{try{const res=await fetch('/dashboard-export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify([cols,...rows])});if(!res.ok)throw Error('HTTP '+res.status);const url=URL.createObjectURL(await res.blob());const a=document.createElement('a');a.href=url;a.download='RND-results.xlsx';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){byId('progress').textContent='Excel 다운로드 실패: '+e;}};
</script></body></html>""", headers={"Cache-Control": "no-store"})


@mcp.custom_route("/integrated", methods=["GET"])
async def integrated_dashboard(_: Request) -> HTMLResponse:
    return HTMLResponse("""<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>RND 통합 조회</title><style>
body{font:16px system-ui,sans-serif;background:#f4f6fa;color:#17243b;margin:0}main{max-width:1200px;margin:40px auto;padding:24px}section{background:white;padding:24px;border-radius:12px;margin:16px 0}textarea{box-sizing:border-box;width:100%;min-height:100px;padding:12px;font:inherit}button{background:#174b85;color:white;border:0;padding:12px 20px;border-radius:6px;margin:8px 8px 8px 0;cursor:pointer}button:disabled{opacity:.5}table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}th{background:#eaf0f7} .scroll{overflow:auto}small{color:#52647a}</style></head><body><main><h1>RND 통합 조회</h1><p>사업자등록번호로 KOITA·RNDIA·KOLAS 기관 정보를 확인합니다.</p><section><label for="numbers">사업자번호 (줄바꿈, 쉼표 또는 공백 구분, 최대 20개)</label><textarea id="numbers" placeholder="123-86-50786"></textarea><label for="day">거래 기준일 (미입력 시 한국시간 오늘)</label><input id="day" type="date"><button id="run">통합 조회</button><button id="export" disabled>Excel 다운로드 (.xlsx)</button><p id="progress" role="status"></p><small>현재 공개자료 기준입니다. KOLAS 기관명 일치는 후보로 표시합니다. 조회 실패는 미등록이 아닙니다.</small></section><section class="scroll"><table><thead><tr id="head"></tr></thead><tbody id="rows"></tbody></table></section><p><a href="https://www.rnd.or.kr/user/infoservice/search5.do">KOITA 공식 조회</a> · <a href="https://www.rndia.or.kr/info/publicData/list.do">RNDIA 공식 자료</a> · <a href="https://www.knab.go.kr/usr/inf/srh/InfoTestInsttSearchList.do">KOLAS 공식 조회</a> · 기관 인정 여부만으로 세액공제 적격성이 확정되지 않습니다.</p></main><script>
const cols=['사업자번호','출처기관','조회상태','기업명','연구소명','규모','연구분야','구분','최초 인정일','회사주소','연구소주소','상세상태','등록건수','신고업종1','신고업종2','신고번호','승인일자','만료일자','거래 기준일','기간판정','자료파일','자료상태','오류','조회시각','출처','세액공제 판단','KOLAS 동일성','KOLAS 인정번호','KOLAS 인정분야','KOLAS 유효 시작일','KOLAS 유효 종료일','KOLAS 갱신일'];
const byId=id=>document.getElementById(id);let rows=[];
function cell(parent,tag,value){const el=document.createElement(tag);el.textContent=value??'';parent.appendChild(el);}
cols.forEach(c=>cell(byId('head'),'th',c));
function add(values){const row=cols.map(c=>values[c]??'');rows.push(row);const tr=document.createElement('tr');row.forEach(v=>cell(tr,'td',v));byId('rows').appendChild(tr);}
async function get(path){const res=await fetch(path,{cache:'no-store',signal:AbortSignal.timeout(120000)});if(!res.ok)throw Error('HTTP '+res.status);return await res.json();}
byId('run').onclick=async()=>{const nums=[...new Set(byId('numbers').value.trim().split(/[\\s,;]+/).filter(Boolean).map(x=>x.replace(/-/g,'')))];if(!nums.length||nums.length>20||nums.some(x=>!/^\\d{10}$/.test(x))){byId('progress').textContent='10자리 사업자번호를 최대 20개 입력하세요.';return;}const day=byId('day').value;rows=[];byId('rows').replaceChildren();byId('run').disabled=true;byId('export').disabled=true;try{for(const [i,n] of nums.entries()){byId('progress').textContent=(i+1)+' / '+nums.length+' 조회 중';const base={'사업자번호':n,'조회시각':new Date().toISOString(),'세액공제 판단':'실제 연구용역 및 법령 요건 별도 검토'};let data;
try{data=await get('/search-rnd-institutions/'+n+(day?'?transaction_date='+encodeURIComponent(day):''));}
catch(e){for(const source of ['KOITA','RNDIA','KOLAS'])add({...base,'출처기관':source,'조회상태':'조회 실패','오류':String(e)});continue;}
try{const d=data.koita;const rr=Array.isArray(d.records)?d.records:[];const ok=d.business_number===n&&d.status==='confirmed'&&rr.length>0&&d.total_count===rr.length;const zero=d.business_number===n&&d.status==='zero_results'&&d.total_count===0&&rr.length===0;for(const r of ok?rr:[{}])add({...base,'출처기관':'KOITA','조회상태':ok?'공식 조회 확인':zero?'공식 검색 0건':'조회 실패/미확인','기업명':r.company_name,'연구소명':r.lab_name,'규모':r.scale,'연구분야':r.research_field,'구분':r.lab_type,'최초 인정일':r.detail_status==='confirmed'?r.first_recognition_date:'','회사주소':r.company_address,'연구소주소':r.lab_address,'상세상태':r.detail_status,'등록건수':ok||zero?d.total_count:'','오류':d.error||(!ok&&!zero?'응답 검증 실패':''),'출처':d.source});}catch(e){add({...base,'출처기관':'KOITA','조회상태':'조회 실패','오류':String(e)});}
try{const d=data.rndia;const rr=Array.isArray(d.records)?d.records:[];const ok=d.business_number===n&&d.status==='matched'&&rr.length>0;const zero=d.business_number===n&&d.status==='no_match_in_snapshot'&&rr.length===0;for(const r of ok?rr:[{}])add({...base,'출처기관':'RNDIA','조회상태':ok?'신고정보 일치':zero?'공개자료 내 미확인':'조회 실패/미확인','기업명':r.company_name,'구분':r.registration_type,'신고업종1':r.industry_1,'신고업종2':r.industry_2,'신고번호':r.registration_number,'승인일자':r.approval_date,'만료일자':r.expiry_date,'거래 기준일':d.transaction_date,'기간판정':({within_period:'기록된 기간 내',outside_period:'기록된 기간 외',unknown:'판단 보류'})[r.period_status]||'','자료파일':d.attachment,'자료상태':d.stale===true?'갱신 확인 필요':d.stale===false?'갱신 오류 없음':'미확인','오류':d.source_error?JSON.stringify(d.source_error):(!ok&&!zero?'응답 검증 실패':''),'출처':d.source});}catch(e){add({...base,'출처기관':'RNDIA','조회상태':'조회 실패','오류':String(e)});}
const k=data.kolas;
const sourceStatus={available:'공식 자료 확인',stale:'이전 공식 자료',source_unavailable:'조회 실패/자료 없음',invalid_input:'입력 오류'};
const identityStatus={verified:'사업자번호 일치',candidate_match:'기관명 일치 후보',ambiguous:'복수 후보',not_found:'공식 자료 내 미확인',insufficient_data:'동일성 확인 정보 부족',source_unavailable:'자료 조회 실패'};
const periodStatus={within_period:'기록된 기간 내',expired:'인정기간 만료',not_yet_valid:'인정기간 시작 전'};
for(const r of k.records.length?k.records:[{}]){
  add({...base,'출처기관':'KOLAS','조회상태':sourceStatus[k.source_status],
    '기업명':r.institution_name,'회사주소':r.address||r.region,'거래 기준일':k.transaction_date,
    '기간판정':periodStatus[r.accreditation_status]||'판단 보류','출처':r.source_url||k.source_url,
    '자료상태':k.stale===true?'갱신 확인 필요':k.stale===false?'유효한 자료':'미확인',
    'KOLAS 동일성':identityStatus[k.identity_status],'KOLAS 인정번호':r.accreditation_no,
    'KOLAS 인정분야':r.accreditation_scope,'KOLAS 유효 시작일':r.valid_from,
    'KOLAS 유효 종료일':r.valid_to,'KOLAS 갱신일':k.collected_at});
}}
byId('progress').textContent='조회 완료: '+nums.length+'개 업체';}finally{byId('run').disabled=false;byId('export').disabled=!rows.length;}};
byId('export').onclick=async()=>{try{const res=await fetch('/dashboard-export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify([cols,...rows])});if(!res.ok)throw Error('HTTP '+res.status);const url=URL.createObjectURL(await res.blob());const a=document.createElement('a');a.href=url;a.download='RND-results.xlsx';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){byId('progress').textContent='Excel 다운로드 실패: '+e;}};
</script></body></html>""", headers={"Cache-Control": "no-store"})


@mcp.custom_route("/dashboard-export", methods=["POST"])
async def dashboard_export(request: Request):
    import io
    import json
    import zipfile
    from xml.sax.saxutils import escape
    from starlette.responses import Response
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1000000:
            return JSONResponse({"error": "export too large"}, status_code=413)
    try:
        rows = json.loads(body)
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2001 or any(not isinstance(r, list) or len(r) not in (16, 26, 32) for r in rows):
            raise ValueError("invalid rows")
        if any(len(r) != len(rows[0]) for r in rows):
            raise ValueError("inconsistent row width")
        if any(v is not None and not isinstance(v, (str, int, float)) for r in rows for v in r):
            raise ValueError("invalid cell")
    except (ValueError, TypeError):
        return JSONResponse({"error": "invalid export"}, status_code=400)
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    def safe(v):
        s = "" if v is None else str(v)
        return escape("".join(c for c in s[:32767] if c in "\\t\\n\\r" or 32 <= ord(c) <= 55295 or 57344 <= ord(c) <= 65533 or 65536 <= ord(c) <= 1114111))
    def column_name(index):
        name = ""
        while index:
            index, digit = divmod(index - 1, 26)
            name = chr(65 + digit) + name
        return name

    sheet = '<worksheet xmlns="'+ns+'"><sheetData>'+''.join('<row r="'+str(i)+'">'+''.join('<c r="'+column_name(j+1)+str(i)+'" t="inlineStr"><is><t xml:space="preserve">'+safe(v)+'</t></is></c>' for j,v in enumerate(row))+'</row>' for i,row in enumerate(rows,1))+'</sheetData></worksheet>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        z.writestr("_rels/.rels", '<Relationships xmlns="'+pkg+'"><Relationship Id="rId1" Type="'+rel+'/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", '<workbook xmlns="'+ns+'" xmlns:r="'+rel+'"><sheets><sheet name="RND" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="'+pkg+'"><Relationship Id="rId1" Type="'+rel+'/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": 'attachment; filename="RND-results.xlsx"', "Cache-Control": "no-store"})



import threading
import time

_RNDIA_LOCK = threading.Lock()
_RNDIA_CACHE = None
_RNDIA_LAST_ATTEMPT = 0.0
_RNDIA_LAST_ERROR = None
_RNDIA_TTL = 7 * 86400


def _rndia_fetch_sync(previous=None):
    import csv
    import io
    import re
    import requests
    from bs4 import BeautifulSoup
    from urllib.parse import quote, unquote
    base = "https://www.rndia.or.kr"
    page = base + "/info/publicData/list.do"
    result = {"status": "error", "source": page, "stage": "list", "columns": [], "row_count": None, "business_number_columns": []}
    try:
        with requests.Session() as s:
            s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": page})
            response = s.get(page, timeout=20)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            candidates = []
            for a in soup.select("a.btn_data_down[onclick]"):
                m = re.search(r"fn_popup\(['\"](\d+)['\"]\)", a.get("onclick", ""))
                if m:
                    candidates.append(m.group(1))
            result["candidate_ids"] = list(dict.fromkeys(candidates))[:30]
            result["stage"] = "detail"
            # Inspect listed attachments; select newest dated matching CSV, not highest ID alone.
            files = []
            for idx in result["candidate_ids"][:10]:
                d = s.post(base+"/info/publicData/detail_ajax.do", data={"idxno":idx}, headers={"X-Requested-With":"XMLHttpRequest","Origin":base}, timeout=15)
                d.raise_for_status()
                raw = unquote(unquote(d.text))
                try:
                    obj = d.json()
                    import json
                    raw = unquote(unquote(json.dumps(obj, ensure_ascii=False)))
                except ValueError:
                    pass
                for name in re.findall(r"\d{6,8}_[^\x22\x27<>\\\r\n]{1,180}?\.csv", raw, re.I):
                    if "전문연구사업자" in name and "신고기업" in name:
                        files.append((name.split("_",1)[0], idx, name))
            if not files:
                result["selection"] = "known_attachment_fallback_not_latest_verified"
                files = [("261103","1684","261103_전문연구사업자 신고기업 현황.csv")]
            else:
                result["selection"] = "newest_dated_attachment_among_inspected_list_entries"
            date, idx, name = max(files)
            result.update({"attachment":name,"idxno":idx,"filename_date":date,"stage":"download"})
            if previous:
                old = previous["metadata"]
                if result["selection"].startswith("known_attachment"):
                    raise ValueError("latest attachment discovery failed; retaining prior data")
                if date < old["filename_date"]:
                    raise ValueError("older attachment discovered; retaining prior data")
                if (idx, name) == (old["idxno"], old["attachment"]):
                    return {"status":"unchanged"}
            with s.post(base+"/board/download.do", data={"attach":quote(name,safe=""),"idxno":idx,"section":"13"}, headers={"Origin":base}, timeout=40, stream=True) as d:
                d.raise_for_status()
                result["http_status"] = d.status_code
                result["content_type"] = d.headers.get("Content-Type","")
                data = bytearray()
                for chunk in d.iter_content(65536):
                    data.extend(chunk)
                    if len(data)>10000000:
                        raise ValueError("download exceeds 10 MB")
            result["bytes"] = len(data)
            result["stage"] = "csv"
            for enc in ("utf-8-sig","cp949","euc-kr"):
                try:
                    decoded = data.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                raise ValueError("unknown CSV encoding")
            if decoded.lstrip().startswith("<") or "\x00" in decoded:
                raise ValueError("not CSV")
            reader = csv.reader(io.StringIO(decoded))
            cols = [x.strip() for x in next(reader)]
            if len(cols)<2 or not any("기업" in x or "업체" in x or "상호" in x or "신고" in x for x in cols):
                raise ValueError("unrecognized CSV header")
            count = 0
            records = []
            for row in reader:
                if any(x.strip() for x in row):
                    if len(row)!=len(cols):
                        raise ValueError("CSV row width mismatch")
                    count += 1
                    records.append(row)
            if not count:
                raise ValueError("empty CSV")
            result.update({"status":"confirmed","stage":"complete","encoding":enc,"columns":cols,"row_count":count,"business_number_columns":[x for x in cols if "사업자번호" in re.sub(r"\s","",x) or "사업자등록번호" in re.sub(r"\s","",x)]})
        return {"status":"confirmed","metadata":result,"records":records}
    except Exception as exc:
        result["error"] = type(exc).__name__ + ": " + str(exc)[:300]
    return result


def _rndia_db(action, snapshot=None, checked=0, error=None):
    url = os.getenv("RNDIA_DATABASE_URL")
    if not url:
        return None
    try:
        import psycopg
        from psycopg.types.json import Jsonb
        with psycopg.connect(url, connect_timeout=10, options="-c statement_timeout=10000") as conn:
            with conn.cursor() as cur:
                if action == "load":
                    cur.execute("SELECT snapshot,last_checked,refresh_error FROM rndia_cache WHERE cache_key=%s", ("current",))
                    row = cur.fetchone()
                    if row:
                        logger.info("RNDIA DB restore: rows=%s", len(row[0]["records"]))
                    return row
                cols = snapshot["metadata"]["columns"]
                keep = [i for i,c in enumerate(cols) if c in {"구분","사업자등록번호","업체명","신고업종1","신고업종2","신고번호","승인일자","만료일자"}]
                clean = {"status":"confirmed","metadata":dict(snapshot["metadata"]),"records":[[r[i] for i in keep] for r in snapshot["records"]],"downloaded_at":snapshot["downloaded_at"]}
                clean["metadata"]["columns"] = [cols[i] for i in keep]
                cur.execute("INSERT INTO rndia_cache(cache_key,snapshot,last_checked,refresh_error) VALUES (%s,%s,%s,%s) ON CONFLICT(cache_key) DO UPDATE SET snapshot=EXCLUDED.snapshot,last_checked=EXCLUDED.last_checked,refresh_error=EXCLUDED.refresh_error,updated_at=now() WHERE rndia_cache.last_checked <= EXCLUDED.last_checked", ("current",Jsonb(clean),checked,Jsonb(error) if error else None))
        logger.info("RNDIA DB saved: rows=%s", len(clean["records"]))
        return True
    except Exception as exc:
        message = str(exc).lower()
        categories = {"dns": ("could not translate host", "name or service not known", "temporary failure in name resolution"), "authentication": ("password authentication failed", "authentication failed"), "network": ("timeout", "timed out", "network is unreachable", "connection refused"), "tls": ("ssl", "tls", "certificate"), "startup_options": ("unsupported startup parameter", "unsupported option", "invalid startup"), "database": ("database", "does not exist")}
        category = next((k for k, patterns in categories.items() if any(p in message for p in patterns)), "other")
        logger.warning("RNDIA DB %s failed: %s category=%s sqlstate=%s", action, type(exc).__name__, category, getattr(exc, "sqlstate", None))
        return None


_RNDIA_DB_OK = False

def _rndia_diagnostic_sync():
    global _RNDIA_CACHE, _RNDIA_LAST_ATTEMPT, _RNDIA_LAST_ERROR, _RNDIA_DB_OK
    with _RNDIA_LOCK:
        if not _RNDIA_LAST_ATTEMPT:
            stored = _rndia_db('load')
            if stored:
                _RNDIA_CACHE, _RNDIA_LAST_ATTEMPT, _RNDIA_LAST_ERROR = stored
                _RNDIA_DB_OK = True
        now = time.time()
        # Failed refreshes retry after one hour, successful checks after seven days.
        interval = 3600 if _RNDIA_LAST_ERROR else _RNDIA_TTL
        if not _RNDIA_LAST_ATTEMPT or now - _RNDIA_LAST_ATTEMPT >= interval:
            fresh = _rndia_fetch_sync(_RNDIA_CACHE)
            _RNDIA_LAST_ATTEMPT = time.time()
            if fresh["status"] == "confirmed":
                _RNDIA_CACHE = fresh
                _RNDIA_CACHE["downloaded_at"] = _RNDIA_LAST_ATTEMPT
                _RNDIA_LAST_ERROR = None
            elif fresh["status"] == "unchanged":
                _RNDIA_LAST_ERROR = None
            else:
                _RNDIA_LAST_ERROR = fresh
            if _RNDIA_CACHE:
                _RNDIA_DB_OK = bool(_rndia_db('save', _RNDIA_CACHE, _RNDIA_LAST_ATTEMPT, _RNDIA_LAST_ERROR))
        result = dict(_RNDIA_CACHE["metadata"]) if _RNDIA_CACHE else dict(_RNDIA_LAST_ERROR or {"status":"error"})
        result.update({"refresh_interval_days":7,"storage":"neon_postgres" if _RNDIA_DB_OK else "process_memory","last_checked_epoch":_RNDIA_LAST_ATTEMPT,"next_check_epoch":_RNDIA_LAST_ATTEMPT+(3600 if _RNDIA_LAST_ERROR else _RNDIA_TTL),"downloaded_epoch":_RNDIA_CACHE["downloaded_at"] if _RNDIA_CACHE else None,"refresh_failed":bool(_RNDIA_LAST_ERROR),"refresh_error":_RNDIA_LAST_ERROR,"stale":bool(_RNDIA_LAST_ERROR) or result.get("selection","").startswith("known_attachment")})
        return result


@mcp.custom_route("/rndia-diagnostic", methods=["GET"])
async def rndia_diagnostic(_: Request) -> JSONResponse:
    return JSONResponse(await run_in_threadpool(_rndia_diagnostic_sync), headers={"Cache-Control":"no-store"})



def _rndia_number(value):
    import re
    n = re.sub(r"[\s-]", "", str(value))
    return n if re.fullmatch(r"[0-9]{10}", n) else None


def _rndia_date(value):
    from datetime import date, datetime
    for fmt in ("%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            pass
    return None


def _rndia_match_snapshot(snapshot, number, day):
    cols = snapshot["metadata"]["columns"]
    required = {"사업자등록번호", "업체명", "승인일자", "만료일자"}
    if not required.issubset(cols) or len(set(cols)) != len(cols):
        return {"status":"schema_error","records":[]}
    records = []
    invalid = 0
    for row in snapshot["records"]:
        item = dict(zip(cols, row))
        n = _rndia_number(item["사업자등록번호"])
        if n is None:
            invalid += 1
        if n != number:
            continue
        start, end = _rndia_date(item["승인일자"]), _rndia_date(item["만료일자"])
        period = "unknown" if not start or not end or start > end else "within_period" if start <= day <= end else "outside_period"
        records.append({"company_name":item["업체명"],"registration_type":item.get("구분"),"industry_1":item.get("신고업종1"),"industry_2":item.get("신고업종2"),"registration_number":item.get("신고번호"),"approval_date":item["승인일자"],"expiry_date":item["만료일자"],"period_status":period})
    return {"status":"matched" if records else "no_match_in_snapshot","records":records,"invalid_number_rows":invalid}


def _search_rndia_sync(business_number, transaction_date=None):
    from datetime import datetime, timedelta, timezone
    number = _rndia_number(business_number)
    day = _rndia_date(transaction_date) if transaction_date is not None else datetime.now(timezone(timedelta(hours=9))).date()
    if not number or not day:
        return {"status":"invalid_input","records":[]}
    meta = _rndia_diagnostic_sync()
    with _RNDIA_LOCK:
        snapshot = _RNDIA_CACHE
        result = _rndia_match_snapshot(snapshot, number, day) if snapshot else {"status":"source_unavailable","records":[]}
    result.update({"business_number":number,"transaction_date":day.isoformat(),"source":meta.get("source"),"attachment":meta.get("attachment"),"stale":meta.get("stale"),"source_error":meta.get("refresh_error"),"snapshot_date":meta.get("filename_date"),"tax_eligibility":"requires_separate_review"})
    return result


@mcp.tool()
async def search_rndia(business_number: str, transaction_date: str | None = None) -> dict:
    """Match RNDIA snapshot by business number; date interval is evidence, not tax eligibility."""
    return await run_in_threadpool(_search_rndia_sync, business_number, transaction_date)


@mcp.custom_route("/search-rndia/{business_number}", methods=["GET"])
async def search_rndia_http(request: Request) -> JSONResponse:
    return JSONResponse(await search_rndia(request.path_params["business_number"], request.query_params.get("transaction_date")), headers={"Cache-Control":"no-store"})


def _search_kolas_sync(business_number, transaction_date=None, names=()):
    from datetime import datetime, timedelta, timezone

    number = _rndia_number(business_number)
    day = _rndia_date(transaction_date) if transaction_date is not None else datetime.now(timezone(timedelta(hours=9))).date()
    if not number or not day:
        return {"source_status": "invalid_input", "identity_status": "insufficient_data",
                "identity_verified": False, "records": [], "source_url": kolas.SOURCE_URL,
                "tax_eligibility": "requires_separate_review"}
    return kolas.lookup(number, day, names)


@mcp.tool()
async def search_kolas(business_number: str, transaction_date: str | None = None,
                       institution_name: str | None = None) -> dict:
    """Check the official KOLAS snapshot. A name match is a candidate only."""
    return await run_in_threadpool(_search_kolas_sync, business_number, transaction_date, (institution_name,))


@mcp.custom_route("/search-kolas/{business_number}", methods=["GET"])
async def search_kolas_http(request: Request) -> JSONResponse:
    result = await search_kolas(request.path_params["business_number"],
                                request.query_params.get("transaction_date"),
                                request.query_params.get("institution_name"))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@mcp.tool()
async def search_rnd_institutions(business_number: str, transaction_date: str | None = None) -> dict:
    """Return separate KOITA, RNDIA and KOLAS evidence for tax review."""
    import asyncio

    koita, rndia = await asyncio.gather(search_rnd_lab(business_number), search_rndia(business_number, transaction_date))
    number = _rndia_number(business_number)
    names = []
    if number and koita.get("business_number") == number and koita.get("status") == "confirmed":
        records = koita.get("records") or []
        if koita.get("total_count") == len(records):
            names.extend(record.get("company_name") for record in records)
    if number and rndia.get("business_number") == number and rndia.get("status") == "matched":
        names.extend(record.get("company_name") for record in rndia.get("records", []))
    kolas_result = await run_in_threadpool(_search_kolas_sync, business_number, transaction_date, names)
    return {"business_registration_no": number, "koita": koita, "rndia": rndia,
            "kolas": kolas_result, "tax_eligibility": "requires_separate_review"}


@mcp.custom_route("/search-rnd-institutions/{business_number}", methods=["GET"])
async def search_rnd_institutions_http(request: Request) -> JSONResponse:
    return JSONResponse(await search_rnd_institutions(request.path_params["business_number"], request.query_params.get("transaction_date")), headers={"Cache-Control":"no-store"})


def _rndia_startup_probe():
    import json
    try:
        first = _rndia_diagnostic_sync()
        second = _rndia_diagnostic_sync()
        if _RNDIA_CACHE:
            from datetime import date
            cols = _RNDIA_CACHE["metadata"]["columns"]
            if "사업자등록번호" in cols:
                pos = cols.index("사업자등록번호")
                nums = [_rndia_number(row[pos]) for row in _RNDIA_CACHE["records"]]
                valid = [n for n in nums if n]
                sample = _rndia_match_snapshot(_RNDIA_CACHE, valid[0], date.today()) if valid else {}
                logger.info("RNDIA match probe: valid_rows=%s invalid_rows=%s unique_numbers=%s sample_match=%s", len(valid), len(nums)-len(valid), len(set(valid)), sample.get("status"))
        keys = ("status", "stage", "attachment", "columns", "row_count", "business_number_columns", "downloaded_epoch", "last_checked_epoch", "next_check_epoch", "refresh_failed", "stale", "error")
        logger.info("RNDIA startup diagnostic: %s", json.dumps({k:first.get(k) for k in keys}, ensure_ascii=False))
        logger.info("RNDIA cache probe: %s", json.dumps({"data_available":first.get("status")=="confirmed", "same_check":first.get("last_checked_epoch")==second.get("last_checked_epoch"), "same_download":first.get("downloaded_epoch")==second.get("downloaded_epoch")}))
    except Exception:
        logger.exception("RNDIA startup probe failed")


@mcp.custom_route("/rndia-diagnostic-html", methods=["GET"])
async def rndia_diagnostic_html(_: Request) -> HTMLResponse:
    import json
    from html import escape
    result = await run_in_threadpool(_rndia_diagnostic_sync)
    return HTMLResponse("<!doctype html><html lang='ko'><meta charset='utf-8'><title>RNDIA diagnostic</title><h1>RNDIA diagnostic</h1><pre>"+escape(json.dumps(result, ensure_ascii=False, indent=2))+"</pre></html>", headers={"Cache-Control":"no-store"})


def _kolas_probe_sync():
    import re
    import requests
    from bs4 import BeautifulSoup
    url = "https://www.knab.go.kr/usr/inf/srh/InfoTestInsttSearchList.do"
    result = {"source":url,"status":"source_unavailable","records":[],"identity_verified":False}
    try:
        response = requests.get(url, headers={"User-Agent":"Mozilla/5.0"}, timeout=20)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        count = re.search(r"검색결과\s*:\s*([\d,]+)\s*건", soup.get_text(" ", strip=True))
        result["reported_count"] = int(count.group(1).replace(",","")) if count else None
        for tr in soup.select("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td", recursive=False)]
            if len(cells)>=4 and re.fullmatch(r"KT\d+", cells[0]):
                result["records"].append({"accreditation_number":cells[0],"organization_name":cells[1],"period":cells[2],"region":cells[3]})
        result["status"] = "partial_source_verified" if result["records"] and count else "schema_unverified"
        result["complete"] = False
        result["forms"] = [{"method":f.get("method","get"),"fields":[i.get("name") for i in f.select("input[name],select[name]") if i.get("type")!="password"]} for f in soup.select("form")]
        if result["status"] == "partial_source_verified":
            form = next((f for f in soup.select("form") if f.select_one('[name="pageNo"]')), None)
            if form:
                fields = {i["name"]:i.get("value","") for i in form.select('input[type="hidden"][name]')}
                fields.update({"pageNo":"2","xlsDownloadYn":"N"})
                second = requests.post(url, data=fields, headers={"User-Agent":"Mozilla/5.0","Referer":url}, cookies=response.cookies, timeout=20)
                second.raise_for_status()
                page = BeautifulSoup(second.content,"html.parser")
                ids = []
                for tr in page.select("tr"):
                    cells = [td.get_text(" ",strip=True) for td in tr.find_all("td",recursive=False)]
                    if cells and re.fullmatch(r"KT\d+",cells[0]):
                        ids.append(cells[0])
                first_ids = {r["accreditation_number"] for r in result["records"]}
                result["pagination_probe"] = {"page":2,"http_status":second.status_code,"table_rows":len(page.select("tr")),"parsed_rows":len(ids),"overlap":len(first_ids.intersection(ids)),"distinct":bool(ids) and not first_ids.intersection(ids)}
        result["tax_eligibility"] = "requires_separate_review"
    except Exception as exc:
        result["error_type"] = type(exc).__name__
    return result


@mcp.custom_route("/kolas-diagnostic", methods=["GET"])
async def kolas_diagnostic(_: Request) -> JSONResponse:
    return JSONResponse(await run_in_threadpool(_kolas_probe_sync), headers={"Cache-Control":"no-store"})


@mcp.custom_route("/kolas-snapshot", methods=["GET"])
async def kolas_snapshot(_: Request) -> JSONResponse:
    return JSONResponse(await run_in_threadpool(kolas.snapshot_status), headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    threading.Thread(target=kolas.refresh_forever, name="kolas-refresh", daemon=True).start()
    threading.Thread(target=_rndia_startup_probe, name="rndia-startup-probe", daemon=True).start()
    mcp.run(transport="streamable-http")
