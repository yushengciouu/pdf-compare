"""
文字層與視覺混合差異標記服務

流程：
1. 優先使用 LLM 輸出的精確原文引用欄位（before_quote / after_quote）
2. 若模型未提供 quote，退回清理後的 regex 從 description 提取關鍵詞
3. 在同一開啟的 fitz.Document 上執行多策略文字搜尋（精確 → 橫線容錯 → 忽略空白 → 子詞降級）
4. Diff-Aware 位置過濾：同頁出現多次的詞，排除前後版同位置未變動的命中，並優先鎖定對應改動位置
5. 方框後處理：加內距（不壓字）、同行相鄰合併、重疊去重，並附上 change_index 供前端互動連動
6. 視覺差異 Fallback：若為掃描頁或圖表修改導致文字搜尋為空，自動退回 OpenCV 區塊差異標記
"""

from __future__ import annotations

import re
from pathlib import Path

import fitz  # PyMuPDF

# 匹配 "舊文字 → 新文字" 格式（支援中文箭頭 → 和 ASCII ->）
_ARROW_RE = re.compile(r"(.+?)\s*(?:→|->)\s*(.+)")

# 匹配「從/由 X 修改為/移至/遞移至 Y」格式
_FROM_TO_RE = re.compile(
    r"(?:從|由)\s*(.+?)\s*(?:修改為|變更為|更新為|改為|調整為|取代為|替換為|更換為|修正為|改成|改成了|更名為|變更成|寫成|移至|遞移至|頁移至|調整至)\s*(.+)"
)

# 支援各種引號/書名號包裹的修改格式（不包含圓括號，避免抓到補充說明）
_QUOTED_CHANGE_RE = re.compile(
    r'(?:[「『"\'【［《])(.+?)(?:[」』"\'】］》])'
    r'\s*(?:修改為|變更為|更新為|改為|調整為|取代為|替換為|更換為|修正為|調整至|遞移至|頁移至|改成|改成了|更名為|變更成|寫成|→|->)\s*'
    r'(?:[「『"\'【［《])(.+?)(?:[」』"\'】］》])'
)

# 更廣譜的「A 修改為 B」格式（不限前綴）
_DIRECT_CHANGE_RE = re.compile(
    r'(.+?)\s*(?:修改為|變更為|更新為|改為|調整為|取代為|替換為|更換為|修正為|調整至|遞移至|頁移至|改成|改成了|更名為|變更成|寫成)\s*(.+)'
)

# 抓取單側引號內的內容（刻意排除圓括號 () / （），避免把補充說明誤當搜尋詞）
_ANY_QUOTES_RE = re.compile(
    r'["\'「『【《]([^"\'「」『』【】《》]{2,80})["\'」』】》]'
)

# 最短搜尋字串長度（英文/數字至少 3，中文字放寬至 2）
_MIN_SEARCH_LEN = 3

# 可直接在 PDF 文字層搜尋到的實體模式
_ENTITY_RE = re.compile(
    r'\bF-\d{3,4}\b'                     # 表單 ID：F-180, F-181
    r'|Table\s+\d+[-.]?\d*'              # 表格參照：Table 5-2, Table 4-1
    r'|Figure\s+\d+[-.]?\d*'             # 圖表參照：Figure 5-2, Figure 1-3
    r'|\b\d+\.\d+(?:\.\d+)*\b'           # 節號：5.12, 5.5.6, 5.4.2
    r'|\b[A-Z]{2,}[-_]\d{3,}'            # 料號/代號：W-317, MTK-123
    r'|\b[A-Z]{2,4}\b(?=\s*\()'          # 大寫縮寫後面緊跟括號說明：AST (Assembly test)
    , re.IGNORECASE,
)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _is_valid_search_term(term: str) -> bool:
    """
    判斷搜尋詞是否有效。
    - 含中文字：長度 >= 2 即有效
    - 純英數/符號：長度 >= 3，或含數字+單位/符號（如 "85°C", "v2" 等長度 >= 2）
    """
    if not term:
        return False
    term = term.strip()
    if not term:
        return False
    if _has_cjk(term):
        return len(term) >= 2
    if len(term) >= _MIN_SEARCH_LEN:
        return True
    # 允許 2 字元且包含數字的精確數值（例如 "12", "v2"）
    if len(term) == 2 and any(ch.isdigit() for ch in term):
        return True
    return False


