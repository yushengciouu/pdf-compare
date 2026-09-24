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
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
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
    return False


def extract_document_text_blocks(pdf_path: Path) -> list[dict[str, Any]]:
    """
    從 PDF 逐頁提取文字區塊，保留頁碼、座標與文字內容，並清理多餘排版噪聲。
    回傳: [ {"page": int, "text": str, "bbox": tuple}, ... ]
    """
    blocks_result: list[dict[str, Any]] = []
    with fitz.open(pdf_path) as doc:
        for page_idx, page in enumerate(doc, start=1):
            raw_blocks = page.get_text("blocks")
            for b in raw_blocks:
                # b format: (x0, y0, x1, y1, text, block_no, block_type)
                if len(b) >= 5:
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
    m = re.match(r"^((?:Chapter|Section|Table|Figure|Part|第)?\s*\d+(?:[\.\-]\d+)*\b[^\:\.\,\n]{0,30})", text, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return ""


def compare_text_blocks(
    before_blocks: list[dict[str, Any]],
    after_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    比對兩份文件的段落文字流。
    使用 SequenceMatcher 找出相符區塊、新增區塊、刪除區塊及修改區塊。
    """
    before_texts = [b["text"] for b in before_blocks]
    after_texts = [b["text"] for b in after_blocks]

    matcher = SequenceMatcher(None, before_texts, after_texts, autojunk=False)
    opcodes = matcher.get_opcodes()

    changes: list[dict[str, Any]] = []
    item_id = 1

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue

        if tag == "replace":
            # 替換可能是 1 對 1 修改，或是多對多的文字重構
            max_len = max(i2 - i1, j2 - j1)
            for k in range(max_len):
                b_idx = i1 + k if (i1 + k) < i2 else None
                a_idx = j1 + k if (j1 + k) < j2 else None

                if b_idx is not None and a_idx is not None:
                    b_blk = before_blocks[b_idx]
                    a_blk = after_blocks[a_idx]
                    # 檢查是否純粹為格式/大小寫差異
                    if b_blk["text"].strip().lower() == a_blk["text"].strip().lower():
                        continue
                    sec = _find_section_hint(a_blk["text"]) or _find_section_hint(b_blk["text"])
                    changes.append({
                        "id": item_id,
                        "type": "modified",
                        "before_page": b_blk["page"],
                        "after_page": a_blk["page"],
                        "section_hint": sec,
                        "before_text": b_blk["text"],
                        "after_text": a_blk["text"],
                        "description": "",
                    })
                    item_id += 1
                elif b_idx is not None:
                    b_blk = before_blocks[b_idx]
                    changes.append({
                        "id": item_id,
                        "type": "removed",
                        "before_page": b_blk["page"],
                        "after_page": None,
                        "section_hint": _find_section_hint(b_blk["text"]),
                        "before_text": b_blk["text"],
                        "after_text": "",
                        "description": "",
                    })
                    item_id += 1
                elif a_idx is not None:
                    a_blk = after_blocks[a_idx]
                    changes.append({
                        "id": item_id,
                        "type": "added",
                        "before_page": None,
                        "after_page": a_blk["page"],
                        "section_hint": _find_section_hint(a_blk["text"]),
                        "before_text": "",
                        "after_text": a_blk["text"],
                        "description": "",
                    })
                    item_id += 1

        elif tag == "delete":
            for b_idx in range(i1, i2):
                b_blk = before_blocks[b_idx]
                changes.append({
                    "id": item_id,
                    "type": "removed",
                    "before_page": b_blk["page"],
                    "after_page": None,
                    "section_hint": _find_section_hint(b_blk["text"]),
                    "before_text": b_blk["text"],
                    "after_text": "",
                    "description": "",
                })
                item_id += 1

        elif tag == "insert":
            for a_idx in range(j1, j2):
                a_blk = after_blocks[a_idx]
                changes.append({
                    "id": item_id,
                    "type": "added",
                    "before_page": None,
                    "after_page": a_blk["page"],
                    "section_hint": _find_section_hint(a_blk["text"]),
                    "before_text": "",
                    "after_text": a_blk["text"],
                    "description": "",
                })
                item_id += 1

    return changes


def summarize_text_diffs_with_llm(
    changes: list[dict[str, Any]],
    settings: Settings,
) -> tuple[str, list[str]]:
    """
    呼叫 LLM 對純文字段落差異進行結構化總結。
    回傳: (overall_summary, key_takeaways)
    """
    if not changes:
        return "兩份文件文字內容完全一致，未檢測到任何實質文字修訂。", []

    # 組織文字差異清單（避免過長，取代表性片段）
    diff_snippets: list[str] = []
    for c in changes[:80]:
        c_type = c["type"]
        bp = c.get("before_page")
        ap = c.get("after_page")
        page_info = f"[舊版p.{bp} → 新版p.{ap}]" if (bp and ap) else (f"[舊版p.{bp}]" if bp else f"[新版p.{ap}]")
        sec = f" ({c['section_hint']})" if c.get("section_hint") else ""

        if c_type == "modified":
            b_trunc = c["before_text"][:200] + ("..." if len(c["before_text"]) > 200 else "")
            a_trunc = c["after_text"][:200] + ("..." if len(c["after_text"]) > 200 else "")
            diff_snippets.append(f"{page_info}{sec} 修改：\n- 舊：{b_trunc}\n+ 新：{a_trunc}")
        elif c_type == "added":
            a_trunc = c["after_text"][:200] + ("..." if len(c["after_text"]) > 200 else "")
            diff_snippets.append(f"{page_info}{sec} 新增：\n+ 新：{a_trunc}")
        elif c_type == "removed":
            b_trunc = c["before_text"][:200] + ("..." if len(c["before_text"]) > 200 else "")
            diff_snippets.append(f"{page_info}{sec} 刪除：\n- 舊：{b_trunc}")

    diff_body = "\n\n".join(diff_snippets)

    system_prompt = (
        "你是一位專精於文件審查與合約規範比對的專業助手。請針對兩份 PDF 文件的文字修訂內容，"
        "以繁體中文給出清晰專業的總結報告。\n"
        "請嚴格輸出符合以下 JSON 格式的內容，不要包含額外的 Markdown 標籤或說明：\n"
        "{\n"
        '  "overall_summary": "50~100字的大綱總結，涵蓋整份文件的核心變更重點",\n'
        '  "key_takeaways": ["重點修訂條目1", "重點修訂條目2", "重點修訂條目3"]\n'
        "}"
    )

    user_prompt = f"文件文字差異摘要如下（共 {len(changes)} 處段落變更）：\n\n{diff_body}\n\n請以繁體中文產出 JSON 總結："

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    try:
        raw_res = _call_llm(messages, settings)
        raw_res = raw_res.strip()
        # 清理可能的 Markdown 程式碼標記
        if raw_res.startswith("```"):
            raw_res = re.sub(r"^```(?:json)?\n?", "", raw_res)
            raw_res = re.sub(r"\n?```$", "", raw_res).strip()

        data = json.loads(raw_res)
        overall = str(data.get("overall_summary", "")).strip()
        takeaways = [str(x).strip() for x in data.get("key_takeaways", []) if str(x).strip()]
        return overall or "已完成文字差異總結。", takeaways
    except Exception as e:
        logger.warning("LLM summarize pure text diff failed: %s", e)
        return f"偵測到共 {len(changes)} 處文字段落差異（新增 {sum(1 for c in changes if c['type']=='added')} 處、刪除 {sum(1 for c in changes if c['type']=='removed')} 處、修改 {sum(1 for c in changes if c['type']=='modified')} 處）。", []


def run_pure_text_compare(
    before_pdf: Path,
    after_pdf: Path,
    settings: Settings,
) -> dict[str, Any]:
    """執行端到端純文字比對流程。"""
    t0 = time.perf_counter()

    before_blocks = extract_document_text_blocks(before_pdf)
    after_blocks = extract_document_text_blocks(after_pdf)

    changes = compare_text_blocks(before_blocks, after_blocks)
    overall_summary, key_takeaways = summarize_text_diffs_with_llm(changes, settings)

    t1 = time.perf_counter()
    elapsed = round(t1 - t0, 2)

    total_added = sum(1 for c in changes if c["type"] == "added")
    total_removed = sum(1 for c in changes if c["type"] == "removed")
    total_modified = sum(1 for c in changes if c["type"] == "modified")

    return {
        "overall_summary": overall_summary,
        "key_takeaways": key_takeaways,
        "changes": changes,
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
        bp = c.get("before_page")
        ap = c.get("after_page")
        page_info = f"舊版 p.{bp} → 新版 p.{ap}" if (bp and ap) else (f"舊版 p.{bp}（已刪除）" if bp else f"新版 p.{ap}（新增加）")
        sec_info = f'<span class="sec-badge">{html.escape(c["section_hint"])}</span>' if c.get("section_hint") else ""

        body_html = ""
        if c_type == "modified":
            body_html = f'''
            <div class="diff-block">
              <div class="diff-pane diff-before"><div class="diff-label">舊版內容</div><div class="diff-text">{html.escape(c["before_text"])}</div></div>
              <div class="diff-pane diff-after"><div class="diff-label">新版內容</div><div class="diff-text">{html.escape(c["after_text"])}</div></div>
            </div>
            '''
        elif c_type == "added":
            body_html = f'''
            <div class="diff-block">
              <div class="diff-pane diff-after" style="grid-column: span 2;"><div class="diff-label">新增內容</div><div class="diff-text">{html.escape(c["after_text"])}</div></div>
            </div>
            '''
        elif c_type == "removed":
            body_html = f'''
            <div class="diff-block">
              <div class="diff-pane diff-before" style="grid-column: span 2;"><div class="diff-label">刪除內容</div><div class="diff-text">{html.escape(c["before_text"])}</div></div>
            </div>
            '''

        cards_html.append(f'''
        <div class="diff-card diff-card-{c_type}">
          <div class="diff-card-head">
            <span class="type-tag tag-{c_type}">{tag_text}</span>
            <span class="page-meta">{page_info}</span>
            {sec_info}
            <span class="item-id"># {c["id"]}</span>
          </div>
          {body_html}
        </div>
        ''')

    content_html = "".join(cards_html) if cards_html else '<div class="empty-state">兩份文件文字內容完全一致。</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8">
  <title>PDF 純文字比對與 AI 總結報告 - {time_str}</title>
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
      display: flex; align-items: center; gap: 12px; margin-bottom: 12px;
      padding-bottom: 8px; border-bottom: 1px solid #f1f5f9; font-size: 13px;
    }}
    .type-tag {{
      padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 700;
    }}
    .tag-modified {{ background: var(--warning-bg); color: var(--warning); border: 1px solid #fde68a; }}
    .tag-added {{ background: var(--success-bg); color: var(--success); border: 1px solid #bbf7d0; }}
    .tag-removed {{ background: var(--danger-bg); color: var(--danger); border: 1px solid #fecaca; }}
    .page-meta {{ color: var(--muted); font-weight: 500; }}
    .sec-badge {{ background: #f1f5f9; color: #475569; padding: 2px 6px; border-radius: 4px; }}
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
      <h1>⚡ PDF 純文字比對與 AI 總結報告</h1>
      <div class="meta-row">
        <div>舊版：<strong>{html.escape(before_filename)}</strong></div>
        <div>新版：<strong>{html.escape(after_filename)}</strong></div>
        <div>模型：<strong>{html.escape(model)}</strong></div>
        <div>產生時間：<strong>{time_str}</strong></div>
      </div>
    </header>

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-val" style="color: #0284c7;">{len(changes)}</div>
        <div class="stat-lbl">總修訂段落數</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--warning);">{report_data.get('total_modified', 0)}</div>
        <div class="stat-lbl">修改段落</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--success);">{report_data.get('total_added', 0)}</div>
        <div class="stat-lbl">新增段落</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: var(--danger);">{report_data.get('total_removed', 0)}</div>
        <div class="stat-lbl">刪除段落</div>
      </div>
      <div class="stat-card">
        <div class="stat-val" style="color: #64748b;">{elapsed}s</div>
        <div class="stat-lbl">比對耗時</div>
      </div>
    </div>

    <section class="card">
      <div class="card-title">📌 AI 全文修訂總結</div>
      <div class="summary-text">{overall}</div>
      {takeaways_section}
    </section>

    <div style="font-size: 18px; font-weight: 700; margin: 24px 0 14px; color: #0f172a;">
      📑 詳細段落修訂對照清單 ({len(changes)} 項)
    </div>
    {content_html}

    <footer class="footer">
      Generated by PDF Compare Viewer (Pure Text Mode)
    </footer>
  </div>
</body>
</html>
"""
