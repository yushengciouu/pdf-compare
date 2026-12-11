import json
import logging
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response

from app.core.config import Settings, get_settings
from app.models.schemas import (
    AnalyzeResponse,
    CompareCreateResponse,
    CompareMode,
    ComparePageResponse,
    CompareStatusResponse,
    TextCompareResponse,
)
from app.services.storage import (
    cleanup_expired_jobs,
    delete_job_root,
    load_meta,
    new_job,
    save_meta,
)
from app.services.llm_analyze import build_analyze_report
from app.services.prefilter import Thresholds
from app.services.html_report import generate_html_report, save_html_report
from app.services.render import get_page_count
from app.services.text_compare import generate_text_diff_html_report, run_pure_text_compare
from app.workers.tasks import run_compare_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/compare", tags=["compare"])


def _job_root(settings: Settings, job_id: str) -> Path:
    return settings.jobs_root / job_id


async def _save_upload(upload: UploadFile, out_path: Path, max_bytes: int) -> None:
    size = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(status_code=413, detail="PDF 檔案超過大小限制")
            f.write(chunk)
    await upload.close()


def _validate_pdf(upload: UploadFile) -> None:
    if not upload.filename or not upload.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="只接受 PDF 檔案")


@router.post("", response_model=CompareCreateResponse, include_in_schema=False)
async def create_compare_job(
    before: Annotated[UploadFile, File(...)],
    after: Annotated[UploadFile, File(...)],
    background_tasks: BackgroundTasks,
    mode: Annotated[CompareMode, Form()] = "smart",
    settings: Settings = Depends(get_settings),
) -> CompareCreateResponse:
    _validate_pdf(before)
    _validate_pdf(after)

    job_id, job_root, _meta = new_job(settings, mode)
    max_bytes = settings.max_pdf_mb * 1024 * 1024

    await _save_upload(before, job_root / "input" / "before.pdf", max_bytes)
    await _save_upload(after, job_root / "input" / "after.pdf", max_bytes)

    background_tasks.add_task(run_compare_job, job_id, mode)
    return CompareCreateResponse(job_id=job_id, status="queued", mode=mode)


async def _execute_llm_analyze(
    before: UploadFile,
    after: UploadFile,
    image_threshold: float,
    text_threshold: float,
    min_candidates: int,
    neighbor_window: int,
    model: str,
    settings: Settings,
) -> dict:
    """執行 PDF 驗證、預篩、多模態 LLM 分析並產生離線 HTML 報告。"""
    _validate_pdf(before)
    _validate_pdf(after)

    selected_model = model.strip() if model else settings.llm_model
    if not selected_model:
        raise HTTPException(status_code=400, detail="未選擇 LLM 模型")
    settings = settings.model_copy(update={"llm_model": selected_model})

    temp_dir = Path(tempfile.mkdtemp(prefix="pdf-llm-analyze-upload-"))
    try:
        max_bytes = settings.max_pdf_mb * 1024 * 1024
        before_path = temp_dir / "before.pdf"
        after_path = temp_dir / "after.pdf"
        await _save_upload(before, before_path, max_bytes)
        await _save_upload(after, after_path, max_bytes)

        if get_page_count(before_path) > settings.max_pages or get_page_count(after_path) > settings.max_pages:
            raise HTTPException(
                status_code=413,
                detail=f"PDF 頁數超過限制（單檔上限 {settings.max_pages} 頁）",
            )

        thresholds = Thresholds(
            image=max(0.0, min(1.0, image_threshold)),
            text=max(0.0, min(1.0, text_threshold)),
            min_candidates=max(1, min(1000, int(min_candidates))),
            neighbor_window=max(0, min(5, int(neighbor_window))),
        )

        result = build_analyze_report(before_path, after_path, settings, thresholds)

        # 產生獨立 HTML 分析報告並自動存入 log/ 資料夾
        try:
            report_html = generate_html_report(
                before_filename=before.filename or "before.pdf",
                after_filename=after.filename or "after.pdf",
                report_data=result,
                model_name=selected_model,
                settings=settings,
            )
            report_filename, _ = save_html_report(settings, report_html)
            result["report_html"] = report_html
            result["report_filename"] = report_filename
        except Exception as e:
            logger.error("Failed to generate or save HTML report: %s", e)

        return result
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@router.post(
    "/analyze",
    response_model=AnalyzeResponse,
    summary="圖文多模態 PDF 差異比對",
)
async def run_llm_analyze(
    before: Annotated[
        UploadFile,
        File(description="舊版 PDF 檔案（比較基準，建議依檔名版本號或日期較舊者填入）"),
    ],
    after: Annotated[
        UploadFile,
        File(description="新版 PDF 檔案（變更後版本，建議依檔名版本號或日期較新者填入）"),
    ],
    image_threshold: Annotated[float, Form(description="影像差異預篩門檻（0~1）")] = 0.005,
    text_threshold: Annotated[float, Form(description="文字差異預篩門檻（0~1）")] = 0.05,
    min_candidates: Annotated[int, Form(description="最少送入模型分析的候選頁數")] = 6,
    neighbor_window: Annotated[int, Form(description="新增/刪除頁前後納入檢查的鄰近頁數")] = 1,
    model: Annotated[str, Form(description="指定 LLM 模型名稱（留空使用伺服器預設）")] = "",
    settings: Settings = Depends(get_settings),
) -> AnalyzeResponse:
    """
    圖文多模態 PDF 版本差異比對端點。

    流程：
    1. 接收舊版（`before`）與新版（`after`）兩份 PDF（單檔上限 50 MB / 200 頁）
    2. 執行智慧頁面配對與候選頁預篩（含正文數值變動偵測）
    3. 將差異候選頁（截圖 + 文字 diff）送入視覺多模態 LLM 進行實質內容分析
    4. 產生 150 DPI WebP 預覽圖、Word-Level Diff 差異標記框與完整離線互動式 HTML 報告（`report_html`）

    建議呼叫端 HTTP Client `timeout` 至少設定為 180~300 秒。
    """
    result = await _execute_llm_analyze(
        before=before,
        after=after,
        image_threshold=image_threshold,
        text_threshold=text_threshold,
        min_candidates=min_candidates,
        neighbor_window=neighbor_window,
        model=model,
        settings=settings,
    )
    return AnalyzeResponse.model_validate(result)