def _clean_bilingual_or_page_indicator(term: str) -> str:
    """清理頁碼提示與常見描述前綴。"""
    if not term:
        return ""
    term = re.sub(
        r'[\(（]\s*(?:頁\s*碼\s*\d*|第\s*\d+\s*頁|page\s*\d+)\s*[\)）]',
        '',
        term,
        flags=re.IGNORECASE,
    )
    term = re.sub(
        r'^(?:目錄|圖表清單|List of Figures|List of Tables|版本歷史紀錄)?'
        r'(?:新增了?|刪除了?|移除了?|修改了?|更名為?|調整為?|更新為?|修正為?|變更為?|章節|：|:|\s+)*',
        '',
        term,
        flags=re.IGNORECASE,
    )
    return term.strip()


def _extract_english_subsegment(term: str) -> str | None:
    """
    從中英混合字串中提取最長的英數字/符號短語，僅作為「完整字串搜不到」時的降級備用，
    不再取代原始完整中文詞。
    """
    if not term or not _has_cjk(term):
        return None
    matches = re.findall(r'\b[a-zA-Z0-9\._\-]{3,}(?:\s+[a-zA-Z0-9\._\-]{2,})*\b', term)
    if not matches:
        return None
    best = max(matches, key=len).strip()
    if len(best) >= 4 and best != term:
        return best
    return None


def _clean_extracted_term(term: str) -> str:
    """清理提取出的 before/after 搜尋詞。"""
    if not term:
        return ""
    term = term.strip().strip("'\"`「」『』【】（）()［］[]{}<>《》 ")
    if "：" in term:
        term = term.split("：")[-1].strip()
    if ":" in term and not re.match(r"^[A-Za-z0-9_-]+:\d+", term):
        term = term.split(":")[-1].strip()
    prepositions = re.split(r"^(?:從|由|將)\s*", term)
    if len(prepositions) > 1:
        term = prepositions[-1].strip()
    return term.strip("'\"`「」『』【】（）()［］[]{}<>《》 ")


def _clean_extracted_after(term: str) -> str:
    """清理 after 關鍵詞：去除結尾標點、括號補充與誤納入的動詞。"""
    term = _clean_extracted_term(term)
    term = re.split(r"[,，。;；（(\n]", term)[0].strip()
    term = re.sub(
        r"^(?:列出|新增|改為|更新為|調整為|修正為|變更為)\s*",
        "",
        term,
    ).strip()
    return term.strip("'\"`「」『』【】（）()［］[]{}<>《》 ")


def _clean_term(term: str) -> str:
    """對 added/removed 單側詞進行兜底清理，保留完整中文。"""
    if not term:
        return ""
    term = term.strip("'\"`「」『』【】（）()［］[]{}<>《》 ")
    m = _ENTITY_RE.search(term)
    if m and len(term) < 15 and not _has_cjk(term):
        return m.group().strip()
    return term


def _extract_list_terms(desc: str) -> list[str]:
    """從並列清單中提取搜尋項目。"""
    terms: list[str] = []
    list_parts = re.split(r"(?:包含|包括|像是|分別為|例如|：|:)", desc, maxsplit=1)
    target_str = list_parts[1] if len(list_parts) > 1 else list_parts[0]

    slash_nums = re.findall(r"\b\d+\.\d+(?:\.\d+)*\b", target_str)
    for num in slash_nums:
        if len(num) >= 2 and num not in terms:
            terms.append(num)

    raw_splits = re.split(
        r"[、，,;；]|(?:(?:\s+and\s+)|(?:\s+or\s+)|及|與|以及|\s+&\s+)",
        target_str,
    )
    for split_item in raw_splits:
        split_item = split_item.strip()
        if not split_item:
            continue
        cleaned = _clean_extracted_after(split_item)
        cleaned = re.sub(
            r"\s*(?:描述修改|描述|說明|報告|內容|修訂|變更|修改|更名|紀錄|記錄)$",
            "",
            cleaned,
        ).strip()
        cleaned = _clean_extracted_term(cleaned)
        if _is_valid_search_term(cleaned) and cleaned not in terms:
            terms.append(cleaned)
        else:
            m = _ENTITY_RE.search(cleaned)
            if m:
                entity_val = m.group().strip()
                if entity_val not in terms:
                    terms.append(entity_val)

    return terms


