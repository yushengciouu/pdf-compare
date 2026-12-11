from __future__ import annotations

import base64
import html
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app.core.config import Settings

logger = logging.getLogger(__name__)


def get_log_dir(settings: Settings) -> Path:
    """取得並確保 log 目錄存在。"""
    log_dir = settings.log_dir
    if not log_dir.is_absolute():
        candidates = [
            Path(__file__).resolve().parents[3] / log_dir,  # 本機開發：pdf-compare/log
            Path.cwd() / log_dir,
            Path("/app") / log_dir,  # Docker 容器內
        ]
        resolved = None
        for candidate in candidates:
            if candidate.parent.exists():
                resolved = candidate
                break
        log_dir = resolved if resolved is not None else Path.cwd() / log_dir

    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def _load_image_base64(img_path: Path) -> str | None:
    """讀取本機 WebP / PNG 圖檔並轉換為對應的 Base64 Data URI。"""
    try:
        if img_path.exists() and img_path.is_file():
            raw = img_path.read_bytes()
            encoded = base64.b64encode(raw).decode("ascii")
            mime = "image/webp" if img_path.suffix.lower() == ".webp" else "image/png"
            return f"data:{mime};base64,{encoded}"
    except Exception as e:
        logger.warning("Failed to read image %s as base64: %s", img_path, e)
    return None


def _is_version_change_item(ch: dict) -> bool:
    """與前端一致的版本號/日期/版權變更判斷，供離線報告「隱藏版本號變更」使用。"""
    if ch.get("category") == "version":
        return True
    if ch.get("type") != "modified":
        return False
    desc = ch.get("description", "")
    return any(
        kw in desc
        for kw in (
            "版本號",
            "Rev. No.",
            "發布日期",
            "發佈日期",
            "文件版本號",
            "版權年份",
            "Release date",
            "日期從",
            "© 20",
        )
    )


