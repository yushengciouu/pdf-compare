from __future__ import annotations

import html
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

from app.core.config import Settings
from app.services.llm_analyze import _call_llm

logger = logging.getLogger(__name__)


@dataclass
class LineItem:
    page: int
    line_no: int
    text: str
    y0: float
    y1: float


@dataclass
class SectionNode:
    key: str  # 例如 "5.14.2", "5.15.5", "6", "REFERENCES"
    title: str  # 例如 "ENG/Qual Form Engineering Produce Control"
    page: int
    line_no: int
    paragraphs: list[str] = field(default_factory=list)

    @property
    def full_text(self) -> str:
        return " ".join(self.paragraphs).strip()


def _normalize_text(text: str) -> str:
    """清理多餘空白與全半形字元，將換行接合為連續段落。"""
    if not text:
        return ""
    # 去除單詞斷行連接符號 (如 "specifi-\ncation" -> "specification")
    cleaned = re.sub(r"(\w+)-\s*\n\s*(\w+)", r"\1\2", text)
    # 換行替換為單空格
    cleaned = re.sub(r"[\r\n]+", " ", cleaned)
    # 連續空格與全形空格替換為單一空格
    cleaned = re.sub(r"[ \t\u3000]+", " ", cleaned).strip()
    return cleaned


def _normalize_for_match(text: str) -> str:
    """去除所有非英數字與中文字符，僅用於比對實質內容是否相同。"""
    return re.sub(r"[^\w\u4e00-\u9fa5]", "", text).lower()


def extract_document_lines_with_provenance(pdf_path: Path) -> list[LineItem]:
    """
    從 PDF 抽取每一行文字，保留所屬 Page 與全域 Line 編號。
    同時自動統計並排除高頻出現在頁眉（y < 8%）或頁腳（y > 92%）的重複水印與流水號。
    """
    raw_lines: list[tuple[int, str, float, float]] = []

    with fitz.open(pdf_path) as doc:
        for page_idx, page in enumerate(doc, start=1):
            page_h = page.rect.height
            top_threshold = page_h * 0.08
            bottom_threshold = page_h * 0.92

            blocks = page.get_text("blocks")
            for b in blocks:
                # b: (x0, y0, x1, y1, text, block_no, block_type)
                if len(b) >= 5 and b[6] == 0:
                    y0, y1 = b[1], b[3]
                    # 徹底過濾頁首與頁尾邊界區域
                    if y1 <= top_threshold or y0 >= bottom_threshold:
                        continue

                    # 逐行拆分
                    for line in b[4].splitlines():
                        cleaned_line = _normalize_text(line)
                        if cleaned_line:
                            raw_lines.append((page_idx, cleaned_line, y0, y1))

    # 統計全文件重複率高的樣板行（如 "MediaTek Confidential"）
    line_counts = Counter(item[1] for item in raw_lines)
    total_pages = max(1, max((item[0] for item in raw_lines), default=1))
    boilerplate = {
        txt for txt, cnt in line_counts.items()
        if cnt / total_pages >= 0.35 and len(txt) > 3
    }

    result: list[LineItem] = []
    running_line = 1
    for page_idx, line_txt, y0, y1 in raw_lines:
        if line_txt in boilerplate:
            continue
        # 排除純頁碼 (如 "Page 1 of 50", "p. 12", "第 3 頁")
        if re.fullmatch(r"(?:page|p\.?|第)?\s*\d+\s*(?:of|/|共|\s)?\s*\d*(?:頁)?", line_txt, flags=re.IGNORECASE):
            continue

        result.append(LineItem(
            page=page_idx,
            line_no=running_line,
            text=line_txt,
            y0=y0,
            y1=y1,
        ))
        running_line += 1

    return result