def _extract_search_terms(change: dict) -> tuple[list[str], list[str]]:
    """
    從 change dict 提取 (before_terms, after_terms)。
    1. 優先採用 LLM 輸出的 before_quote / after_quote（精確原文）
    2. 未提供 quote 時，退回 regex 解析 description
    """
    change_type = change.get("type", "modified")
    b_quote = (change.get("before_quote") or "").strip()
    a_quote = (change.get("after_quote") or "").strip()

    if b_quote or a_quote:
        before_q: list[str] = []
        after_q: list[str] = []
        if change_type == "added":
            cand = a_quote or b_quote
            if _is_valid_search_term(cand):
                after_q.append(cand)
        elif change_type == "removed":
            cand = b_quote or a_quote
            if _is_valid_search_term(cand):
                before_q.append(cand)
        else:
            if _is_valid_search_term(b_quote):
                before_q.append(b_quote)
            if _is_valid_search_term(a_quote):
                after_q.append(a_quote)
        if before_q or after_q:
            return before_q, after_q

    before_raw, after_raw = _extract_search_terms_from_description(change)

    final_before: list[str] = []
    for t in before_raw:
        t = t.strip()
        if _is_valid_search_term(t) and t not in final_before:
            final_before.append(t)

    final_after: list[str] = []
    for t in after_raw:
        t = t.strip()
        if _is_valid_search_term(t) and t not in final_after:
            final_after.append(t)

    return final_before, final_after


def _extract_search_terms_from_description(change: dict) -> tuple[list[str], list[str]]:
    """
    Regex 備援：當 LLM 未回傳 before_quote / after_quote 時，從 description 解析搜尋詞。
    """
    desc = change.get("description", "")
    change_type = change.get("type", "modified")
    desc = _clean_bilingual_or_page_indicator(desc)

    if not desc:
        return [], []

    # 快捷路徑：純英文且不含箭頭/修改結構
    if not _has_cjk(desc) and len(desc) >= 4 and not _ARROW_RE.search(desc):
        if change_type == "added":
            return [], [desc]
        if change_type == "removed":
            return [desc], []
        return [desc], [desc]

    # 1. modified / replaced：優先匹配明確的雙側「舊 → 新」結構（避免被單側引號搶先誤抓）
    if change_type in ("modified", "replaced", "version", "reorder"):
        m = _QUOTED_CHANGE_RE.search(desc)
        if m:
            before = _clean_extracted_term(m.group(1))
            after = _clean_extracted_after(m.group(2))
            if _is_valid_search_term(before) or _is_valid_search_term(after):
                return ([before] if _is_valid_search_term(before) else []), (
                    [after] if _is_valid_search_term(after) else []
                )

        m = _FROM_TO_RE.search(desc)
        if m:
            before = _clean_extracted_term(m.group(1))
            after = _clean_extracted_after(m.group(2))
            is_page_num = re.fullmatch(r"\d{1,3}\s*頁?", before) and re.fullmatch(
                r"\d{1,3}\s*頁?", after
            )
            if not is_page_num and (
                _is_valid_search_term(before) or _is_valid_search_term(after)
            ):
                return ([before] if _is_valid_search_term(before) else []), (
                    [after] if _is_valid_search_term(after) else []
                )

        m = _ARROW_RE.search(desc)
        if m:
            before = _clean_extracted_term(m.group(1))
            after = _clean_extracted_after(m.group(2))
            if _is_valid_search_term(before) or _is_valid_search_term(after):
                return ([before] if _is_valid_search_term(before) else []), (
                    [after] if _is_valid_search_term(after) else []
                )

        m = _DIRECT_CHANGE_RE.search(desc)
        if m:
            before = _clean_extracted_term(m.group(1))
            after = _clean_extracted_after(m.group(2))
            is_page_num = re.fullmatch(r"\d{1,3}\s*頁?", before) and re.fullmatch(
                r"\d{1,3}\s*頁?", after
            )
            if not is_page_num and (
                _is_valid_search_term(before) or _is_valid_search_term(after)
            ):
                return ([before] if _is_valid_search_term(before) else []), (
                    [after] if _is_valid_search_term(after) else []
                )

    # 2. 引號擷取（僅引號，不含圓括號）
    quoted_matches = _ANY_QUOTES_RE.findall(desc)
    if quoted_matches:
        cleaned_quotes = [q.strip() for q in quoted_matches if _is_valid_search_term(q)]
        if cleaned_quotes:
            if change_type == "added":
                return [], cleaned_quotes
            if change_type == "removed":
                return cleaned_quotes, []
            if len(cleaned_quotes) >= 2:
                return [cleaned_quotes[0]], [cleaned_quotes[-1]]
            return [cleaned_quotes[0]], [cleaned_quotes[0]]

    # 3. 並列清單式（added / removed）
    if change_type in ("added", "removed") and any(
        sep in desc for sep in ("、", "包含", "包括", " and ", " & ")
    ):
        items = _extract_list_terms(desc)
        if items:
            return ([], items) if change_type == "added" else (items, [])

    # 4. 實體 regex 兜底
    entities = [e.strip() for e in _ENTITY_RE.findall(desc) if _is_valid_search_term(e)]
    if entities:
        if change_type == "added":
            return [], entities
        if change_type == "removed":
            return entities, []
        return entities, entities

    # 5. 最終兜底：移除動詞前綴後取主片段
    clean = re.sub(
        r"^(?:新增了?|刪除了?|移除了?|增加了?|添加了?|補充了?)[：:：\s]*",
        "",
        desc,
    ).strip()
    clean = re.split(r"[（(,，：:]", clean)[0].strip()
    clean = re.sub(
        r"\s*(?:規範|說明|定義|內容|資訊|流程|程序|標準|要求|設定)$",
        "",
        clean,
    ).strip()
    snippet = _clean_term(clean[:60].strip())
    if _is_valid_search_term(snippet):
        if change_type == "removed":
            return [snippet], []
        if change_type == "added":
            return [], [snippet]

    return [], []