def generate_html_report(
    before_filename: str,
    after_filename: str,
    report_data: dict,
    model_name: str | None = None,
    generated_at: datetime | None = None,
    settings: Settings | None = None,
) -> str:
    """
    產生與線上 UI 體驗一致、完全獨立（含內嵌 CSS、JS、150 DPI Base64 截圖與 SVG 差異標記）的離線 HTML 分析報告。
    支援：單捲軸 Slot Row 對照、縮放、僅顯示差異頁、顯示/隱藏標記框、並排審閱、Lightbox 放大、類型篩選與關鍵字搜尋。
    """
    if generated_at is None:
        generated_at = datetime.now()

    time_str = generated_at.strftime("%Y-%m-%d %H:%M:%S")
    summary = report_data.get("summary", {})
    overall_summary = report_data.get("overall_summary", "").strip()
    pages = report_data.get("pages", [])
    all_slots = report_data.get("all_slots", [])
    render_id = report_data.get("render_id")
    model = model_name or summary.get("model", "預設模型")

    state_labels = {
        "paired": "配對頁",
        "inserted": "新增頁",
        "deleted": "刪除頁",
    }

    # 計算與線上 UI 一致的實質差異頁清單（過濾掉 changes 為空的純配對頁）
    active_diff_slots: set[int] = set()
    pages_html_list: list[str] = []

    for p in pages:
        slot = p.get("slot", "-")
        state = p.get("state", "paired")
        changes = p.get("changes", [])

        if not changes and state == "paired":
            continue

        try:
            active_diff_slots.add(int(slot))
        except (TypeError, ValueError):
            pass

        state_text = state_labels.get(state, state)
        state_class = f"badge-{state}"

        bp = p.get("before_page")
        ap = p.get("after_page")
        page_info = f"舊版 p.{bp} → 新版 p.{ap}" if (bp is not None or ap is not None) else ""
        if bp is not None and ap is None:
            page_info = f"舊版 p.{bp}（已刪除）"
        elif bp is None and ap is not None:
            page_info = f"新版 p.{ap}（新增加）"

        raw_summary = p.get("summary", "").strip()
        page_summary = html.escape(raw_summary)

        changes_html_list = []
        for ch_idx, ch in enumerate(changes):
            ch_type = ch.get("type", "modified")
            desc = html.escape(ch.get("description", ""))
            is_ver = "1" if _is_version_change_item(ch) else "0"

            type_label = "修改"
            if ch_type == "added":
                type_label = "新增"
            elif ch_type == "removed":
                type_label = "刪除"

            changes_html_list.append(
                f'<li class="change-item change-{ch_type}" id="change-item-{slot}-{ch_idx}" '
                f'data-type="{ch_type}" data-fv="{is_ver}" '
                f'onclick="focusSlotChange({slot}, {ch_idx})" title="點擊定位並高亮對應標記框">'
                f'<span class="change-tag change-tag-{ch_type}">{type_label}</span>'
                f'<span class="change-text">{desc}</span>'
                f"</li>"
            )

        if changes_html_list:
            summary_html = ""
            changes_content = f'<ul class="changes-list">{"".join(changes_html_list)}</ul>'
        else:
            summary_text = page_summary or "無具體條目變更"
            summary_html = f'<div class="page-summary">{summary_text}</div>'
            changes_content = ""

        image_diff = p.get("image_diff", 0.0)
        text_diff = p.get("text_diff", 0.0)
        diff_badge = f'<span class="diff-scores">視覺: {image_diff:.3f} · 文字: {text_diff:.3f}</span>'

        pages_html_list.append(
            f"""
            <div class="page-card" id="page-item-slot-{slot}">
              <div class="page-card-header">
                <div class="page-title-group">
                  <span class="slot-number">槽位 #{slot}</span>
                  <span class="state-badge {state_class}">{state_text}</span>
                  <span class="page-mapping">{page_info}</span>
                </div>
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                  {diff_badge}
                  <button type="button" class="jump-preview-btn" onclick="focusSlotChange({slot}, null)">↓ 跳至預覽</button>
                </div>
              </div>
              {summary_html}
              {changes_content}
            </div>
            """
        )

    pages_content = (
        "".join(pages_html_list)
        if pages_html_list
        else '<div class="empty-state">本次分析未偵測到實質差異頁面。</div>'
    )

    overall_section = ""
    if overall_summary:
        overall_section = f"""
        <section class="card overall-card">
          <div class="card-title">📌 總體變更摘要</div>
          <div class="overall-text">{html.escape(overall_summary)}</div>
        </section>
        """

    # 2. 建立單捲軸「Slot Row 前後版本對照預覽」（嵌合 Base64 截圖與差異框資料）
    slot_rows_html: list[str] = []
    slots_box_data: dict[str, list[dict]] = {}

    for entry in all_slots:
        slot_no = entry.get("slot")
        state = entry.get("state", "paired")
        state_text = state_labels.get(state, state)
        bp = entry.get("before_page")
        ap = entry.get("after_page")

        before_b64 = entry.get("before_image")
        after_b64 = entry.get("after_image")
        if before_b64 and not before_b64.startswith("data:"):
            before_b64 = None
        if after_b64 and not after_b64.startswith("data:"):
            after_b64 = None

        if not before_b64 and settings is not None and render_id and bp is not None:
            b_dir = settings.jobs_root / render_id / "render" / "before"
            p_path = b_dir / f"{int(bp):04d}.webp"
            if not p_path.exists():
                p_path = b_dir / f"{int(bp):04d}.png"
            before_b64 = _load_image_base64(p_path)
        if not after_b64 and settings is not None and render_id and ap is not None:
            a_dir = settings.jobs_root / render_id / "render" / "after"
            p_path = a_dir / f"{int(ap):04d}.webp"
            if not p_path.exists():
                p_path = a_dir / f"{int(ap):04d}.png"
            after_b64 = _load_image_base64(p_path)

        before_boxes = entry.get("before_text_boxes") or []
        after_boxes = entry.get("after_text_boxes") or []
        slots_box_data[f"before-{slot_no}"] = before_boxes
        slots_box_data[f"after-{slot_no}"] = after_boxes

        is_diff_slot = (
            (slot_no in active_diff_slots)
            or state != "paired"
            or len(before_boxes) > 0
            or len(after_boxes) > 0
        )
        has_diff_attr = "1" if is_diff_slot else "0"

        before_img_tag = (
            f'<div class="diff-img-wrap" id="wrap-before-{slot_no}">'
            f'<img src="{before_b64}" alt="before slot {slot_no}" />'
            f'<svg class="diff-svg-overlay" id="svg-before-{slot_no}"></svg>'
            f'<button type="button" class="img-zoom-btn" onclick="openLightbox(\'before\', {slot_no})">🔍 放大</button>'
            f"</div>"
            if before_b64
            else '<div class="placeholder-box">無對應頁面</div>'
        )
        after_img_tag = (
            f'<div class="diff-img-wrap" id="wrap-after-{slot_no}">'
            f'<img src="{after_b64}" alt="after slot {slot_no}" />'
            f'<svg class="diff-svg-overlay" id="svg-after-{slot_no}"></svg>'
            f'<button type="button" class="img-zoom-btn" onclick="openLightbox(\'after\', {slot_no})">🔍 放大</button>'
            f"</div>"
            if after_b64
            else '<div class="placeholder-box">無對應頁面</div>'
        )

        slot_rows_html.append(
            f"""
            <div class="slot-row" id="analyze-slot-row-{slot_no}" data-has-diff="{has_diff_attr}">
              <div class="analyze-page-card" id="analyze-before-slot-{slot_no}">
                <div class="analyze-page-head">
                  <span>Slot {slot_no}</span>
                  <span>{state_text}{" · p." + str(bp) if bp is not None else ""}</span>
                </div>
                {before_img_tag}
              </div>
              <div class="analyze-page-card" id="analyze-after-slot-{slot_no}">
                <div class="analyze-page-head">
                  <span>Slot {slot_no}</span>
                  <span>{state_text}{" · p." + str(ap) if ap is not None else ""}</span>
                </div>
                {after_img_tag}
              </div>
            </div>
            """
        )

    browser_section = ""
    if all_slots:
        browser_section = f"""
        <div class="analyze-browser" id="analyzeBrowser">
          <div class="browser-toolbar">
            <div class="browser-toolbar-group">
              <strong style="font-size:14px;color:var(--primary-dark);">前後版本對照</strong>
              <button id="onlyDiffPagesBtn" type="button" class="tb-btn" onclick="toggleOnlyDiffPages()">僅顯示差異頁</button>
              <button id="toggleBoxesBtn" type="button" class="tb-btn active" onclick="toggleBoxesVisibility()">顯示標記框</button>
              <button id="splitModeBtn" type="button" class="tb-btn" onclick="toggleSplitMode()">◫ 並排審閱</button>
              <div class="zoom-group" title="調整預覽縮放比例（點擊百分比重設為 100%）">
                <button type="button" class="zoom-btn" onclick="changePreviewZoom(-25)">−</button>
                <span id="previewZoomLabel" class="zoom-label" onclick="resetPreviewZoom()">100%</span>
                <button type="button" class="zoom-btn" onclick="changePreviewZoom(25)">+</button>
              </div>
            </div>
            <div class="legend-row">
              <span class="legend-item"><span class="legend-swatch" style="background:rgba(220,38,38,0.2);border:1.5px solid #dc2626;"></span>刪除</span>
              <span class="legend-item"><span class="legend-swatch" style="background:rgba(22,163,74,0.2);border:1.5px solid #16a34a;"></span>新增</span>
              <span class="legend-item"><span class="legend-swatch" style="background:rgba(202,138,4,0.2);border:1.5px solid #ca8a04;"></span>修改</span>
              <span class="legend-item"><span class="legend-swatch" style="background:rgba(202,138,4,0.12);border:1.5px dashed #ca8a04;"></span>視覺區塊</span>
            </div>
          </div>
          <div id="analyzeBrowserScroll" class="analyze-browser-scroll">
            <div id="browserZoomCanvas" class="browser-zoom-canvas">
              <div class="slot-row-header">
                <div>Before（舊版）</div>
                <div>After（新版）</div>
              </div>
              <div id="analyzeBrowserRows">
                {"".join(slot_rows_html)}
              </div>
            </div>
          </div>
        </div>
        """

    total_slots = summary.get("total_slots", len(all_slots) or len(pages))
    candidate_pages = summary.get("candidate_pages", len(pages))
    active_diff_count = len(active_diff_slots)
    slots_box_json = json.dumps(slots_box_data, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>PDF 比對分析報告 - {time_str}</title>
  <style>
    :root {{
      --primary: #1769a8;
      --primary-dark: #103d62;
      --bg: #f1eee8;
      --card-bg: #fffdfa;
      --text: #172433;
      --muted: #6b7785;
      --border: #ddd9d1;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: "Noto Sans TC", "Microsoft JhengHei", -apple-system, BlinkMacSystemFont, sans-serif;
      background-color: var(--bg);
      color: var(--text);
      line-height: 1.6;
      padding: 24px 18px 56px;
    }}
    .container {{
      max-width: 1680px;
      margin: 0 auto;
    }}
    .report-header {{
      background: linear-gradient(135deg, var(--primary-dark) 0%, var(--primary) 100%);
      color: #ffffff;
      padding: 24px 28px;
      border-radius: 10px;
      margin-bottom: 18px;
      box-shadow: 0 10px 24px rgba(16, 61, 98, 0.16);
    }}
    .report-title {{
      font-size: 22px;
      font-weight: 800;
      margin-bottom: 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .report-badge {{
      background: rgba(255, 255, 255, 0.18);
      padding: 4px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
    }}
    .meta-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 10px 18px;
      font-size: 13px;
      background: rgba(0, 0, 0, 0.15);
      padding: 12px 16px;
      border-radius: 8px;
    }}
    .meta-label {{ font-size: 11px; color: rgba(255,255,255,0.75); }}
    .meta-value {{ font-weight: 600; word-break: break-all; }}
    .status-note {{
      font-size: 13px;
      color: var(--muted);
      margin-bottom: 12px;
    }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 18px 20px;
      margin-bottom: 16px;
    }}
    .overall-card {{
      border-left: 4px solid var(--primary);
    }}
    .card-title {{
      font-size: 15px;
      font-weight: 700;
      color: var(--primary-dark);
      margin-bottom: 8px;
    }}
    .filter-bar {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin: 0 0 14px;
      padding: 10px 12px;
      background: #faf8f4;
      border: 1px solid #e4dfd7;
      border-radius: 6px;
    }}
    .filter-pill {{
      padding: 4px 12px;
      font-size: 12px;
      font-weight: 700;
      border-radius: 999px;
      border: 1px solid #d5cfc4;
      background: #fff;
      color: #475569;
      cursor: pointer;
    }}
    .filter-pill:hover {{ border-color: var(--primary); color: var(--primary-dark); }}
    .filter-pill.active {{ background: var(--primary); border-color: var(--primary); color: #fff; }}
    .ver-btn {{
      background: #475569;
      color: #fff;
      border: none;
      border-radius: 4px;
      padding: 5px 12px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .search-input {{
      width: 220px;
      padding: 5px 12px;
      font-size: 12px;
      border-radius: 999px;
      border: 1px solid #d5cfc4;
      background: #fff;
      margin-left: auto;
    }}
    .analyze-workspace.split-mode {{
      display: grid;
      grid-template-columns: 400px minmax(0, 1fr);
      gap: 18px;
      align-items: start;
    }}
    .analyze-workspace.split-mode .changes-panel {{
      max-height: 78vh;
      overflow-y: auto;
      padding-right: 4px;
      position: sticky;
      top: 12px;
    }}
    @media (max-width: 1200px) {{
      .analyze-workspace.split-mode {{ grid-template-columns: 1fr; }}
      .analyze-workspace.split-mode .changes-panel {{ max-height: none; position: static; }}
    }}
    .page-card {{
      background: #fff;
      border: 1px solid #e2e8f0;
      border-radius: 8px;
      padding: 14px 16px;
      margin-bottom: 12px;
    }}
    .page-card.all-changes-hidden {{ display: none !important; }}
    .page-card-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      padding-bottom: 8px;
      border-bottom: 1px solid #f1f5f9;
      margin-bottom: 10px;
    }}
    .page-title-group {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .slot-number {{ font-weight: 800; font-size: 14px; color: var(--primary-dark); }}
    .state-badge {{ font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; }}
    .badge-paired {{ background: #e0f2fe; color: #0369a1; }}
    .badge-inserted {{ background: #dcfce7; color: #15803d; }}
    .badge-deleted {{ background: #fee2e2; color: #b91c1c; }}
    .page-mapping {{ font-size: 12px; color: var(--muted); font-weight: 600; }}
    .diff-scores {{ font-size: 11px; color: #94a3b8; font-family: Consolas, monospace; }}
    .jump-preview-btn {{
      background: #eff6ff;
      color: var(--primary);
      border: 1px solid #bfdbfe;
      border-radius: 4px;
      padding: 3px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .jump-preview-btn:hover {{ background: #dbeafe; }}
    .changes-list {{ list-style: none; display: flex; flex-direction: column; gap: 6px; }}
    .change-item {{
      display: flex;
      align-items: flex-start;
      gap: 8px;
      padding: 6px 8px;
      border-radius: 5px;
      font-size: 13px;
      cursor: pointer;
      transition: background 0.15s ease, outline 0.15s ease;
    }}
    .change-item:hover {{ background: rgba(37, 99, 235, 0.08); }}
    .change-item.change-item-active {{
      background: rgba(37, 99, 235, 0.16);
      outline: 1.5px solid #2563eb;
    }}
    .change-item.filtered-hidden {{ display: none !important; }}
    .change-tag {{
      flex-shrink: 0;
      font-size: 11px;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 4px;
      margin-top: 2px;
    }}
    .change-tag-added {{ background: #dcfce7; color: #15803d; }}
    .change-tag-removed {{ background: #fee2e2; color: #b91c1c; }}
    .change-tag-modified {{ background: #fef3c7; color: #b45309; }}
    .browser-toolbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin: 12px 0;
      padding: 10px 14px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 6px;
    }}
    .browser-toolbar-group {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .tb-btn {{
      padding: 4px 11px;
      font-size: 12px;
      font-weight: 600;
      border-radius: 4px;
      border: 1px solid #cbd5e1;
      background: #fff;
      color: #334155;
      cursor: pointer;
    }}
    .tb-btn:hover {{ background: #eff6ff; border-color: #93c5fd; }}
    .tb-btn.active {{ background: var(--primary); border-color: var(--primary); color: #fff; }}
    .zoom-group {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      background: #fff;
      border: 1px solid #cbd5e1;
      border-radius: 4px;
      padding: 1px 4px;
    }}
    .zoom-btn {{
      width: 24px;
      height: 24px;
      border: none;
      background: transparent;
      color: #334155;
      font-size: 14px;
      font-weight: 800;
      cursor: pointer;
      border-radius: 3px;
    }}
    .zoom-btn:hover {{ background: #eff6ff; color: var(--primary); }}
    .zoom-label {{
      font-size: 11px;
      font-weight: 700;
      color: #334155;
      min-width: 38px;
      text-align: center;
      cursor: pointer;
      user-select: none;
    }}
    .legend-row {{ display: flex; align-items: center; gap: 10px; font-size: 12px; color: #475569; flex-wrap: wrap; }}
    .legend-item {{ display: inline-flex; align-items: center; gap: 4px; }}
    .legend-swatch {{ width: 12px; height: 12px; border-radius: 2px; display: inline-block; }}
    .analyze-browser.hide-boxes .diff-svg-overlay {{ display: none !important; }}
    .analyze-browser-scroll {{
      position: relative;
      background: #f3f1ec;
      border: 1px solid #d7d2ca;
      border-radius: 6px;
      height: clamp(620px, 76vh, 840px);
      overflow: auto;
      padding: 0 12px 14px;
    }}
    .browser-zoom-canvas {{ width: 100%; min-width: 100%; transition: width 0.12s ease; }}
    .slot-row-header {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 12px;
      position: sticky;
      top: 0;
      z-index: 4;
      background: #f3f1ec;
      padding: 10px 0 8px;
      border-bottom: 1px solid #dcd6cc;
      margin-bottom: 10px;
    }}
    .slot-row-header > div {{ font-size: 13px; font-weight: 800; color: var(--primary-dark); padding: 0 4px; }}
    .slot-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 12px;
      align-items: stretch;
      margin-bottom: 12px;
      border-radius: 8px;
      transition: outline 0.2s ease;
    }}
    .slot-row.slot-hidden {{ display: none !important; }}
    .slot-row.slot-row-active {{ outline: 2.5px solid #3b82f6; outline-offset: 2px; }}
    .analyze-page-card {{
      display: flex;
      flex-direction: column;
      border: 1px solid #d5ddeb;
      background: #fff;
      border-radius: 8px;
      padding: 8px;
    }}
    .analyze-page-head {{
      display: flex;
      justify-content: space-between;
      font-size: 11px;
      color: #3f4d63;
      margin-bottom: 4px;
    }}
    .diff-img-wrap {{ position: relative; display: block; }}
    .diff-img-wrap img {{
      width: 100%;
      height: auto;
      display: block;
      border-radius: 6px;
      background: #eef0f4;
    }}
    .diff-svg-overlay {{
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      pointer-events: none;
    }}
    .diff-svg-overlay rect {{
      pointer-events: all;
      cursor: pointer;
      transition: filter 0.15s ease;
    }}
    .diff-svg-overlay rect:hover {{ filter: brightness(0.92); }}
    @keyframes diffBoxPulse {{
      0%, 100% {{ stroke-width: 3.5; filter: drop-shadow(0 0 4px rgba(37, 99, 235, 0.85)); }}
      50% {{ stroke-width: 5.5; filter: drop-shadow(0 0 8px rgba(37, 99, 235, 1)); }}
    }}
    .diff-svg-overlay rect.diff-box-active {{
      animation: diffBoxPulse 0.7s ease-in-out 3;
      stroke: #2563eb !important;
    }}
    .img-zoom-btn {{
      position: absolute;
      top: 8px;
      right: 8px;
      padding: 3px 8px;
      font-size: 11px;
      font-weight: 700;
      border-radius: 4px;
      border: 1px solid rgba(15, 23, 42, 0.2);
      background: rgba(255, 255, 255, 0.92);
      color: #1e293b;
      cursor: pointer;
      opacity: 0;
      transition: opacity 0.15s ease;
      z-index: 3;
    }}
    .diff-img-wrap:hover .img-zoom-btn {{ opacity: 1; }}
    .placeholder-box {{
      flex: 1;
      min-height: 220px;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f8fafc;
      color: #94a3b8;
      border: 2px dashed #cbd5e1;
      border-radius: 6px;
      font-size: 13px;
    }}
    .lightbox-modal {{
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.82);
      z-index: 2000;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .lightbox-modal.open {{ display: flex; }}
    .lightbox-content {{
      max-width: 92vw;
      max-height: 92vh;
      background: #fff;
      border-radius: 8px;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}
    .lightbox-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 13px;
      font-weight: 700;
    }}
    .lightbox-close {{
      padding: 4px 12px;
      font-size: 12px;
      border: 1px solid #cbd5e1;
      border-radius: 4px;
      background: #f8fafc;
      cursor: pointer;
    }}
    .lightbox-stage {{ overflow: auto; max-height: 82vh; }}
    .lightbox-stage .diff-img-wrap {{ width: min(82vw, 980px); }}
    .empty-state {{ text-align: center; padding: 32px; color: var(--muted); }}
    .footer {{
      text-align: center;
      font-size: 12px;
      color: var(--muted);
      margin-top: 28px;
      padding-top: 14px;
      border-top: 1px solid var(--border);
    }}
    .scroll-to-top-btn {{
      position: fixed;
      right: 24px;
      bottom: 24px;
      width: 44px;
      height: 44px;
      padding: 0;
      border-radius: 50%;
      background: rgba(23, 105, 168, 0.92);
      color: #ffffff;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 6px 18px rgba(16, 61, 98, 0.25);
      backdrop-filter: blur(6px);
      cursor: pointer;
      z-index: 1000;
      opacity: 0;
      visibility: hidden;
      transition: opacity 0.25s ease, visibility 0.25s ease, transform 0.2s ease, background 0.2s ease;
      border: 1px solid rgba(255, 255, 255, 0.25);
      outline: none;
    }}
    .scroll-to-top-btn.show {{
      opacity: 1;
      visibility: visible;
    }}
    .scroll-to-top-btn:hover {{
      transform: translateY(-4px);
      background: #06509b;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="report-header">
      <div class="report-title">
        <span>📄 PDF 版本比對分析報告</span>
        <span class="report-badge">離線獨立報告 · 同步 UI 體驗</span>
      </div>
      <div class="meta-grid">
        <div><div class="meta-label">舊版檔案 (Before)</div><div class="meta-value">{html.escape(before_filename)}</div></div>
        <div><div class="meta-label">新版檔案 (After)</div><div class="meta-value">{html.escape(after_filename)}</div></div>
        <div><div class="meta-label">分析模型</div><div class="meta-value">{html.escape(str(model))}</div></div>
        <div><div class="meta-label">產生時間</div><div class="meta-value">{time_str}</div></div>
      </div>
    </header>

    <div class="status-note">
      共偵測到 <strong>{active_diff_count}</strong> 個實質差異頁（已分析候選 {candidate_pages} / 總計 {total_slots} 頁）
    </div>

    {overall_section}

    <div class="filter-bar">
      <button type="button" class="filter-pill active" data-type-filter="all" onclick="setTypeFilter('all')">全部</button>
      <button type="button" class="filter-pill" data-type-filter="added" onclick="setTypeFilter('added')">新增</button>
      <button type="button" class="filter-pill" data-type-filter="modified" onclick="setTypeFilter('modified')">修改</button>
      <button type="button" class="filter-pill" data-type-filter="removed" onclick="setTypeFilter('removed')">刪除</button>
      <button id="hideVersionBtn" type="button" class="ver-btn" onclick="toggleHideVersion()">隱藏版本號變更</button>
      <span id="hideVersionHint" style="font-size:12px;color:#637083;"></span>
      <input id="analyzeSearchInput" class="search-input" type="search" placeholder="🔍 搜尋章節、代號或關鍵字..." oninput="applyAllFilters()" />
    </div>

    <div id="analyzeWorkspace" class="analyze-workspace">
      <div id="changesPanel" class="changes-panel">
        {pages_content}
      </div>
      {browser_section}
    </div>

    <footer class="footer">
      Generated by PDF Compare Viewer · 本報告支援離線檢視、縮放、並排審閱與列印 PDF
    </footer>
  </div>

  <div id="lightboxModal" class="lightbox-modal" onclick="if (event.target === this) closeLightbox();">
    <div class="lightbox-content">
      <div class="lightbox-head">
        <span id="lightboxTitle">放大檢視</span>
        <button type="button" class="lightbox-close" onclick="closeLightbox()">✕ 關閉 (ESC)</button>
      </div>
      <div id="lightboxStage" class="lightbox-stage"></div>
    </div>
  </div>

  <button id="scrollToTopBtn" class="scroll-to-top-btn" title="跳至最上方" onclick="window.scrollTo({{ top: 0, behavior: 'smooth' }})">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
      <polyline points="18 15 12 9 6 15"></polyline>
    </svg>
  </button>

  <script>
    const slotsBoxes = {slots_box_json};
    const BOX_COLORS = {{
      removed:  {{ fill: "rgba(220,38,38,0.16)",  stroke: "#dc2626" }},
      added:    {{ fill: "rgba(22,163,74,0.16)",   stroke: "#16a34a" }},
      replaced: {{ fill: "rgba(202,138,4,0.16)",   stroke: "#ca8a04" }},
    }};

    let hideVersionActive = false;
    let currentTypeFilter = "all";
    let onlyDiffPagesActive = false;
    let boxesVisible = true;
    let splitModeActive = false;
    let previewZoomPct = 100;

    function drawBoxes(side, slotNo) {{
      const key = `${{side}}-${{slotNo}}`;
      const boxes = slotsBoxes[key];
      const wrap = document.getElementById(`wrap-${{side}}-${{slotNo}}`);
      const svg = document.getElementById(`svg-${{side}}-${{slotNo}}`);
      if (!wrap || !svg) return;
      const img = wrap.querySelector("img");
      if (!img || !img.naturalWidth) return;

      const nw = img.naturalWidth;
      const nh = img.naturalHeight;
      svg.setAttribute("viewBox", `0 0 ${{nw}} ${{nh}}`);
      svg.innerHTML = "";
      if (!boxes || !boxes.length) return;

      const strokeW = Math.max(1.8, nw / 460).toFixed(2);
      for (const box of boxes) {{
        const color = BOX_COLORS[box.type] || BOX_COLORS.replaced;
        const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
        rect.setAttribute("x", box.x);
        rect.setAttribute("y", box.y);
        rect.setAttribute("width", box.w);
        rect.setAttribute("height", box.h);
        rect.setAttribute("fill", color.fill);
        rect.setAttribute("stroke", color.stroke);
        rect.setAttribute("stroke-width", strokeW);
        rect.setAttribute("rx", "2");
        if (box.source === "visual") {{
          rect.setAttribute("stroke-dasharray", `${{(strokeW * 2.5).toFixed(1)}} ${{(strokeW * 1.8).toFixed(1)}}`);
        }}
        if (box.change_index !== null && box.change_index !== undefined) {{
          rect.setAttribute("data-slot", String(slotNo));
          rect.setAttribute("data-change-idx", String(box.change_index));
          rect.addEventListener("click", () => {{
            const li = document.getElementById(`change-item-${{slotNo}}-${{box.change_index}}`);
            if (li) {{
              li.scrollIntoView({{ behavior: "smooth", block: "center" }});
              li.classList.add("change-item-active");
              setTimeout(() => li.classList.remove("change-item-active"), 2000);
            }}
          }});
        }}
        if (box.text_before || box.text_after) {{
          const title = document.createElementNS("http://www.w3.org/2000/svg", "title");
          if (box.type === "replaced" && box.text_before && box.text_after) {{
            title.textContent = `${{box.text_before}} → ${{box.text_after}}`;
          }} else if (box.type === "removed") {{
            title.textContent = `已刪除：${{box.text_before}}`;
          }} else if (box.type === "added") {{
            title.textContent = `新增：${{box.text_after}}`;
          }} else {{
            title.textContent = box.text_before || box.text_after;
          }}
          rect.appendChild(title);
        }}
        svg.appendChild(rect);
      }}
    }}

    function focusSlotChange(slotId, changeIdx = null) {{
      const browser = document.getElementById("analyzeBrowser");
      const scrollEl = document.getElementById("analyzeBrowserScroll");
      if (!browser || !scrollEl) return;

      const row = document.getElementById(`analyze-slot-row-${{slotId}}`);
      if (!row) return;
      row.classList.remove("slot-hidden");

      // 確保該槽位的 SVG 框已繪製完成
      drawBoxes("before", slotId);
      drawBoxes("after", slotId);

      let matchedRects = [];
      if (changeIdx !== null && changeIdx !== undefined) {{
        document.querySelectorAll(".diff-svg-overlay rect.diff-box-active").forEach((el) => {{
          el.classList.remove("diff-box-active");
        }});
        matchedRects = Array.from(
          document.querySelectorAll(
            `.diff-svg-overlay rect[data-slot="${{slotId}}"][data-change-idx="${{changeIdx}}"]`
          )
        );
        matchedRects.forEach((r) => {{
          r.classList.add("diff-box-active");
          setTimeout(() => r.classList.remove("diff-box-active"), 2300);
        }});
      }}

      // 先同步設定內部捲動容器位置（避免與 window.scrollIntoView 兩個 smooth 動畫互相取消）
      const headerH = scrollEl.querySelector(".slot-row-header")?.offsetHeight || 36;
      const scrollRect = scrollEl.getBoundingClientRect();
      const targetEl = matchedRects[0] || row;
      const targetRect = targetEl.getBoundingClientRect();
      const extraOffset = matchedRects[0] ? Math.round(scrollEl.clientHeight * 0.25) : (headerH + 8);
      const targetTop = targetRect.top - scrollRect.top + scrollEl.scrollTop - extraOffset;
      scrollEl.scrollTop = Math.max(0, targetTop);

      if (!splitModeActive) {{
        browser.scrollIntoView({{ behavior: "smooth", block: "start" }});
      }}

      row.classList.add("slot-row-active");
      setTimeout(() => row.classList.remove("slot-row-active"), 1800);
    }}

    function setTypeFilter(typeVal) {{
      currentTypeFilter = typeVal;
      document.querySelectorAll(".filter-pill[data-type-filter]").forEach((btn) => {{
        btn.classList.toggle("active", btn.dataset.typeFilter === typeVal);
      }});
      applyAllFilters();
    }}

    function toggleHideVersion() {{
      hideVersionActive = !hideVersionActive;
      applyAllFilters();
    }}

    function applyAllFilters() {{
      const kw = (document.getElementById("analyzeSearchInput")?.value || "").trim().toLowerCase();
      const btn = document.getElementById("hideVersionBtn");
      const hint = document.getElementById("hideVersionHint");
      let versionCount = 0;

      document.querySelectorAll("#changesPanel .change-item").forEach((li) => {{
        const isVer = li.dataset.fv === "1";
        if (isVer) versionCount++;
        const hideVer = hideVersionActive && isVer;
        const hideType = currentTypeFilter !== "all" && li.dataset.type !== currentTypeFilter;
        const hideKw = kw && !li.textContent.toLowerCase().includes(kw);
        li.classList.toggle("filtered-hidden", Boolean(hideVer || hideType || hideKw));
      }});

      document.querySelectorAll("#changesPanel .page-card").forEach((card) => {{
        const lis = card.querySelectorAll(".change-item");
        if (!lis.length) return;
        const allHidden = Array.from(lis).every((li) => li.classList.contains("filtered-hidden"));
        card.classList.toggle("all-changes-hidden", allHidden);
      }});

      if (btn && hint) {{
        if (hideVersionActive) {{
          btn.textContent = "顯示版本號變更";
          btn.style.background = "#0868c6";
          hint.textContent = `已隱藏 ${{versionCount}} 個版本號變更`;
        }} else {{
          btn.textContent = "隱藏版本號變更";
          btn.style.background = "#475569";
          hint.textContent = versionCount ? `含 ${{versionCount}} 個版本號變更` : "";
        }}
      }}
    }}

    function toggleOnlyDiffPages() {{
      onlyDiffPagesActive = !onlyDiffPagesActive;
      const btn = document.getElementById("onlyDiffPagesBtn");
      if (btn) btn.classList.toggle("active", onlyDiffPagesActive);
      document.querySelectorAll("#analyzeBrowserRows .slot-row").forEach((row) => {{
        const hasDiff = row.dataset.hasDiff === "1";
        row.classList.toggle("slot-hidden", onlyDiffPagesActive && !hasDiff);
      }});
    }}

    function toggleBoxesVisibility() {{
      boxesVisible = !boxesVisible;
      const btn = document.getElementById("toggleBoxesBtn");
      const browser = document.getElementById("analyzeBrowser");
      if (btn) {{
        btn.classList.toggle("active", boxesVisible);
        btn.textContent = boxesVisible ? "顯示標記框" : "已隱藏標記框";
      }}
      if (browser) browser.classList.toggle("hide-boxes", !boxesVisible);
    }}

    function toggleSplitMode() {{
      splitModeActive = !splitModeActive;
      const ws = document.getElementById("analyzeWorkspace");
      const btn = document.getElementById("splitModeBtn");
      if (ws) ws.classList.toggle("split-mode", splitModeActive);
      if (btn) btn.classList.toggle("active", splitModeActive);
    }}

    function applyPreviewZoom() {{
      const canvas = document.getElementById("browserZoomCanvas");
      if (canvas) canvas.style.width = `${{previewZoomPct}}%`;
      const lbl = document.getElementById("previewZoomLabel");
      if (lbl) lbl.textContent = `${{previewZoomPct}}%`;
    }}

    function changePreviewZoom(delta) {{
      previewZoomPct = Math.max(75, Math.min(200, previewZoomPct + delta));
      applyPreviewZoom();
    }}

    function resetPreviewZoom() {{
      previewZoomPct = 100;
      applyPreviewZoom();
    }}

    function openLightbox(side, slotNo) {{
      const wrap = document.getElementById(`wrap-${{side}}-${{slotNo}}`);
      const modal = document.getElementById("lightboxModal");
      const stage = document.getElementById("lightboxStage");
      const titleEl = document.getElementById("lightboxTitle");
      if (!wrap || !modal || !stage) return;
      const origImg = wrap.querySelector("img");
      if (!origImg) return;
      const boxes = slotsBoxes[`${{side}}-${{slotNo}}`] || [];

      titleEl.textContent = `放大檢視 · ${{side === "before" ? "Before" : "After"}} Slot ${{slotNo}}`;
      stage.innerHTML = "";
      const lbWrap = document.createElement("div");
      lbWrap.className = "diff-img-wrap";
      const img = document.createElement("img");
      img.src = origImg.src;
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("class", "diff-svg-overlay");
      img.addEventListener("load", () => {{
        if (!boxesVisible || !boxes.length) return;
        const nw = img.naturalWidth, nh = img.naturalHeight;
        svg.setAttribute("viewBox", `0 0 ${{nw}} ${{nh}}`);
        const strokeW = Math.max(1.8, nw / 460).toFixed(2);
        for (const box of boxes) {{
          const color = BOX_COLORS[box.type] || BOX_COLORS.replaced;
          const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
          rect.setAttribute("x", box.x);
          rect.setAttribute("y", box.y);
          rect.setAttribute("width", box.w);
          rect.setAttribute("height", box.h);
          rect.setAttribute("fill", color.fill);
          rect.setAttribute("stroke", color.stroke);
          rect.setAttribute("stroke-width", strokeW);
          rect.setAttribute("rx", "2");
          if (box.source === "visual") rect.setAttribute("stroke-dasharray", `${{(strokeW * 2.5).toFixed(1)}} ${{(strokeW * 1.8).toFixed(1)}}`);
          svg.appendChild(rect);
        }}
      }}, {{ once: true }});
      lbWrap.appendChild(img);
      lbWrap.appendChild(svg);
      stage.appendChild(lbWrap);
      modal.classList.add("open");
    }}

    function closeLightbox() {{
      const modal = document.getElementById("lightboxModal");
      if (modal) modal.classList.remove("open");
    }}

    document.addEventListener("keydown", (e) => {{
      if (e.key === "Escape") closeLightbox();
    }});

    function initAllBoxes() {{
      document.querySelectorAll(".diff-img-wrap img").forEach((img) => {{
        const wrap = img.closest(".diff-img-wrap");
        if (!wrap || !wrap.id.startsWith("wrap-")) return;
        const parts = wrap.id.split("-");
        const side = parts[1], slotNo = parts[2];
        if (img.complete && img.naturalWidth) {{
          drawBoxes(side, slotNo);
        }} else {{
          img.addEventListener("load", () => drawBoxes(side, slotNo), {{ once: true }});
        }}
      }});
    }}

    applyAllFilters();
    initAllBoxes();
    window.addEventListener("load", initAllBoxes);

    const scrollToTopBtn = document.getElementById("scrollToTopBtn");
    if (scrollToTopBtn) {{
      window.addEventListener("scroll", () => {{
        scrollToTopBtn.classList.toggle("show", window.scrollY > 300);
      }});
    }}
  </script>
</body>
</html>"""


def save_html_report(
    settings: Settings,
    html_content: str,
    prefix: str = "report",
) -> tuple[str, Path]:
    """將生成的 HTML 報告儲存至 settings.log_dir，並回傳 (檔名, 完整路徑)。"""
    log_dir = get_log_dir(settings)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{prefix}_{ts}_{uuid4().hex[:6]}.html"
    file_path = log_dir / filename
    file_path.write_text(html_content, encoding="utf-8")
    logger.info("Saved HTML analysis report to: %s", file_path)
    return filename, file_path


def cleanup_expired_reports(settings: Settings) -> dict:
    """清理 log 目錄中超過 settings.log_retention_days 天（預設 14 天/兩週）的 HTML 報告。"""
    log_dir = get_log_dir(settings)
    if not log_dir.exists():
        return {"scanned": 0, "deleted": 0, "failed": 0}

    retain_days = getattr(settings, "log_retention_days", 14)
    cutoff = datetime.now(timezone.utc) - timedelta(days=retain_days)
    scanned = deleted = failed = 0

    for file in log_dir.glob("*.html"):
        scanned += 1
        try:
            mtime = datetime.fromtimestamp(file.stat().st_mtime, tz=timezone.utc)
            if mtime <= cutoff:
                file.unlink(missing_ok=True)
                deleted += 1
                logger.info("Deleted expired report: %s (age > %d days)", file.name, retain_days)
        except Exception as e:
            logger.error("Failed to delete expired report %s: %s", file.name, e)
            failed += 1

    return {"scanned": scanned, "deleted": deleted, "failed": failed}