def extract_revision_history_clues(pdf_path: Path) -> list[str]:
    """
    從 PDF 前幾頁（通常在 p.1~p.5）偵測並抽取「Version / Revision History」的修訂描述，
    作為後續正文雙向驗證的「候選變更清單」。
    """
    clues: list[str] = []
    with fitz.open(pdf_path) as doc:
        search_pages = min(6, doc.page_count)
        in_history_section = False

        for p_idx in range(search_pages):
            page_text = doc[p_idx].get_text("text")
            lines = page_text.splitlines()

            for line in lines:
                l_strip = line.strip()
                if not l_strip:
                    continue

                if re.search(r"(?:revision|version|document|修訂|版本)\s*(?:history|record|歷程|紀錄|變更)", l_strip, re.IGNORECASE):
                    in_history_section = True
                    continue

                if in_history_section:
                    # 如果遇到下一個大章節標題（如 1.0 Purpose），結束歷程抽取
                    if re.match(r"^1(?:\.0)?\s+[A-Za-z\u4e00-\u9fa5]", l_strip):
                        in_history_section = False
                        break

                    # 抓取包含 Added, Updated, Modified, Removed, 新增, 變更 等關鍵句子
                    if re.search(r"\b(?:added|updated|modified|removed|revised|change|新增|修改|更新|刪除)\b", l_strip, re.IGNORECASE):
                        if len(l_strip) > 8:
                            clues.append(_normalize_text(l_strip))

    # 去重
    unique_clues = []
    seen = set()
    for c in clues:
        norm = _normalize_for_match(c)
        if norm and norm not in seen:
            seen.add(norm)
            unique_clues.append(c)

    return unique_clues[:30]


# 章節標題正則：例如 "5.14.2 ENG/Qual Form...", "5.15.5 Advanced Package", "6. References"
_SECTION_HEADER_RE = re.compile(
    r"^(\d+(?:\.\d+)*)\s+([A-Za-z\u4e00-\u9fa5][^\n\r]{2,80})$"
)

# 無編號之標準關鍵標題
_NAMED_SECTION_RE = re.compile(
    r"^(References|Appendix\s*[A-Z\d]*|Attachment\s*[A-Z\d]*|Exhibit\s*[A-Z\d]*|參考文件|附錄)\s*[:：]?\s*(.*)$",
    re.IGNORECASE,
)


def build_section_tree(lines: list[LineItem]) -> dict[str, SectionNode]:
    """
    將平面的文字行結構化為「章節樹（Section Tree）」。
    以章節編號（如 5.14, 5.14.2, 5.15.5）為 Alignment Key，而非以頁碼為基準。
    """
    sections: dict[str, SectionNode] = {}
    current_sec = SectionNode(
        key="0",
        title="Introduction & Preamble",
        page=lines[0].page if lines else 1,
        line_no=1,
    )
    sections["0"] = current_sec

    current_para_lines: list[str] = []

    def flush_para():
        if current_para_lines:
            para = _normalize_text(" ".join(current_para_lines))
            if para:
                current_sec.paragraphs.append(para)
            current_para_lines.clear()

    def register_section(sec_key: str, sec_title: str, page: int, line_no: int) -> SectionNode:
        """
        註冊新章節節點，避免目錄（TOC）或重複標題直接覆蓋既有正文。
        - 若舊節點為空段落（多為目錄項），以新正文取代
        - 若舊節點已有實際內文，保留舊節點並為新節點分配唯一 key（如 5.1#2）
        """
        node = SectionNode(key=sec_key, title=sec_title, page=page, line_no=line_no)
        existing = sections.get(sec_key)
        if existing is None or not existing.paragraphs:
            sections[sec_key] = node
            return node
        dup = 2
        while f"{sec_key}#{dup}" in sections:
            dup += 1
        unique_key = f"{sec_key}#{dup}"
        node.key = unique_key
        sections[unique_key] = node
        return node

    for item in lines:
        text = item.text.strip()

        # 排除目錄點線行（如 "EXHIBIT 1 Terms and Conditions ....... 31"），避免誤判為正文大章節
        is_toc_line = bool(re.search(r"[.·…]{3,}\s*\d{1,4}\s*$", text))

        # 檢驗是否為章節標題
        m_num = _SECTION_HEADER_RE.match(text) if not is_toc_line else None
        m_named = _NAMED_SECTION_RE.match(text) if (not m_num and not is_toc_line) else None

        if m_num:
            flush_para()
            sec_key = m_num.group(1).strip()
            sec_title = m_num.group(2).strip()
            current_sec = register_section(sec_key, sec_title, item.page, item.line_no)
            continue
        elif m_named:
            flush_para()
            sec_key = m_named.group(1).strip().upper()
            sec_title = m_named.group(2).strip() or sec_key
            current_sec = register_section(sec_key, sec_title, item.page, item.line_no)
            continue

        # 累積段落文字
        current_para_lines.append(text)
        # 若以句號、冒號結尾，則視為段落結束
        if text.endswith((".", "。", ":", "：", ";", "；")):
            flush_para()

    flush_para()
    return sections