def _search_rects_in_page(page: fitz.Page, text: str) -> list[fitz.Rect]:
    """
    在已開啟的 fitz.Page 中搜尋 text，回傳 PDF 座標系的 fitz.Rect 清單。
    搜尋策略依精確度遞減：
    1. 原始正規化字串
    2. 橫線字元容錯（- / – / —）
    3. 忽略空白（TEXT_INHIBIT_SPACES）
    4. 若為中英混合，嘗試提取英文子片段
    5. 漸進縮短詞數 / 取前 30 字
    """
    if not text or not _is_valid_search_term(text):
        return []

    normalized = re.sub(r"\s+", " ", text).strip()

    # 1. 精確搜尋
    rects = page.search_for(normalized)

    # 2. 橫線容錯
    if not rects and any(dash in normalized for dash in ("-", "–", "—")):
        for dash in ("-", "–", "—"):
            alt = re.sub(r"[-–—]", dash, normalized)
            if alt != normalized:
                rects = page.search_for(alt)
                if rects:
                    break

    # 3. 忽略空白差異
    if not rects:
        try:
            rects = page.search_for(normalized, flags=fitz.TEXT_INHIBIT_SPACES)
        except Exception:
            pass

    # 4. 中英混合降級（僅當完整詞搜不到時才退回英文子段）
    if not rects:
        eng_sub = _extract_english_subsegment(normalized)
        if eng_sub and _is_valid_search_term(eng_sub):
            rects = page.search_for(eng_sub)

    # 5. 漸進縮短詞數（針對 LLM 引用略長於單行或 PDF 斷行）
    if not rects and len(normalized) > 10:
        words = normalized.split()
        for n_words in range(len(words) - 1, 1, -1):
            shorter = " ".join(words[:n_words])
            if _is_valid_search_term(shorter):
                rects = page.search_for(shorter)
                if rects:
                    break

    # 6. 超長句取前段或後段（處理跨行斷詞）
    if not rects and len(normalized) > 24:
        rects = page.search_for(normalized[:24].strip())
    if not rects and len(normalized) > 24:
        rects = page.search_for(normalized[-24:].strip())

    return rects or []


def _rect_center_norm(r: fitz.Rect, page_w: float, page_h: float) -> tuple[float, float]:
    return (
        ((r.x0 + r.x1) * 0.5) / max(page_w, 1.0),
        ((r.y0 + r.y1) * 0.5) / max(page_h, 1.0),
    )


