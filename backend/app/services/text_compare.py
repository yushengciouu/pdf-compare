from __future__ import annotations

import html
import json
import logging
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

from app.core.config import Settings
from app.services.llm_analyze import _call_llm

logger = logging.getLogger(__name__)


def _clean_paragraph(text: str) -> str:
    """清理文字區塊，去除換行與多餘空白，還原自然句子。"""
    if not text:
        return ""
    # 去除單詞斷行連接符號 (如 "specifi-\ncation" -> "specification")
    cleaned = re.sub(r"(\w+)-\n(\w+)", r"\1\2", text)
    # 將內部換行替換為單一空格
    cleaned = re.sub(r"[\r\n]+", " ", cleaned)
    # 將多個空格壓扁為單一空格
    cleaned = re.sub(r"[ \t\u3000]+", " ", cleaned).strip()
    return cleaned


def _is_noise_or_page_number(text: str) -> bool:
    """判斷段落是否為無意義的頁首、頁碼或版權流水標記。"""
    if not text:
        return True
    t = text.strip()
    if len(t) <= 1:
        return True
    # 純數字或頁碼格式 (如 "Page 1 of 50", "p. 12", "第 3 頁")
    if re.fullmatch(r"(?:page|p\.?|第)?\s*\d+\s*(?:of|/|共|\s)?\s*\d*(?:頁)?", t, flags=re.IGNORECASE):
        return True
    # 純版權或保密標籤 (如 "Confidential", "All Rights Reserved")
    if re.fullmatch(r"(?:confidential|internal use only|all rights reserved|©\s*\d{4}.*)", t, flags=re.IGNORECASE):
        return True
    return False


def _normalize_for_diff_check(text: str) -> str:
    """去除所有標點符號與空白，用於檢驗兩段文字是否在語意上完全相同。"""
    return re.sub(r"[^\w\u4e00-\u9fa5]", "", text).lower()


def _is_pure_toc_page_shift(text_a: str, text_b: str) -> bool:
    """判斷是否為目錄頁碼順延 (例如: 'Chapter 3 ... 25' vs 'Chapter 3 ... 29')。"""
    # 移除末尾的點點與頁碼
    base_a = re.sub(r"[\.\s…_-]+\d+\s*$", "", text_a).strip()
    base_b = re.sub(r"[\.\s…_-]+\d+\s*$", "", text_b).strip()
    if base_a and base_b and _normalize_for_diff_check(base_a) == _normalize_for_diff_check(base_b):
        return True
    return False


def extract_document_text_blocks(pdf_path: Path) -> list[dict[str, Any]]:
    """
    從 PDF 逐頁提取文字區塊，自動過濾頁眉（頂部 8%）與頁腳（底部 8%），保留頁碼、座標與文字內容。
    回傳: [ {"page": int, "text": str, "bbox": tuple}, ... ]
    """
    blocks_result: list[dict[str, Any]] = []
    with fitz.open(pdf_path) as doc:
        for page_idx, page in enumerate(doc, start=1):
            page_h = page.rect.height
            header_margin = page_h * 0.08  # 頂部 8% 視為頁眉
            footer_margin = page_h * 0.92  # 底部 8% 視為頁腳

            raw_blocks = page.get_text("blocks")
            for b in raw_blocks:
                # b format: (x0, y0, x1, y1, text, block_no, block_type)
                if len(b) >= 5 and b[6] == 0:  # 0 represents text block
                    y0, y1 = b[1], b[3]
                    # 徹底過濾頁眉與頁腳
                    if y1 <= header_margin or y0 >= footer_margin:
                        continue

                    raw_text = b[4]
                    cleaned = _clean_paragraph(raw_text)
                    if cleaned and not _is_noise_or_page_number(cleaned):
                        blocks_result.append({
                            "page": page_idx,
                            "text": cleaned,
                            "bbox": (round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1)),
                        })
    return blocks_result