def align_and_cross_verify_sections(
    old_sections: dict[str, SectionNode],
    new_sections: dict[str, SectionNode],
    old_full_lines: list[LineItem],
    new_full_lines: list[LineItem],
) -> list[dict[str, Any]]:
    """
    以章節結構樹為基礎（Content-based Alignment），執行雙向正文交叉驗證：
    1. 雙版本皆存在之章節：比對段落內文差異。
    2. 新版獨有之章節：回舊版全文檢驗是否真的「新增」，還是僅「重新編號/搬移」。
    3. 舊版獨有之章節：回新版全文檢驗是否真的「刪除」。
    """
    all_keys = set(old_sections.keys()) | set(new_sections.keys())
    # 依照章節數字層級排序 (如 5.1, 5.2, 5.14, 5.14.1, 5.14.2, 5.14.2#2)
    def parse_key_sort(k: str):
        base, _, dup_str = k.partition("#")
        parts = []
        for p in base.split("."):
            try:
                parts.append(int(p))
            except ValueError:
                parts.append(9999)
        try:
            parts.append(int(dup_str) if dup_str else 0)
        except ValueError:
            parts.append(9999)
        return parts

    sorted_keys = sorted(all_keys, key=parse_key_sort)
    aligned_diffs: list[dict[str, Any]] = []

    # 雙側全文皆以 _normalize_for_match 正規化，避免去空白後的標題永遠比對不到含空白的全文
    old_doc_norm = _normalize_for_match(" ".join(l.text for l in old_full_lines))
    new_doc_norm = _normalize_for_match(" ".join(l.text for l in new_full_lines))

    has_numbered_sections = any(k != "0" for k in all_keys)

    for key in sorted_keys:
        # 若文件有正常章節編號，僅在前言區("0")有足夠實質內文差異時才納入比對；
        # 若整份文件完全無章節編號（如合約/表單），絕不跳過 "0"
        if key == "0" and has_numbered_sections:
            o0 = old_sections.get("0")
            n0 = new_sections.get("0")
            if not o0 or not n0 or (len(o0.paragraphs) == 0 and len(n0.paragraphs) == 0):
                continue

        in_old = key in old_sections
        in_new = key in new_sections

        # Case 1: 兩版皆有此章節 -> 比對內容是否有修訂
        if in_old and in_new:
            old_s = old_sections[key]
            new_s = new_sections[key]

            old_norm = _normalize_for_match(old_s.full_text)
            new_norm = _normalize_for_match(new_s.full_text)

            # 實質內容文字完全相同 -> 無修改，直接略過！
            if old_norm == new_norm:
                continue

            # 檢驗標題是否有改
            title_changed = _normalize_for_match(old_s.title) != _normalize_for_match(new_s.title)

            # 提取具體有差異的段落
            old_paras = old_s.paragraphs
            new_paras = new_s.paragraphs

            matcher = SequenceMatcher(
                None,
                [_normalize_for_match(p) for p in old_paras],
                [_normalize_for_match(p) for p in new_paras],
                autojunk=False,
            )

            diff_snippets = []
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag != "equal":
                    b_sub = " ".join(old_paras[i1:i2])
                    a_sub = " ".join(new_paras[j1:j2])
                    if _normalize_for_match(b_sub) != _normalize_for_match(a_sub):
                        diff_snippets.append((b_sub, a_sub))

            if diff_snippets:
                # 保留同一章節內的多處獨立修改（最多 5 處），避免只取 [0] 漏掉後續修訂
                for b_sub, a_sub in diff_snippets[:5]:
                    aligned_diffs.append({
                        "action": "modified",
                        "section_key": key,
                        "section_title": new_s.title,
                        "old_page": old_s.page,
                        "new_page": new_s.page,
                        "old_line": old_s.line_no,
                        "new_line": new_s.line_no,
                        "old_snippet": b_sub,
                        "new_snippet": a_sub,
                    })
            elif title_changed:
                aligned_diffs.append({
                    "action": "modified",
                    "section_key": key,
                    "section_title": new_s.title,
                    "old_page": old_s.page,
                    "new_page": new_s.page,
                    "old_line": old_s.line_no,
                    "new_line": new_s.line_no,
                    "old_snippet": old_s.title,
                    "new_snippet": new_s.title,
                })

        # Case 2: 新版獨有之章節 -> 驗證是否為新增章節
        elif in_new and not in_old:
            new_s = new_sections[key]
            # 回舊版正規化全文搜尋標題或正文首段，正確區分「重編號/搬移」與「真正新增」
            title_search_norm = _normalize_for_match(new_s.title)[:24]
            body_search_norm = _normalize_for_match(new_s.full_text)[:32]
            found_in_old = (
                (len(title_search_norm) >= 6 and title_search_norm in old_doc_norm)
                or (len(body_search_norm) >= 16 and body_search_norm in old_doc_norm)
            )
            if found_in_old:
                aligned_diffs.append({
                    "action": "renumbered_or_expanded",
                    "section_key": key,
                    "section_title": new_s.title,
                    "old_page": None,
                    "new_page": new_s.page,
                    "old_line": None,
                    "new_line": new_s.line_no,
                    "old_snippet": "舊版中存在相同標題或相似章節內容（可能重新編號）",
                    "new_snippet": new_s.full_text[:300],
                })
            else:
                aligned_diffs.append({
                    "action": "added_section",
                    "section_key": key,
                    "section_title": new_s.title,
                    "old_page": None,
                    "new_page": new_s.page,
                    "old_line": None,
                    "new_line": new_s.line_no,
                    "old_snippet": "",
                    "new_snippet": new_s.full_text[:300],
                })

        # Case 3: 舊版獨有之章節 -> 驗證是否被刪除
        elif in_old and not in_new:
            old_s = old_sections[key]
            title_search_norm = _normalize_for_match(old_s.title)[:24]
            body_search_norm = _normalize_for_match(old_s.full_text)[:32]
            found_in_new = (
                (len(title_search_norm) >= 6 and title_search_norm in new_doc_norm)
                or (len(body_search_norm) >= 16 and body_search_norm in new_doc_norm)
            )
            if not found_in_new:
                aligned_diffs.append({
                    "action": "removed_section",
                    "section_key": key,
                    "section_title": old_s.title,
                    "old_page": old_s.page,
                    "new_page": None,
                    "old_line": old_s.line_no,
                    "new_line": None,
                    "old_snippet": old_s.full_text[:300],
                    "new_snippet": "",
                })

    return aligned_diffs


