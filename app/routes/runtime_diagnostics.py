"""Local-only browsing of fixed, bounded, payload-free runtime evidence."""
import json
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.local_mcp.security import local_request_error


from app.infra.runtime_log_reader import MAX_RECORDS, read_files, read_log, records as parse_records
from app.infra import runtime_incidents

HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def build_runtime_diagnostics_router(*, directory, port):
    router = APIRouter(prefix="/api/app/diagnostics")
    directory = Path(directory)

    def guard(request):
        if local_request_error(request.scope, port):
            return JSONResponse({"error": "이 컴퓨터의 LTM에서만 오류 기록을 볼 수 있습니다."},
                                status_code=403, headers=HEADERS)

    @router.get("")
    def browse(request: Request, view: str = "all", at: str | None = None, download: bool = False):
        denied = guard(request)
        if denied is not None:
            return denied
        if view == "incidents":
            try:
                state = runtime_incidents.view(directory, at)
            except ValueError as error:
                return JSONResponse({"error": str(error)}, status_code=400, headers=HEADERS)
            if download:
                stamp = runtime_incidents.instant(state["window"]["at"]).strftime("%Y%m%d-%H%M%S") if state["window"] else "recent"
                return Response(json.dumps(state, ensure_ascii=False, indent=2), media_type="application/octet-stream",
                    headers={**HEADERS, "Content-Disposition": f'attachment; filename="ltm-incident-{stamp}.json"'})
            return JSONResponse(state, headers=HEADERS)
        files, recent, truncated = [], [], False
        for metadata, limited, rows in read_files(directory):
            files.append(metadata)
            available = list(rows)
            recent.extend(available[-MAX_RECORDS:])
            truncated |= limited or len(available) > MAX_RECORDS
        recent.sort(key=lambda row: row.get("at", ""), reverse=True)
        return JSONResponse({"files": sorted(files, key=lambda row: row["modifiedAt"], reverse=True),
                             "records": recent[:MAX_RECORDS],
                             "truncated": truncated or len(recent) > MAX_RECORDS}, headers=HEADERS)

    @router.get("/{name}/download")
    def download(request: Request, name: str):
        denied = guard(request)
        if denied is not None:
            return denied
        try:
            text, metadata, truncated = read_log(directory, name)
        except (OSError, ValueError):
            return JSONResponse({"error": "오류 기록 파일을 찾을 수 없습니다. 목록을 새로고침하세요."},
                                status_code=404, headers=HEADERS)
        available = list(parse_records(text, name, metadata["modifiedAt"]))
        records = available[-MAX_RECORDS:]
        output = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        # Sanitized JSONL remains safe to inspect, even when the source was a native dump.
        return Response(output, media_type="application/octet-stream", headers={**HEADERS,
            "Content-Disposition": f'attachment; filename="{name}.sanitized.jsonl"',
            "X-LTM-Truncated": "true" if truncated or len(available) > MAX_RECORDS else "false"})

    return router