def _filter_diff_aware_rects(
    rects: list[fitz.Rect],
    page: fitz.Page,
    term: str,
    other_page: fitz.Page | None,
    counterpart_rects: list[fitz.Rect] | None = None,
) -> list[fitz.Rect]:
    """
    Diff-Aware 過濾器：
    1. 若同一詞在頁面出現多次（len(rects) > 1），檢查另一版頁面在相同相對位置
       是否也存在一模一樣的詞；若是，代表該位置「沒有變動」，予以排除。
    2. 若為替換（modified）且對側有找到新/舊詞的座標，進一步優先保留
       與對側改動位置垂直座標相近的命中（解決表格/數值同頁重複出現的誤標）。
    """
    if len(rects) <= 1:
        return rects

    pw, ph = page.rect.width, page.rect.height
    filtered = rects

    # 步驟 1：排除前後版同位置完全相同的未變動命中
    if other_page is not None:
        other_same = _search_rects_in_page(other_page, term)
        if other_same:
            opw, oph = other_page.rect.width, other_page.rect.height
            other_centers = [_rect_center_norm(or_, opw, oph) for or_ in other_same]
            changed_only: list[fitz.Rect] = []
            for r in filtered:
                cx, cy = _rect_center_norm(r, pw, ph)
                is_same_spot = any(
                    abs(cx - ocx) <= 0.04 and abs(cy - ocy) <= 0.03
                    for ocx, ocy in other_centers
                )
                if not is_same_spot:
                    changed_only.append(r)
            if changed_only:
                filtered = changed_only

    # 步驟 2：若仍有多處命中，且有對側改動座標，優先鎖定垂直座標最接近的候選
    if len(filtered) > 1 and counterpart_rects and other_page is not None:
        opw, oph = other_page.rect.width, other_page.rect.height
        cp_centers = [_rect_center_norm(cr, opw, oph) for cr in counterpart_rects]
        near_counterpart: list[fitz.Rect] = []
        for r in filtered:
            cx, cy = _rect_center_norm(r, pw, ph)
            if any(abs(cy - ocy) <= 0.12 and abs(cx - ocx) <= 0.35 for ocx, ocy in cp_centers):
                near_counterpart.append(r)
        if near_counterpart:
            filtered = near_counterpart

    # 步驟 3：防止極端短詞洗版（例如過濾後仍有 > 8 處命中，只取最具代表性的前 6 處）
    if len(filtered) > 8:
        filtered = filtered[:6]

    return filtered


def _rects_to_boxes(
    rects: list[fitz.Rect],
    page: fitz.Page,
    dpi: float,
    box_type: str,
    text_before: str,
    text_after: str,
    change_index: int,
    source: str = "text",
) -> list[dict]:
    """將 fitz.Rect 換算成帶內距（padding）的像素座標框，避免框線緊貼或壓到字體。"""
    scale = dpi / 72.0
    max_w = max(1, int(round(page.rect.width * scale)))
    max_h = max(1, int(round(page.rect.height * scale)))
    pad_x = max(2, int(round(2.0 * scale)))
    pad_y = max(1, int(round(1.5 * scale)))

    boxes: list[dict] = []
    for r in rects:
        x0 = max(0, int(round(r.x0 * scale)) - pad_x)
        y0 = max(0, int(round(r.y0 * scale)) - pad_y)
        x1 = min(max_w, int(round(r.x1 * scale)) + pad_x)
        y1 = min(max_h, int(round(r.y1 * scale)) + pad_y)
        boxes.append(
            {
                "x": x0,
                "y": y0,
                "w": max(6, x1 - x0),
                "h": max(6, y1 - y0),
                "type": box_type,
                "text_before": text_before,
                "text_after": text_after,
                "change_index": change_index,
                "source": source,
            }
        )
    return boxes


def _box_iou_and_containment(a: dict, b: dict) -> tuple[float, float]:
    ax1, ay1, ax2, ay2 = a["x"], a["y"], a["x"] + a["w"], a["y"] + a["h"]
    bx1, by1, bx2, by2 = b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0, 0.0
    area_a = max(1, a["w"] * a["h"])
    area_b = max(1, b["w"] * b["h"])
    union = area_a + area_b - inter
    iou = inter / max(1, union)
    containment = inter / min(area_a, area_b)
    return iou, containment