def synthesize_semantic_report_with_llm(
    aligned_diffs: list[dict[str, Any]],
    revision_clues: list[str],
    settings: Settings,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """
    將經由「章節樹對齊」與「雙向回正文驗證」所確認的實質差異，
    交給 LLM 解讀為具備高度業務意義的結構化修訂報告 (Section + Old + New + Meaning)。
    """
    if not aligned_diffs and not revision_clues:
        return "兩份文件文字結構與各章節內容完全一致，未檢測到任何實質文字修訂。", [], []

    # 組織結構化差異摘要
    evidence_blocks: list[str] = []

    if revision_clues:
        evidence_blocks.append("【新版 Version History（僅供參考之候選線索）】\n" + "\n".join(f"• {c}" for c in revision_clues[:12]))

    diff_lines = []
    for d in aligned_diffs[:60]:
        act = d["action"]
        sec = f"{d['section_key']} {d['section_title']}".strip()
        op = d.get("old_page")
        np = d.get("new_page")
        page_info = f"舊版 p.{op} (Line {d.get('old_line')}) → 新版 p.{np} (Line {d.get('new_line')})" if (op and np) else (f"新版 p.{np} (Line {d.get('new_line')})" if np else f"舊版 p.{op}")

        if act == "added_section":
            diff_lines.append(f"【新增章節】章節: {sec} [{page_info}]\n  新版正文開頭: {d['new_snippet'][:200]}")
        elif act == "removed_section":
            diff_lines.append(f"【刪除章節】章節: {sec} [{page_info}]\n  舊版正文開頭: {d['old_snippet'][:200]}")
        elif act == "modified":
            diff_lines.append(f"【章節內容修訂】章節: {sec} [{page_info}]\n  - 舊版: {d['old_snippet'][:260]}\n  + 新版: {d['new_snippet'][:260]}")
        elif act == "renumbered_or_expanded":
            diff_lines.append(f"【章節編號重組或內容擴充】章節: {sec} [{page_info}]\n  + 新版正文: {d['new_snippet'][:200]}")

    evidence_blocks.append("【經由正文對齊與驗證的實質差異項目】\n" + "\n\n".join(diff_lines))
    prompt_payload = "\n\n".join(evidence_blocks)

    system_prompt = """\
你是一位資深半導體與高科技製造業的「SOP / 作業規範（WI）與品質合約審查專家」。
你的任務是根據「章節對齊與正文交叉驗證後的實質差異」，輸出符合業界規範的高品質變更對照報告。

《分析與解讀準則》
1. 業務意涵（Meaning）至關重要：
   - 不能只寫字串差異（例如不能只輸出 "+ W-333"）。
   - 必須精確寫出業務意義，例如：「章節 5.15.5 引用規範由原先之 F-172，新增要求需同時依照 W-333 執行管制」。
2. 區分「新增章節」與「內容擴充」：
   - 若某章節在舊版完全不存在，才判定為新增章節（如 5.14.2 ENG/Qual Form）。
   - 若某章節在舊版已有基礎規範，新版僅是增加標準格式範例或細項（如 Email title 範例增加 CP/FT 分類），應判定為「既有內容修訂/擴充」，不可草率判定為全新新增。
3. 嚴禁排版噪音：
   - 嚴禁提及頁碼遞移流水帳、空格、全半形標點或換行位置。

請嚴格輸出符合以下 JSON 格式的內容，不要包含 Markdown 代碼塊或任何前導/後贅字：
{
  "overall_summary": "100字以內的高階管理摘要，清楚概述本次版本升級的關鍵核心（如：新增工程貨生產管制章節、擴充參考文件 W-333 及特定作業格式範例）",
  "key_takeaways": [
    "關鍵修訂條目1（包含具體章節與規範代號）",
    "關鍵修訂條目2",
    "關鍵修訂條目3"
  ],
  "changes": [
    {
      "type": "added" | "removed" | "modified",
      "section": "章節編號與完整名稱（例如：5.15.5 Advanced Package）",
      "description": "精準的業務意涵解讀（例如：新增引用作業規範 W-333）",
      "before_text": "舊版原文摘錄（若為新增則填空字串）",
      "after_text": "新版原文摘錄（若為刪除則填空字串）",
      "page_hint": "舊版 p.X → 新版 p.Y 或 新版 p.Y"
    }
  ]
}
"""

    user_prompt = f"以下是文件正文結構化比對與驗證出的實質差異依據：\n\n{prompt_payload}\n\n請以繁體中文產出專業的審查總結 JSON："

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    try:
        raw_res = _call_llm(messages, settings).strip()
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

        return overall or "已完成規範文件結構化比對與業務意涵總結。", takeaways, clean_changes
    except Exception as e:
        logger.warning("LLM semantic report synthesis failed: %s", e)
        # Fallback to aligned diff items if LLM call fails
        clean_changes = []
        for idx, d in enumerate(aligned_diffs[:30], start=1):
            act = "added" if "added" in d["action"] else ("removed" if "removed" in d["action"] else "modified")
            clean_changes.append({
                "id": idx,
                "type": act,
                "section_hint": f"{d['section_key']} {d['section_title']}".strip(),
                "description": f"章節 {d['section_key']} 檢測到實質修訂",
                "before_text": d.get("old_snippet", ""),
                "after_text": d.get("new_snippet", ""),
                "page_hint": f"舊版 p.{d.get('old_page')} → 新版 p.{d.get('new_page')}",
            })
        return f"比對出 {len(aligned_diffs)} 處章節結構變更（LLM 整理超時或格式異常，已回退為直接結構顯示）。", [], clean_changes


def run_pure_text_compare(
    before_pdf: Path,
    after_pdf: Path,
    settings: Settings,
) -> dict[str, Any]:
    """
    執行基於「章節結構樹對齊 + Version History 雙向回正文驗證 + 業務意涵解讀」的端到端純文字比對流程。
    """
    t0 = time.perf_counter()

    # 1. 抽取帶有 Page 與 Line 編號的文字行（自動過濾頁眉/頁腳高頻流水噪聲）
    old_lines = extract_document_lines_with_provenance(before_pdf)
    new_lines = extract_document_lines_with_provenance(after_pdf)

    # 2. 抽取新版的 Revision History 變更線索（作為候選清單種子）
    revision_clues = extract_revision_history_clues(after_pdf)

    # 3. 建立章節樹（以章節編號為 Key，徹底脫鉤頁碼位移）
    old_sections = build_section_tree(old_lines)
    new_sections = build_section_tree(new_lines)

    # 4. 進行章節樹對齊與雙向正文交叉驗證
    aligned_diffs = align_and_cross_verify_sections(
        old_sections, new_sections, old_lines, new_lines
    )

    # 5. LLM 業務意涵深度解讀 (Section + Old + New + Meaning)
    overall_summary, key_takeaways, clean_changes = synthesize_semantic_report_with_llm(
        aligned_diffs, revision_clues, settings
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


def _render_inline_diff_html(before_str: str, after_str: str) -> tuple[str, str]:
    """與前端一致的行內字詞差異高亮（紅底刪除線 / 綠底粗體），供離線純文字 HTML 報告使用。"""
    tok_re = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9._-]+|\s+|[^\s]")
    a = tok_re.findall(before_str)
    b = tok_re.findall(after_str)
    if len(a) * len(b) > 90000:
        return html.escape(before_str), html.escape(after_str)

    sm = SequenceMatcher(None, a, b, autojunk=False)
    b_parts: list[str] = []
    a_parts: list[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            seg = html.escape("".join(a[i1:i2]))
            b_parts.append(seg)
            a_parts.append(seg)
        elif tag == "delete":
            b_parts.append(f'<mark class="diff-del">{html.escape("".join(a[i1:i2]))}</mark>')
        elif tag == "insert":
            a_parts.append(f'<mark class="diff-ins">{html.escape("".join(b[j1:j2]))}</mark>')
        elif tag == "replace":
            b_parts.append(f'<mark class="diff-del">{html.escape("".join(a[i1:i2]))}</mark>')
            a_parts.append(f'<mark class="diff-ins">{html.escape("".join(b[j1:j2]))}</mark>')
    return "".join(b_parts), "".join(a_parts)


def generate_text_diff_html_report(
    before_filename: str,
    after_filename: str,
    report_data: dict[str, Any],
    model_name: str | None = None,
) -> str:
    """產生精美、支援列印與導航的結構化規範審查 HTML 報告。"""
    time_str = time.strftime("%Y-%m-%d %H:%M:%S")
    overall = html.escape(report_data.get("overall_summary", ""))
    takeaways = report_data.get("key_takeaways", [])
    changes = report_data.get("changes", [])
    model = model_name or "LLM 結構化文字模型"
    elapsed = report_data.get("elapsed_seconds", 0.0)

    takeaways_html = "".join(f"<li>{html.escape(t)}</li>" for t in takeaways)
    takeaways_section = f'<ul class="takeaway-list">{takeaways_html}</ul>' if takeaways else ""

    cards_html = []
    for c in changes:
        c_type = c["type"]
        tag_text = "修改" if c_type == "modified" else ("新增" if c_type == "added" else "刪除")
        page_info = html.escape(c.get("page_hint", ""))
        sec_info = f'<span class="sec-badge">{html.escape(c["section_hint"])}</span>' if c.get("section_hint") else ""
        desc_info = f'<div class="diff-desc"><span class="meaning-lbl">【實質修訂意涵】</span>{html.escape(c["description"])}</div>' if c.get("description") else ""

        body_html = ""
        b_txt = c.get("before_text", "").strip()
        a_txt = c.get("after_text", "").strip()

        if b_txt or a_txt:
            if c_type == "modified":
                b_html, a_html = _render_inline_diff_html(b_txt, a_txt)
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-before"><div class="diff-label">舊版原文依據</div><div class="diff-text">{b_html}</div></div>
                  <div class="diff-pane diff-after"><div class="diff-label">新版原文依據</div><div class="diff-text">{a_html}</div></div>
                </div>
                '''
            elif c_type == "added":
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-after" style="grid-column: span 2;"><div class="diff-label">新版新增規範內容</div><div class="diff-text">{html.escape(a_txt)}</div></div>
                </div>
                '''
            elif c_type == "removed":
                body_html = f'''
                <div class="diff-block">
                  <div class="diff-pane diff-before" style="grid-column: span 2;"><div class="diff-label">舊版廢除/刪除內容</div><div class="diff-text">{html.escape(b_txt)}</div></div>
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

    content_html = "".join(cards_html) if cards_html else '<div class="empty-state">兩份文件文字結構與各章節內容完全一致，未檢測到實質修訂項目。</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8">
  <title>SOP / WI 結構化審查與 AI 變更報告 - {time_str}</title>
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
      margin-bottom: 16px; padding: 20px; box-shadow: 0 1px 4px rgba(0,0,0,0.02);
    }}
    .diff-card-head {{
      display: flex; align-items: center; gap: 12px; margin-bottom: 12px;
      padding-bottom: 8px; border-bottom: 1px solid #f1f5f9; font-size: 13px;
    }}
    .type-tag {{
      padding: 3px 9px; border-radius: 4px; font-size: 12px; font-weight: 700;
    }}
    .tag-modified {{ background: var(--warning-bg); color: var(--warning); border: 1px solid #fde68a; }}
    .tag-added {{ background: var(--success-bg); color: var(--success); border: 1px solid #bbf7d0; }}
    .tag-removed {{ background: var(--danger-bg); color: var(--danger); border: 1px solid #fecaca; }}
    .meaning-lbl {{ color: #0369a1; font-weight: 700; margin-right: 4px; }}
    .diff-desc {{
      font-size: 15px; font-weight: 600; color: #1e293b; margin-bottom: 14px; line-height: 1.5;
    }}
    .page-meta {{ color: var(--muted); font-weight: 600; font-size: 12px; }}
    .sec-badge {{ background: #eff6ff; color: #1d4ed8; padding: 3px 10px; border-radius: 4px; font-weight: 700; font-size: 13px; }}
    .item-id {{ margin-left: auto; color: #94a3b8; font-family: monospace; font-size: 12px; }}
    .diff-block {{ display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }}
    .diff-pane {{ border-radius: 6px; padding: 12px 14px; font-size: 13px; }}
    .diff-before {{ background: #fff5f5; border: 1px solid #fed7d7; color: #9b2c2c; }}
    .diff-after {{ background: #f0fff4; border: 1px solid #c6f6d5; color: #22543d; }}
    .diff-label {{ font-size: 11px; font-weight: 800; text-transform: uppercase; margin-bottom: 6px; opacity: 0.8; }}
    .diff-text {{ white-space: pre-wrap; word-break: break-word; }}
    mark.diff-del {{ background: #fecaca; color: #7f1d1d; padding: 0 2px; border-radius: 2px; text-decoration: line-through; }}
    mark.diff-ins {{ background: #bbf7d0; color: #14532d; padding: 0 2px; border-radius: 2px; font-weight: 600; }}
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
      <h1>📑 SOP / WI 結構化審查與 AI 變更報告</h1>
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
      📑 結構化修訂清單 ({len(changes)} 項)
    </div>
    {content_html}

    <footer class="footer">
      Generated by PDF Compare Viewer (Structured Document Alignment Mode)
    </footer>
  </div>
</body>
</html>
"""