def _find_section_hint(text: str) -> str:
    """嘗試從段落開頭偵測章節或標題標籤 (如 1.2, Chapter 3, 第五章)。"""
    m = re.match(
        r"^((?:Chapter|Section|Table|Figure|Part|第|Rev\.?\s*No\.?)?\s*\d+(?:[\.\-]\d+)*\b[^\:\.\,\n]{0,35})",
        text,
        flags=re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    return ""


def compare_text_blocks(
    before_blocks: list[dict[str, Any]],
    after_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    比對兩份文件的段落文字流，並過濾掉純標點/空白與目錄頁碼順延等純排版噪聲。
    產生初篩的候選變更清單（待由 LLM 深度審核）。
    """
    before_texts = [b["text"] for b in before_blocks]
    after_texts = [b["text"] for b in after_blocks]

    matcher = SequenceMatcher(None, before_texts, after_texts, autojunk=False)
    opcodes = matcher.get_opcodes()

    raw_candidates: list[dict[str, Any]] = []

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue

        if tag == "replace":
            max_len = max(i2 - i1, j2 - j1)
            for k in range(max_len):
                b_idx = i1 + k if (i1 + k) < i2 else None
                a_idx = j1 + k if (j1 + k) < j2 else None

                if b_idx is not None and a_idx is not None:
                    b_blk = before_blocks[b_idx]
                    a_blk = after_blocks[a_idx]

                    # 1. 檢驗是否純標點/空白/大小寫相同
                    if _normalize_for_diff_check(b_blk["text"]) == _normalize_for_diff_check(a_blk["text"]):
                        continue

                    # 2. 檢驗是否為目錄頁碼順延
                    if _is_pure_toc_page_shift(b_blk["text"], a_blk["text"]):
                        continue

                    sec = _find_section_hint(a_blk["text"]) or _find_section_hint(b_blk["text"])
                    raw_candidates.append({
                        "type": "modified",
                        "before_page": b_blk["page"],
                        "after_page": a_blk["page"],
                        "section": sec,
                        "before_text": b_blk["text"],
                        "after_text": a_blk["text"],
                    })
                elif b_idx is not None:
                    b_blk = before_blocks[b_idx]
                    if len(b_blk["text"]) <= 3:
                        continue
                    raw_candidates.append({
                        "type": "removed",
                        "before_page": b_blk["page"],
                        "after_page": None,
                        "section": _find_section_hint(b_blk["text"]),
                        "before_text": b_blk["text"],
                        "after_text": "",
                    })
                elif a_idx is not None:
                    a_blk = after_blocks[a_idx]
                    if len(a_blk["text"]) <= 3:
                        continue
                    raw_candidates.append({
                        "type": "added",
                        "before_page": None,
                        "after_page": a_blk["page"],
                        "section": _find_section_hint(a_blk["text"]),
                        "before_text": "",
                        "after_text": a_blk["text"],
                    })

        elif tag == "delete":
            for b_idx in range(i1, i2):
                b_blk = before_blocks[b_idx]
                if len(b_blk["text"]) <= 3:
                    continue
                raw_candidates.append({
                    "type": "removed",
                    "before_page": b_blk["page"],
                    "after_page": None,
                    "section": _find_section_hint(b_blk["text"]),
                    "before_text": b_blk["text"],
                    "after_text": "",
                })

        elif tag == "insert":
            for a_idx in range(j1, j2):
                a_blk = after_blocks[a_idx]
                if len(a_blk["text"]) <= 3:
                    continue
                raw_candidates.append({
                    "type": "added",
                    "before_page": None,
                    "after_page": a_blk["page"],
                    "section": _find_section_hint(a_blk["text"]),
                    "before_text": "",
                    "after_text": a_blk["text"],
                })

    return raw_candidates


def analyze_and_filter_diffs_with_llm(
    raw_candidates: list[dict[str, Any]],
    settings: Settings,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """
    將初篩的候選文字差異送交 LLM，由 LLM 依據專業審查規則進行深層語意過濾與歸納整理。
    回傳: (overall_summary, key_takeaways, clean_changes)
    """
    if not raw_candidates:
        return "兩份文件文字內容實質一致，未檢測到任何實質文字修訂。", [], []

    # 組織傳給 LLM 的條目清單
    candidate_prompts: list[str] = []
    for idx, c in enumerate(raw_candidates[:120], start=1):
        bp = c.get("before_page")
        ap = c.get("after_page")
        page_info = f"舊版 p.{bp} → 新版 p.{ap}" if (bp and ap) else (f"舊版 p.{bp}" if bp else f"新版 p.{ap}")
        sec = f"【{c['section']}】" if c.get("section") else ""

        b_txt = c["before_text"]
        a_txt = c["after_text"]

        if c["type"] == "modified":
            candidate_prompts.append(
                f"[候選 #{idx}] ({page_info}){sec} 修改：\n- 舊：{b_txt}\n+ 新：{a_txt}"
            )
        elif c["type"] == "added":
            candidate_prompts.append(
                f"[候選 #{idx}] ({page_info}){sec} 新增：\n+ 新：{a_txt}"
            )
        elif c["type"] == "removed":
            candidate_prompts.append(
                f"[候選 #{idx}] ({page_info}){sec} 刪除：\n- 舊：{b_txt}"
            )

    body_text = "\n\n".join(candidate_prompts)

    system_prompt = """\
你是一位極為嚴謹專業的「技術文件與法規合約修訂審查專家」。
你的任務是審核兩份 PDF 文件的文字差異候選清單，【剔除所有微小與無意義的排版噪音】，只整理出【真正具備商業、法規或技術實質意涵】的精準變更清單。

《嚴格過濾與忽略規則（嚴禁回報以下內容）》
1. 純排版或格式調整：
   - 換行斷行、段落位置微調、空格多寡、英文大小寫、全形半形標點符號替換。
   - 拼字或小語法微修（如 display 改為 displays）。
2. 純頁碼與目錄流水帳：
   - 文件頁碼、目錄頁對應的頁碼數字順延（例如因前文增刪導致 References 由 25 頁順延為 29 頁）。
   - 純粹的章節號碼因順延遞移（如 2.1 變 2.2，但內容完全無修改）。
3. 頁眉、頁腳、版權流水號：
   - 文件編號、發行日期、版權年份、頁尾註記等行政流水資訊（除非涉及版本號由 Rev. X 明確更新為 Rev. Y）。

《必須精準提煉與回報》
1. 實質內容修改：規格參數、技術條件、操作流程、要求條款、金額、日期限制。
2. 實質內容增刪：新增章節或全新規範、刪除廢除條例、新增或刪除參考文件（References）、表單（Forms）。
3. 實質名詞或對象變更：廠商名稱、產品代號、文件代號實質替換、版本號更新。

請務必嚴格輸出符合以下 JSON 格式的內容，不要包含 Markdown 標籤或任何前導文字：
{
  "overall_summary": "50~100字的大綱總結，精確概括整份文件的核心修訂重點",
  "key_takeaways": [
    "核心修訂重點1（包含章節或關鍵項目）",
    "核心修訂重點2"
  ],
  "changes": [
    {
      "type": "modified",
      "section": "所屬章節名稱或標題（例如：第 6 章 References）",
      "description": "一句話清晰說明具體修改內容（例如：References 內容由 'N/A' 修改為列出三份參考文件：W-317, W-318, W-314）",
      "before_text": "舊版原文關鍵句或摘錄（若是新增則留空字串）",
      "after_text": "新版原文關鍵句或摘錄（若是刪除則留空字串）",
      "page_hint": "舊版 p.X → 新版 p.Y"
    }
  ]
}
"""

    user_prompt = f"以下是初步檢測出的文字差異候選（共 {len(raw_candidates)} 項）：\n\n{body_text}\n\n請以繁體中文進行深度審查過濾，剔除所有排版與頁碼噪聲，僅輸出實質有意義的修訂項目 JSON："

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    try:
        raw_res = _call_llm(messages, settings)
        raw_res = raw_res.strip()
        if raw_res.startswith("```"):
            raw_res = re.sub(r"^```(?:json)?\n?", "", raw_res)
            raw_res = re.sub(r"\n?```$", "", raw_res).strip()

        data = json.loads(raw_res)
        overall = str(data.get("overall_summary", "")).strip()
        takeaways = [str(x).strip() for x in data.get("key_takeaways", []) if str(x).strip()]
        llm_changes = data.get("changes", [])

        clean_changes: list[dict[str, Any]] = []
        for idx, item in enumerate(llm_changes, start=1):
            c_type = str(item.get("type", "modified")).lower()
            if c_type not in ["added", "removed", "modified"]:
                c_type = "modified"
            clean_changes.append({
                "id": idx,
                "type": c_type,
                "section_hint": str(item.get("section", "")).strip(),
                "description": str(item.get("description", "")).strip(),
                "before_text": str(item.get("before_text", "")).strip(),
                "after_text": str(item.get("after_text", "")).strip(),
                "page_hint": str(item.get("page_hint", "")).strip(),
            })

        return overall or "已完成實質修訂審查總結。", takeaways, clean_changes
    except Exception as e:
        logger.warning("LLM analyze and filter text diffs failed: %s", e)
        return (
            f"初步檢測到 {len(raw_candidates)} 處可能文字差異，但 LLM 智能整理逾時或解析失敗，建議重試。",
            [],
            [],
        )


def run_pure_text_compare(
    before_pdf: Path,
    after_pdf: Path,
    settings: Settings,
) -> dict[str, Any]:
    """執行端到端純文字比對流程（含 LLM 審查過濾）。"""
    t0 = time.perf_counter()

    # 1. 抽取段落，徹底去除頁眉與頁腳
    before_blocks = extract_document_text_blocks(before_pdf)
    after_blocks = extract_document_text_blocks(after_pdf)

    # 2. 初篩候選段落差異（排除純空白、標點、TOC頁碼流水號）
    raw_candidates = compare_text_blocks(before_blocks, after_blocks)

    # 3. 交由 LLM 深度審查與整理，剔除排版雜訊，產生真正有意義的變更清單
    overall_summary, key_takeaways, clean_changes = analyze_and_filter_diffs_with_llm(
        raw_candidates, settings
    )

    t1 = time.perf_counter()
    elapsed = round(t1 - t0, 2)

    total_added = sum(1 for c in clean_changes if c["type"] == "added")
    total_removed = sum(1 for c in clean_changes if c["type"] == "removed")
    total_modified = sum(1 for c in clean_changes if c["type"] == "modified")

    return {
        "overall_summary": overall_summary,
        "key_takeaways": key_takeaways,
        "changes": clean_changes,
        "total_added": total_added,
        "total_removed": total_removed,
        "total_modified": total_modified,
        "elapsed_seconds": elapsed,
    }


def generate_text_diff_html_report(
    before_filename: str,
    after_filename: str,
    report_data: dict[str, Any],
    model_name: str | None = None,
) -> str:
    """產生精美獨立的純文字比對與總結 HTML 報告。"""
    time_str = time.strftime("%Y-%m-%d %H:%M:%S")
    overall = html.escape(report_data.get("overall_summary", ""))
    takeaways = report_data.get("key_takeaways", [])
    changes = report_data.get("changes", [])
    model = model_name or "LLM 文字模型"
    elapsed = report_data.get("elapsed_seconds", 0.0)

    takeaways_html = "".join(f"<li>{html.escape(t)}</li>" for t in takeaways)
    takeaways_section = f'<ul class="takeaway-list">{takeaways_html}</ul>' if takeaways else ""

    cards_html = []
    for c in changes:
        c_type = c["type"]
        tag_text = "修改" if c_type == "modified" else ("新增" if c_type == "added" else "刪除")
        page_info = html.escape(c.get("page_hint", ""))
        sec_info = f'<span class="sec-badge">{html.escape(c["section_hint"])}</span>' if c.get("section_hint") else ""
        desc_info = f'<div class="diff-desc">{html.escape(c["description"])}</div>' if c.get("description") else ""

        body_html = ""
        b_txt = c.get("before_text", "").strip()
        a_txt = c.get("after_text", "").strip()

        if b_txt or a_txt:
            if c_type == "modified":
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-before"><div class="diff-label">舊版文字</div><div class="diff-text">{html.escape(b_txt)}</div></div>
                  <div class="diff-pane diff-after"><div class="diff-label">新版文字</div><div class="diff-text">{html.escape(a_txt)}</div></div>
                </div>
                '''
            elif c_type == "added":
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-after" style="grid-column: span 2;"><div class="diff-label">新增內容</div><div class="diff-text">{html.escape(a_txt)}</div></div>
                </div>
                '''
            elif c_type == "removed":
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-before" style="grid-column: span 2;"><div class="diff-label">刪除內容</div><div class="diff-text">{html.escape(b_txt)}</div></div>
                </div>
                '''

        cards_html.append(f'''
        <div class="diff-card diff-card-{c_type}">
          <div class="diff-card-head">
            <span class="type-tag tag-{c_type}">{tag_text}</span>
            {sec_info}
            <span class="page-meta">{page_info}</span>
            <span class="item-id"># {c["id"]}</span>
          </div>
          {desc_info}
          {body_html}
        </div>
        ''')

    content_html = "".join(cards_html) if cards_html else '<div class="empty-state">兩份文件文字內容完全一致，未檢測到實質修訂項目。</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8">
  <title>PDF 純文字審查與 AI 總結報告 - {time_str}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    :root {{
      --primary: #0284c7;
      --bg: #f8fafc;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --success: #16a34a;
      --success-bg: #f0fdf4;
      --danger: #dc2626;
      --danger-bg: #fef2f2;
      --warning: #d97706;
      --warning-bg: #fffbeb;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 32px 24px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans TC", sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.6;
    }}
    .container {{ max-width: 1200px; margin: 0 auto; }}
    .header {{
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 24px 30px; margin-bottom: 24px; box-shadow: 0 4px 12px rgba(0,0,0,0.03);
    }}
    .header h1 {{ margin: 0 0 12px; font-size: 24px; color: #0369a1; }}
    .meta-row {{ display: flex; flex-wrap: wrap; gap: 20px; font-size: 14px; color: var(--muted); }}
    .meta-row strong {{ color: var(--text); }}
    .stats-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 14px; margin-bottom: 24px;
    }}
    .stat-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 16px; text-align: center;
    }}
    .stat-val {{ font-size: 28px; font-weight: 700; margin-bottom: 4px; }}
    .stat-lbl {{ font-size: 13px; color: var(--muted); }}
    .card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 12px;
      padding: 24px 28px; margin-bottom: 24px; box-shadow: 0 2px 8px rgba(0,0,0,0.02);
    }}
    .card-title {{ font-size: 18px; font-weight: 700; margin-bottom: 14px; color: #0f172a; }}
    .summary-text {{ font-size: 15px; line-height: 1.7; color: #334155; }}
    .takeaway-list {{ margin: 12px 0 0; padding-left: 20px; color: #1e293b; }}
    .takeaway-list li {{ margin-bottom: 6px; }}
    .diff-card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      margin-bottom: 16px; padding: 18px; box-shadow: 0 1px 4px rgba(0,0,0,0.02);
    }}
    .diff-card-head {{
      display: flex; align-items: center; gap: 12px; margin-bottom: 10px;
      padding-bottom: 8px; border-bottom: 1px solid #f1f5f9; font-size: 13px;
    }}
    .type-tag {{
      padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 700;
    }}
    .tag-modified {{ background: var(--warning-bg); color: var(--warning); border: 1px solid #fde68a; }}
    .tag-added {{ background: var(--success-bg); color: var(--success); border: 1px solid #bbf7d0; }}
    .tag-removed {{ background: var(--danger-bg); color: var(--danger); border: 1px solid #fecaca; }}
    .diff-desc {{
      font-size: 14px; font-weight: 600; color: #1e293b; margin-bottom: 12px;
    }}
    .page-meta {{ color: var(--muted); font-weight: 500; }}
    .sec-badge {{ background: #eff6ff; color: #1d4ed8; padding: 2px 8px; border-radius: 4px; font-weight: 600; }}
    .item-id {{ margin-left: auto; color: #94a3b8; font-family: monospace; font-size: 12px; }}
    .diff-block {{ display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }}
    .diff-pane {{ border-radius: 6px; padding: 12px 14px; font-size: 14px; }}
    .diff-before {{ background: #fff5f5; border: 1px solid #fed7d7; color: #9b2c2c; }}
    .diff-after {{ background: #f0fff4; border: 1px solid #c6f6d5; color: #22543d; }}
    .diff-label {{ font-size: 11px; font-weight: 700; text-transform: uppercase; margin-bottom: 6px; opacity: 0.8; }}
    .empty-state {{ text-align: center; padding: 48px; color: var(--muted); background: var(--card); border-radius: 12px; border: 1px dashed var(--border); }}
    .footer {{ text-align: center; font-size: 12px; color: #94a3b8; margin-top: 36px; padding-top: 16px; border-top: 1px solid var(--border); }}
    @media (max-width: 768px) {{
      .diff-block {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="header">
      <h1>⚡ PDF 純文字審查與 AI 總結報告</h1>
      <div class="meta-row">
        <div>舊版：<strong>{html.escape(before_filename)}</strong></div>
        <div>新版：<strong>{html.escape(after_filename)}</strong></div>
        <div>審查模型：<strong>{html.escape(model)}</strong></div>
        <div>產生時間：<strong>{time_str}</strong></div>
      </div>
    </header>

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-val" style="color: #0284c7;">{len(changes)}</div>
        <div class="stat-lbl">實質修訂條目</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--warning);">{report_data.get('total_modified', 0)}</div>
        <div class="stat-lbl">修改條目</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--success);">{report_data.get('total_added', 0)}</div>
        <div class="stat-lbl">新增條目</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--danger);">{report_data.get('total_removed', 0)}</div>
        <div class="stat-lbl">刪除條目</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: #64748b;">{elapsed}s</div>
        <div class="stat-lbl">審查耗時</div>
      </div>
    </div>

    <section class="card">
      <div class="card-title">📌 AI 全文修訂總結</div>
      <div class="summary-text">{overall}</div>
      {takeaways_section}
    </section>

    <div style="font-size: 18px; font-weight: 700; margin: 24px 0 14px; color: #0f172a;">
      📑 實質修訂清單 ({len(changes)} 項)
    </div>
    {content_html}

    <footer class="footer">
      Generated by PDF Compare Viewer (Pure Text Review Mode)
    </footer>
  </div>
</body>
</html>
"""