def _postprocess_boxes(boxes: list[dict], dpi: float) -> list[dict]:
    """
    方框後處理：
    1. 合併同 change_index、同 type、且在同一水平行相鄰/重疊的碎片框
    2. 去除高度重疊（IoU >= 0.65 或被包含 >= 0.85）的重複框，避免 SVG 疊色混濁
    """
    if len(boxes) <= 1:
        return boxes

    scale = dpi / 72.0
    max_h_gap = max(6, int(round(6.0 * scale)))

    # 步驟 1：依 (change_index, type, y, x) 排序並合併同行相鄰框
    sorted_boxes = sorted(
        boxes,
        key=lambda b: (
            b.get("change_index") if b.get("change_index") is not None else -1,
            b["type"],
            b["y"],
            b["x"],
        ),
    )

    merged: list[dict] = []
    for box in sorted_boxes:
        if not merged:
            merged.append(dict(box))
            continue
        prev = merged[-1]
        same_group = (
            prev.get("change_index") == box.get("change_index")
            and prev["type"] == box["type"]
            and prev.get("source") == box.get("source")
        )
        if same_group:
            # 檢查垂直重疊比例（是否在同一行）
            v_overlap = min(prev["y"] + prev["h"], box["y"] + box["h"]) - max(
                prev["y"], box["y"]
            )
            min_h = max(1, min(prev["h"], box["h"]))
            h_gap = box["x"] - (prev["x"] + prev["w"])
            if v_overlap >= 0.5 * min_h and -max_h_gap <= h_gap <= max_h_gap:
                nx1 = min(prev["x"], box["x"])
                ny1 = min(prev["y"], box["y"])
                nx2 = max(prev["x"] + prev["w"], box["x"] + box["w"])
                ny2 = max(prev["y"] + prev["h"], box["y"] + box["h"])
                prev["x"] = nx1
                prev["y"] = ny1
                prev["w"] = nx2 - nx1
                prev["h"] = ny2 - ny1
                continue
        merged.append(dict(box))

    # 步驟 2：跨項目重疊去重（保留面積較大或先出現的）
    deduped: list[dict] = []
    for box in sorted(merged, key=lambda b: -(b["w"] * b["h"])):
        is_dup = False
        for kept in deduped:
            iou, containment = _box_iou_and_containment(box, kept)
            if iou >= 0.65 or (containment >= 0.85 and box["type"] == kept["type"]):
                is_dup = True
                break
        if not is_dup:
            deduped.append(box)

    # 恢復由上到下、由左到右的閱讀順序
    deduped.sort(key=lambda b: (b["y"], b["x"]))
    return deduped


