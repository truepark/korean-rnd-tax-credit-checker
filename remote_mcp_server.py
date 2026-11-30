from __future__ import annotations

import os
import logging
from starlette.concurrency import run_in_threadpool

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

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


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