@router.post(
    "/analyze/html",
    response_class=Response,
    summary="圖文多模態 PDF 差異比對（直接回傳 HTML 報告檔案）",
    responses={
        200: {
            "content": {"text/html": {}},
            "description": "完整可離線開啟的互動式 HTML 差異報告檔案",
        }
    },
)
async def run_llm_analyze_html(
    before: Annotated[
        UploadFile,
        File(description="舊版 PDF 檔案（比較基準，建議依檔名版本號或日期較舊者填入）"),
    ],
    after: Annotated[
        UploadFile,
        File(description="新版 PDF 檔案（變更後版本，建議依檔名版本號或日期較新者填入）"),
    ],
    image_threshold: Annotated[float, Form(description="影像差異預篩門檻（0~1）")] = 0.005,
    text_threshold: Annotated[float, Form(description="文字差異預篩門檻（0~1）")] = 0.05,
    min_candidates: Annotated[int, Form(description="最少送入模型分析的候選頁數")] = 6,
    neighbor_window: Annotated[int, Form(description="新增/刪除頁前後納入檢查的鄰近頁數")] = 1,
    model: Annotated[str, Form(description="指定 LLM 模型名稱（留空使用伺服器預設）")] = "",
    settings: Settings = Depends(get_settings),
) -> Response:
    """
    與 `POST /api/compare/analyze` 使用相同的比對流程與參數，
    但直接回傳可離線開啟的 `.html` 報告檔案（`Content-Type: text/html; charset=utf-8`）。
    """
    result = await _execute_llm_analyze(
        before=before,
        after=after,
        image_threshold=image_threshold,
        text_threshold=text_threshold,
        min_candidates=min_candidates,
        neighbor_window=neighbor_window,
        model=model,
        settings=settings,
    )
    if not result.get("report_html"):
        raise HTTPException(status_code=500, detail="HTML 報告產生失敗")
    filename = result.get("report_filename") or "pdf_compare_report.html"
    return Response(
        content=result["report_html"],
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/text-analyze", response_model=TextCompareResponse, include_in_schema=False)
async def run_pure_text_analyze(
    before: Annotated[UploadFile, File(...)],
    after: Annotated[UploadFile, File(...)],
    model: Annotated[str | None, Form()] = None,
    settings: Settings = Depends(get_settings),
) -> TextCompareResponse:
    """
    純文字極速比對與 LLM 總結端點。
    1. 逐頁提取結構化段落，不受跨頁排版位移影響
    2. 執行連續段落 diff，精確抓出新增/刪除/修改
    3. 呼叫輕量純文字 LLM 產出整體摘要與重點修訂要點
    4. 產生獨立 HTML 報告並儲存至 log/ 資料夾
    """
    _validate_pdf(before)
    _validate_pdf(after)

    selected_model = model.strip() if model else settings.llm_model
    if not selected_model:
        raise HTTPException(status_code=400, detail="未選擇 LLM 模型")
    settings = settings.model_copy(update={"llm_model": selected_model})

    temp_dir = Path(tempfile.mkdtemp(prefix="pdf-text-analyze-upload-"))
    try:
        max_bytes = settings.max_pdf_mb * 1024 * 1024
        before_path = temp_dir / "before.pdf"
        after_path = temp_dir / "after.pdf"
        await _save_upload(before, before_path, max_bytes)
        await _save_upload(after, after_path, max_bytes)

        if get_page_count(before_path) > settings.max_pages or get_page_count(after_path) > settings.max_pages:
            raise HTTPException(
                status_code=413,
                detail=f"PDF 頁數超過限制（單檔上限 {settings.max_pages} 頁）",
            )

        result = run_pure_text_compare(before_path, after_path, settings)
        result["before_filename"] = before.filename or "before.pdf"
        result["after_filename"] = after.filename or "after.pdf"

        # 產生獨立 HTML 分析報告並自動存入 log/ 資料夾
        try:
            report_html = generate_text_diff_html_report(
                before_filename=result["before_filename"],
                after_filename=result["after_filename"],
                report_data=result,
                model_name=selected_model,
            )
            report_filename, _ = save_html_report(settings, report_html)
            result["report_html"] = report_html
            result["report_filename"] = report_filename
        except Exception as e:
            logger.error("Failed to generate or save text HTML report: %s", e)

        return TextCompareResponse.model_validate(result)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



@router.get("/render/{render_id}/{side}/{page_no}", include_in_schema=False)
def get_analyze_preview_image(
    render_id: str,
    side: str,
    page_no: int,
    settings: Settings = Depends(get_settings),
):
    """提供 LLM 分析高解析度（150 DPI）預覽頁面 PNG，支援瀏覽器快取與懶載入。"""
    if (
        not render_id.startswith("analyze-")
        or "/" in render_id
        or "\\" in render_id
        or ".." in render_id
    ):
        raise HTTPException(status_code=400, detail="無效的 render_id")
    if side not in ("before", "after"):
        raise HTTPException(status_code=400, detail="無效的側別參數")
    if page_no < 1:
        raise HTTPException(status_code=400, detail="無效的頁碼")

    side_dir = settings.jobs_root / render_id / "render" / side
    webp_path = side_dir / f"{page_no:04d}.webp"
    if webp_path.exists():
        return FileResponse(
            webp_path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    png_path = side_dir / f"{page_no:04d}.png"
    if png_path.exists():
        return FileResponse(
            png_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    raise HTTPException(status_code=404, detail="找不到預覽圖片")


@router.get("/{job_id}", response_model=CompareStatusResponse, include_in_schema=False)
def get_compare_job(
    job_id: str, settings: Settings = Depends(get_settings)
) -> CompareStatusResponse:
    meta = load_meta(settings, job_id)
    if not meta:
        raise HTTPException(status_code=404, detail="找不到任務")

    return CompareStatusResponse(
        job_id=meta["job_id"],
        status=meta["status"],
        progress=meta.get("progress", {"current": 0, "total": 0}),
        mode=meta["mode"],
        stats=meta.get("stats", {}),
        created_at=datetime.fromisoformat(meta["created_at"]),
        expires_at=datetime.fromisoformat(meta["expires_at"]),
        message=meta.get("message"),
    )


@router.get("/{job_id}/pages/{page_no}", response_model=ComparePageResponse, include_in_schema=False)
def get_compare_page(
    job_id: str, page_no: int, settings: Settings = Depends(get_settings)
) -> ComparePageResponse:
    job_root = _job_root(settings, job_id)
    if not job_root.exists():
        raise HTTPException(status_code=404, detail="找不到任務")

    page_map_path = job_root / "page_map.json"
    if not page_map_path.exists():
        raise HTTPException(status_code=400, detail="任務尚未產生頁面映射")

    with page_map_path.open("r", encoding="utf-8") as f:
        page_map = json.load(f)

    if page_no < 1 or page_no > len(page_map):
        raise HTTPException(status_code=404, detail="頁碼不存在")

    slot = page_map[page_no - 1]
    before_page = slot.get("before_page")
    after_page = slot.get("after_page")

    before_image = None
    after_image = None
    if before_page is not None:
        before_image = f"/static/jobs/{job_id}/render/before/{int(before_page):04d}.png"
    if after_page is not None:
        after_image = f"/static/jobs/{job_id}/render/after/{int(after_page):04d}.png"

    mask_path = job_root / "diff" / "mask" / f"{page_no:04d}.png"
    mask_removed_path = job_root / "diff" / "mask" / f"{page_no:04d}.removed.png"
    mask_added_path = job_root / "diff" / "mask" / f"{page_no:04d}.added.png"
    boxes_path = job_root / "diff" / "boxes" / f"{page_no:04d}.json"
    mask_image = (
        f"/static/jobs/{job_id}/diff/mask/{page_no:04d}.png"
        if mask_path.exists()
        else None
    )
    mask_removed_image = (
        f"/static/jobs/{job_id}/diff/mask/{page_no:04d}.removed.png"
        if mask_removed_path.exists()
        else None
    )
    mask_added_image = (
        f"/static/jobs/{job_id}/diff/mask/{page_no:04d}.added.png"
        if mask_added_path.exists()
        else None
    )

    boxes = []
    if boxes_path.exists():
        with boxes_path.open("r", encoding="utf-8") as f:
            boxes = json.load(f)

    width = slot.get("width")
    height = slot.get("height")

    payload = {
        "page_no": page_no,
        "mapping": {
            "before_page": before_page,
            "after_page": after_page,
            "state": slot["state"],
        },
        "assets": {
            "before_image": before_image,
            "after_image": after_image,
            "mask_image": mask_image,
            "mask_removed_image": mask_removed_image,
            "mask_added_image": mask_added_image,
        },
        "boxes": boxes,
        "width": width,
        "height": height,
    }
    return ComparePageResponse.model_validate(payload)


@router.get("/{job_id}/pages", include_in_schema=False)
def list_compare_pages(job_id: str, settings: Settings = Depends(get_settings)) -> dict:
    job_root = _job_root(settings, job_id)
    if not job_root.exists():
        raise HTTPException(status_code=404, detail="找不到任務")

    page_map_path = job_root / "page_map.json"
    if not page_map_path.exists():
        raise HTTPException(status_code=400, detail="任務尚未產生頁面映射")

    with page_map_path.open("r", encoding="utf-8") as f:
        page_map = json.load(f)

    pages: list[dict] = []
    for idx, slot in enumerate(page_map, start=1):
        before_page = slot.get("before_page")
        after_page = slot.get("after_page")

        before_image = (
            f"/static/jobs/{job_id}/render/before/{int(before_page):04d}.png"
            if before_page is not None
            else None
        )
        after_image = (
            f"/static/jobs/{job_id}/render/after/{int(after_page):04d}.png"
            if after_page is not None
            else None
        )

        boxes_path = job_root / "diff" / "boxes" / f"{idx:04d}.json"
        mask_path = job_root / "diff" / "mask" / f"{idx:04d}.png"
        mask_removed_path = job_root / "diff" / "mask" / f"{idx:04d}.removed.png"
        mask_added_path = job_root / "diff" / "mask" / f"{idx:04d}.added.png"
        boxes = []
        if boxes_path.exists():
            with boxes_path.open("r", encoding="utf-8") as f:
                boxes = json.load(f)

        pages.append(
            {
                "page_no": idx,
                "mapping": {
                    "before_page": before_page,
                    "after_page": after_page,
                    "state": slot["state"],
                },
                "assets": {
                    "before_image": before_image,
                    "after_image": after_image,
                    "mask_image": f"/static/jobs/{job_id}/diff/mask/{idx:04d}.png"
                    if mask_path.exists()
                    else None,
                    "mask_removed_image": f"/static/jobs/{job_id}/diff/mask/{idx:04d}.removed.png"
                    if mask_removed_path.exists()
                    else None,
                    "mask_added_image": f"/static/jobs/{job_id}/diff/mask/{idx:04d}.added.png"
                    if mask_added_path.exists()
                    else None,
                },
                "boxes": boxes,
                "width": slot.get("width"),
                "height": slot.get("height"),
            }
        )

    return {"pages": pages, "total": len(pages)}


@router.delete("/{job_id}", include_in_schema=False)
def delete_job(job_id: str, settings: Settings = Depends(get_settings)) -> dict:
    job_root = _job_root(settings, job_id)
    if not job_root.exists():
        raise HTTPException(status_code=404, detail="找不到任務")

    delete_job_root(job_root)
    return {"ok": True}


@router.post("/{job_id}/cancel", include_in_schema=False)
def cancel_job(job_id: str, settings: Settings = Depends(get_settings)) -> dict:
    meta = load_meta(settings, job_id)
    if not meta:
        raise HTTPException(status_code=404, detail="找不到任務")

    if meta.get("status") in {"done", "failed"}:
        return {"ok": True, "status": meta.get("status")}

    meta["cancel_requested"] = True
    meta["message"] = "取消中"
    save_meta(settings, job_id, meta)
    return {"ok": True, "status": "cancelling"}


@router.post("/maintenance/cleanup", include_in_schema=False)
def cleanup_jobs(settings: Settings = Depends(get_settings)) -> dict:
    return cleanup_expired_jobs(settings)