def _compute_visual_fallback_boxes(
    before_png: Path | None,
    after_png: Path | None,
    dpi: float,
    fallback_desc: str,
    change_index: int,
) -> tuple[list[dict], list[dict]]:
    """
    視覺差異 Fallback（P3）：
    當掃描檔、流程圖或純圖片變更導致文字層搜尋結果為空時，
    使用輕量 OpenCV 像素差異找出主要變更區塊，避免畫面完全沒有標記框。
    """
    if not before_png or not after_png or not before_png.exists() or not after_png.exists():
        return [], []

    try:
        import cv2
        import numpy as np
    except Exception:
        return [], []

    img_a = cv2.imread(str(before_png), cv2.IMREAD_GRAYSCALE)
    img_b = cv2.imread(str(after_png), cv2.IMREAD_GRAYSCALE)
    if img_a is None or img_b is None:
        return [], []

    h_a, w_a = img_a.shape[:2]
    h_b, w_b = img_b.shape[:2]
    common_w, common_h = min(w_a, w_b), min(h_a, h_b)
    if common_w < 10 or common_h < 10:
        return [], []

    ga = cv2.GaussianBlur(
        cv2.resize(img_a, (common_w, common_h), interpolation=cv2.INTER_AREA), (3, 3), 0
    )
    gb = cv2.GaussianBlur(
        cv2.resize(img_b, (common_w, common_h), interpolation=cv2.INTER_AREA), (3, 3), 0
    )

    # 微小平移對齊（限制最大偏移量避免誤對齊）
    try:
        shift, _ = cv2.phaseCorrelate(ga.astype(np.float32), gb.astype(np.float32))
        dx, dy = shift
        if abs(dx) <= common_w * 0.08 and abs(dy) <= common_h * 0.08:
            mat = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
            gb = cv2.warpAffine(
                gb, mat, (common_w, common_h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
            )
    except Exception:
        pass

    signed = ga.astype(np.int16) - gb.astype(np.int16)
    added_mask = (signed > 28).astype(np.uint8) * 255
    removed_mask = (signed < -28).astype(np.uint8) * 255

    k_small = np.ones((3, 3), np.uint8)
    added_mask = cv2.morphologyEx(added_mask, cv2.MORPH_OPEN, k_small)
    removed_mask = cv2.morphologyEx(removed_mask, cv2.MORPH_OPEN, k_small)

    # 適度膨脹以把相鄰文字/圖形碎片聚合成整齊區塊
    scale = dpi / 72.0
    k_group = max(5, int(round(7 * scale)))
    group_kernel = np.ones((k_group, k_group), np.uint8)
    union = cv2.bitwise_or(added_mask, removed_mask)
    grouped = cv2.dilate(union, group_kernel, iterations=1)

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
    min_area = max(35, int(round(50 * scale * scale)))
    max_page_area = common_w * common_h * 0.55  # 忽略超過半頁的整頁位移雜訊

    raw_regions: list[tuple[int, int, int, int, int, str]] = []
    for i in range(1, num_labels):
        x, y, w, h, area = stats[i]
        if area < min_area or (w * h) > max_page_area:
            continue
        comp = labels == i
        a_cnt = int(np.count_nonzero(added_mask[comp]))
        r_cnt = int(np.count_nonzero(removed_mask[comp]))
        if a_cnt == 0 and r_cnt == 0:
            continue
        if r_cnt > a_cnt * 2:
            btype = "removed"
        elif a_cnt > r_cnt * 2:
            btype = "added"
        else:
            btype = "replaced"
        raw_regions.append((area, int(x), int(y), int(w), int(h), btype))

    # 依面積排序，最多取前 8 個最顯著區塊，避免視覺雜訊洗版
    raw_regions.sort(key=lambda r: -r[0])
    raw_regions = raw_regions[:8]

    sx_a, sy_a = w_a / common_w, h_a / common_h
    sx_b, sy_b = w_b / common_w, h_b / common_h

    before_boxes: list[dict] = []
    after_boxes: list[dict] = []
    label = f"[視覺差異] {fallback_desc}" if fallback_desc else "[視覺差異區塊]"

    for _area, x, y, w, h, btype in raw_regions:
        if btype in ("removed", "replaced"):
            before_boxes.append(
                {
                    "x": int(round(x * sx_a)),
                    "y": int(round(y * sy_a)),
                    "w": max(8, int(round(w * sx_a))),
                    "h": max(8, int(round(h * sy_a))),
                    "type": btype,
                    "text_before": label,
                    "text_after": "",
                    "change_index": change_index,
                    "source": "visual",
                }
            )
        if btype in ("added", "replaced"):
            after_boxes.append(
                {
                    "x": int(round(x * sx_b)),
                    "y": int(round(y * sy_b)),
                    "w": max(8, int(round(w * sx_b))),
                    "h": max(8, int(round(h * sy_b))),
                    "type": btype,
                    "text_before": "",
                    "text_after": label,
                    "change_index": change_index,
                    "source": "visual",
                }
            )

    return before_boxes, after_boxes


def search_changes_boxes(
    before_pdf: Path,
    after_pdf: Path,
    before_page_index: int,
    after_page_index: int,
    changes: list[dict],
    dpi: float = 96.0,
    state: str = "paired",
    before_png: Path | None = None,
    after_png: Path | None = None,
) -> dict:
    """
    根據 LLM changes 清單，在 before/after PDF 頁面搜尋差異位置。

    state:
      - "paired"  : before + after 都搜尋（啟用 Diff-Aware 過濾與視覺 Fallback）
      - "inserted": 只搜尋 after（新增頁，before 不存在）
      - "deleted" : 只搜尋 before（刪除頁，after 不存在）

    回傳格式：
    {
        "before_boxes": [...],
        "after_boxes":  [...]
    }
    座標單位：像素（依 dpi 換算自 PDF points）。
    """
    before_boxes: list[dict] = []
    after_boxes: list[dict] = []

    can_search_before = (state != "inserted") and (before_page_index >= 0)
    can_search_after = (state != "deleted") and (after_page_index >= 0)

    before_doc: fitz.Document | None = None
    after_doc: fitz.Document | None = None
    active_change_indices: list[tuple[int, dict]] = []

    try:
        before_page: fitz.Page | None = None
        after_page: fitz.Page | None = None

        if can_search_before and before_pdf.exists():
            before_doc = fitz.open(str(before_pdf))
            if 0 <= before_page_index < len(before_doc):
                before_page = before_doc[before_page_index]

        if can_search_after and after_pdf.exists():
            after_doc = fitz.open(str(after_pdf))
            if 0 <= after_page_index < len(after_doc):
                after_page = after_doc[after_page_index]

        for idx, change in enumerate(changes):
            # 排除頁碼純粹遞移、偏移、重排等不需要標記出紅框的更動
            category = change.get("category", "")
            desc = change.get("description", "")
            if category == "reorder" or "頁碼" in desc or "頁碼偏移" in desc or "頁碼遞移" in desc:
                continue

            active_change_indices.append((idx, change))
            change_type = change.get("type", "modified")
            before_terms, after_terms = _extract_search_terms(change)

            if change_type in ("modified", "replaced"):
                # 先取得兩側原始命中，以便互相做位置對齊過濾
                raw_before_hits: list[tuple[str, list[fitz.Rect]]] = []
                raw_after_hits: list[tuple[str, list[fitz.Rect]]] = []

                if before_page is not None:
                    for bt in before_terms:
                        rects = _search_rects_in_page(before_page, bt)
                        if rects:
                            raw_before_hits.append((bt, rects))

                if after_page is not None:
                    for at in after_terms:
                        rects = _search_rects_in_page(after_page, at)
                        if rects:
                            raw_after_hits.append((at, rects))

                all_after_rects = [r for _, rs in raw_after_hits for r in rs]
                all_before_rects = [r for _, rs in raw_before_hits for r in rs]

                if before_page is not None:
                    for bt, rects in raw_before_hits:
                        filtered = _filter_diff_aware_rects(
                            rects,
                            before_page,
                            bt,
                            after_page,
                            counterpart_rects=all_after_rects or None,
                        )
                        before_boxes.extend(
                            _rects_to_boxes(
                                filtered,
                                before_page,
                                dpi,
                                box_type="replaced",
                                text_before=bt,
                                text_after=", ".join(after_terms),
                                change_index=idx,
                            )
                        )

                if after_page is not None:
                    for at, rects in raw_after_hits:
                        filtered = _filter_diff_aware_rects(
                            rects,
                            after_page,
                            at,
                            before_page,
                            counterpart_rects=all_before_rects or None,
                        )
                        after_boxes.extend(
                            _rects_to_boxes(
                                filtered,
                                after_page,
                                dpi,
                                box_type="replaced",
                                text_before=", ".join(before_terms),
                                text_after=at,
                                change_index=idx,
                            )
                        )

            elif change_type == "removed":
                if before_page is not None:
                    for bt in before_terms:
                        rects = _search_rects_in_page(before_page, bt)
                        if rects:
                            filtered = _filter_diff_aware_rects(
                                rects, before_page, bt, after_page
                            )
                            before_boxes.extend(
                                _rects_to_boxes(
                                    filtered,
                                    before_page,
                                    dpi,
                                    box_type="removed",
                                    text_before=bt,
                                    text_after="",
                                    change_index=idx,
                                )
                            )

            elif change_type == "added":
                if after_page is not None:
                    for at in after_terms:
                        rects = _search_rects_in_page(after_page, at)
                        if rects:
                            filtered = _filter_diff_aware_rects(
                                rects, after_page, at, before_page
                            )
                            after_boxes.extend(
                                _rects_to_boxes(
                                    filtered,
                                    after_page,
                                    dpi,
                                    box_type="added",
                                    text_before="",
                                    text_after=at,
                                    change_index=idx,
                                )
                            )
    finally:
        if before_doc is not None:
            before_doc.close()
        if after_doc is not None:
            after_doc.close()

    before_boxes = _postprocess_boxes(before_boxes, dpi)
    after_boxes = _postprocess_boxes(after_boxes, dpi)

    # 視覺差異 Fallback：若該配對頁有實質變更但文字層完全沒命中（例如掃描頁或圖表修改）
    if (
        state == "paired"
        and active_change_indices
        and not before_boxes
        and not after_boxes
        and before_png is not None
        and after_png is not None
    ):
        first_idx, first_ch = active_change_indices[0]
        vb, va = _compute_visual_fallback_boxes(
            before_png=before_png,
            after_png=after_png,
            dpi=dpi,
            fallback_desc=first_ch.get("description", ""),
            change_index=first_idx,
        )
        before_boxes = vb
        after_boxes = va

    return {
        "before_boxes": before_boxes,
        "after_boxes": after_boxes,
    }
