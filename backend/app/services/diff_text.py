"""
PDF 直接差異標記引擎（Direct Word-Level Diff + 全頁區塊標記 + 視覺 Fallback）

設計原則：「只要有改動就一定標出來，絕不因 LLM 改寫、跨行、跨表格或打錯字而漏標」

流程：
1. 僅對 LLM 判定有實質變更（排除純頁碼/重排）的頁面進行標記
2. 配對頁（paired）：
   - 直接用 PyMuPDF page.get_text("words") 抽出舊版與新版所有字詞與精確座標
   - 執行 SequenceMatcher Word-Level Diff，抓出每一個新增 / 刪除 / 修改的單詞
   - 排除純目錄點線尾端頁碼微調，並將同行相鄰差異詞合併成乾淨高亮條
   - 自動把每個框對應回最相近的 LLM change_index（維持前端雙向點擊高亮連動）
   - 若文字層無命中（掃描頁或純圖表修改），自動退回 OpenCV 視覺差異區塊標記
3. 新增頁（inserted）／刪除頁（deleted）：
   - 直接標記該頁正文區所有文字與圖片區塊（綠框 / 紅框），不再漏標整段內容
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from pathlib import Path

import fitz  # PyMuPDF

_DOT_LEADER_RE = re.compile(r"^[.·…]{2,}$")
_SHORT_NUM_RE = re.compile(r"^\d{1,3}$")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[a-z0-9][a-z0-9._-]{1,}", re.IGNORECASE)
_WATERMARK_RE = re.compile(
    r"(?:confidential\s+for|use\s+only|proprietary\s+and\s+confidential|all\s+rights\s+reserved|internal\s+use\s+only|do\s+not\s+distribute)",
    re.IGNORECASE,
)


def _is_watermark_text(text: str) -> bool:
    return bool(text and _WATERMARK_RE.search(text))


def _dedup_overlapping_boxes(boxes: list[dict]) -> list[dict]:
    """
    去除重疊或互相包含的方框（例如背景大框壓在文字框上），確保畫面上不會疊出雜亂深色重影。
    原則：若大框完全包住小框，保留更精準的小框（除非兩者大小幾乎相同則保留其中之一）。
    """
    if len(boxes) <= 1:
        return boxes

    def area(b: dict) -> int:
        return max(1, b["w"] * b["h"])

    # 由小到大排序，優先保留精準的小框，剔除重複或包住多個小框的大片重疊框
    ordered = sorted(boxes, key=lambda b: (area(b), b["y"], b["x"]))
    kept: list[dict] = []
    for box in ordered:
        ax1, ay1, ax2, ay2 = box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"]
        a_area = area(box)
        redundant = False
        for k in kept:
            kx1, ky1, kx2, ky2 = k["x"], k["y"], k["x"] + k["w"], k["y"] + k["h"]
            ix1, iy1 = max(ax1, kx1), max(ay1, ky1)
            ix2, iy2 = min(ax2, kx2), min(ay2, ky2)
            inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
            if inter <= 0:
                continue
            k_area = area(k)
            iou = inter / max(1, a_area + k_area - inter)
            contain_k = inter / k_area  # box 包住已保留的小框 k 的比例
            contain_a = inter / a_area
            if iou >= 0.55 or contain_k >= 0.75 or contain_a >= 0.75:
                redundant = True
                break
        if not redundant:
            kept.append(box)

    kept.sort(key=lambda b: (b["y"], b["x"]))
    return kept


def _is_version_change(change: dict) -> bool:
    if change.get("category") == "version":
        return True
    desc = change.get("description", "")
    return any(
        kw in desc
        for kw in ("版本號", "Rev. No.", "Version", "發布日期", "發佈日期", "Release date", "版權年份")
    )


def _extract_tokens(text: str) -> set[str]:
    if not text:
        return set()
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text)}


def _match_best_change_index(
    box_text: str,
    active_changes: list[tuple[int, dict]],
    default_idx: int,
) -> int:
    """根據文字重疊度，把差異框對應回最相關的 LLM change_index，供前端點擊清單時高亮。"""
    if len(active_changes) <= 1 or not box_text:
        return default_idx

    box_tokens = _extract_tokens(box_text)
    if not box_tokens:
        return default_idx

    best_idx = default_idx
    best_score = 0
    for idx, ch in active_changes:
        ref = " ".join(
            [
                ch.get("before_quote") or "",
                ch.get("after_quote") or "",
                ch.get("description") or "",
            ]
        )
        ref_tokens = _extract_tokens(ref)
        overlap = len(box_tokens & ref_tokens)
        if overlap > best_score:
            best_score = overlap
            best_idx = idx
    return best_idx


def _extract_page_words(
    page: fitz.Page,
    clip_header_footer: bool,
    margin_ratio: float = 0.07,
) -> list[dict]:
    """
    從 fitz.Page 抽取閱讀順序的單詞與 PDF 座標。
    """
    pw = max(page.rect.width, 1.0)
    ph = max(page.rect.height, 1.0)
    top_lim = ph * margin_ratio if clip_header_footer else -1.0
    bot_lim = ph * (1.0 - margin_ratio) if clip_header_footer else ph + 1.0

    raw_words = page.get_text("words") or []
    # raw item: (x0, y0, x1, y1, word, block_no, line_no, word_no)
    raw_words.sort(key=lambda w: (w[5], w[6], w[7]))

    words: list[dict] = []
    for x0, y0, x1, y1, text, block_no, line_no, word_no in raw_words:
        if y1 <= top_lim or y0 >= bot_lim:
            continue
        cleaned = text.strip()
        if not cleaned:
            continue
        # 跳過純目錄點線（如 "........"）
        if _DOT_LEADER_RE.fullmatch(cleaned):
            continue
        words.append(
            {
                "x0": float(x0),
                "y0": float(y0),
                "x1": float(x1),
                "y1": float(y1),
                "text": cleaned,
                "norm": cleaned.lower(),
                "block_no": int(block_no),
                "line_no": int(line_no),
                "is_right_edge": (x0 / pw) >= 0.78,
            }
        )
    return words


def _is_pure_toc_page_num_shift(
    b_slice: list[dict],
    a_slice: list[dict],
) -> bool:
    """若整段替換只是目錄最右側單一 1~3 位頁碼數字變動（如 25 -> 27），則略過不標。"""
    if len(b_slice) == 1 and len(a_slice) == 1:
        bw, aw = b_slice[0], a_slice[0]
        if (
            bw["is_right_edge"]
            and aw["is_right_edge"]
            and _SHORT_NUM_RE.fullmatch(bw["text"])
            and _SHORT_NUM_RE.fullmatch(aw["text"])
        ):
            return True
    return False


def _merge_word_runs_to_boxes(
    word_items: list[tuple[dict, str, str]],
    page: fitz.Page,
    dpi: float,
    active_changes: list[tuple[int, dict]],
    default_change_idx: int,
    side: str,
) -> list[dict]:
    """
    將差異單詞列表 [(word_dict, box_type, counterpart_snippet), ...]
    依同一水平行相鄰位置合併成乾淨的高亮方框（含 padding 防壓字）。
    """
    if not word_items:
        return []

    scale = dpi / 72.0
    max_w = max(1, int(round(page.rect.width * scale)))
    max_h = max(1, int(round(page.rect.height * scale)))
    pad_x = max(2, int(round(2.5 * scale)))
    pad_y = max(1, int(round(1.5 * scale)))
    max_h_gap = max(10, int(round(12.0 * scale)))

    # 依 (y0, x0) 排序以穩定合併同行相鄰詞
    ordered = sorted(word_items, key=lambda item: (round(item[0]["y0"], 1), item[0]["x0"]))

    groups: list[dict] = []
    for w_dict, btype, cp_text in ordered:
        x0 = max(0, int(round(w_dict["x0"] * scale)) - pad_x)
        y0 = max(0, int(round(w_dict["y0"] * scale)) - pad_y)
        x1 = min(max_w, int(round(w_dict["x1"] * scale)) + pad_x)
        y1 = min(max_h, int(round(w_dict["y1"] * scale)) + pad_y)

        if groups:
            prev = groups[-1]
            v_overlap = min(prev["y1"], y1) - max(prev["y0"], y0)
            min_h = max(1, min(prev["y1"] - prev["y0"], y1 - y0))
            h_gap = x0 - prev["x1"]
            if (
                prev["type"] == btype
                and v_overlap >= 0.45 * min_h
                and -max_h_gap <= h_gap <= max_h_gap
            ):
                prev["x0"] = min(prev["x0"], x0)
                prev["y0"] = min(prev["y0"], y0)
                prev["x1"] = max(prev["x1"], x1)
                prev["y1"] = max(prev["y1"], y1)
                prev["words"].append(w_dict["text"])
                if cp_text and cp_text not in prev["cp_set"]:
                    prev["cp_set"].add(cp_text)
                    prev["cp_list"].append(cp_text)
                continue

        groups.append(
            {
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "type": btype,
                "words": [w_dict["text"]],
                "cp_set": {cp_text} if cp_text else set(),
                "cp_list": [cp_text] if cp_text else [],
            }
        )

    boxes: list[dict] = []
    for g in groups:
        own_text = " ".join(g["words"])[:120]
        cp_text = " / ".join(g["cp_list"])[:120]
        matched_idx = _match_best_change_index(
            f"{own_text} {cp_text}", active_changes, default_change_idx
        )
        text_before = own_text if side == "before" else cp_text
        text_after = cp_text if side == "before" else own_text
        boxes.append(
            {
                "x": g["x0"],
                "y": g["y0"],
                "w": max(6, g["x1"] - g["x0"]),
                "h": max(6, g["y1"] - g["y0"]),
                "type": g["type"],
                "text_before": text_before,
                "text_after": text_after,
                "change_index": matched_idx,
                "source": "text",
            }
        )
    return boxes


def _diff_paired_pages_words(
    before_page: fitz.Page,
    after_page: fitz.Page,
    dpi: float,
    clip_header_footer: bool,
    active_changes: list[tuple[int, dict]],
) -> tuple[list[dict], list[dict]]:
    """
    對配對頁直接執行 Word-Level Diff，回傳 (before_boxes, after_boxes)。
    """
    b_words = _extract_page_words(before_page, clip_header_footer)
    a_words = _extract_page_words(after_page, clip_header_footer)

    if not b_words and not a_words:
        return [], []

    b_norms = [w["norm"] for w in b_words]
    a_norms = [w["norm"] for w in a_words]

    matcher = SequenceMatcher(None, b_norms, a_norms, autojunk=False)
    b_diff_items: list[tuple[dict, str, str]] = []
    a_diff_items: list[tuple[dict, str, str]] = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            for w in b_words[i1:i2]:
                b_diff_items.append((w, "removed", ""))
        elif tag == "insert":
            for w in a_words[j1:j2]:
                a_diff_items.append((w, "added", ""))
        elif tag == "replace":
            b_slice = b_words[i1:i2]
            a_slice = a_words[j1:j2]
            if _is_pure_toc_page_num_shift(b_slice, a_slice):
                continue
            b_snip = " ".join(w["text"] for w in b_slice)[:80]
            a_snip = " ".join(w["text"] for w in a_slice)[:80]
            for w in b_slice:
                b_diff_items.append((w, "replaced", a_snip))
            for w in a_slice:
                a_diff_items.append((w, "replaced", b_snip))

    default_idx = active_changes[0][0]
    before_boxes = _merge_word_runs_to_boxes(
        b_diff_items, before_page, dpi, active_changes, default_idx, side="before"
    )
    after_boxes = _merge_word_runs_to_boxes(
        a_diff_items, after_page, dpi, active_changes, default_idx, side="after"
    )
    return before_boxes, after_boxes


def _build_full_page_block_boxes(
    page: fitz.Page,
    dpi: float,
    box_type: str,
    active_changes: list[tuple[int, dict]],
    side: str,
) -> list[dict]:
    """
    對整頁新增（inserted）或整頁刪除（deleted）的頁面，精準框選正文區內的水平文字行與獨立圖表區塊：
    - 徹底過濾傾斜旋轉浮水印（dir[1] != 0，如斜向 "MediaTek Confidential..." 巨大外框）
    - 過濾頁首／頁尾樣板區（頂部 9% / 底部 9%）與常見浮水印關鍵字
    - 避免大框壓在小框上造成重疊大片色塊
    """
    scale = dpi / 72.0
    pw, ph = page.rect.width, page.rect.height
    max_w = max(1, int(round(pw * scale)))
    max_h = max(1, int(round(ph * scale)))
    top_lim = ph * 0.09
    bot_lim = ph * 0.91
    pad_x = max(2, int(round(2.5 * scale)))
    pad_y = max(1, int(round(1.0 * scale)))

    default_idx = active_changes[0][0]
    boxes: list[dict] = []

    page_dict = page.get_text("dict") or {}
    for b in page_dict.get("blocks", []):
        btype = b.get("type", 0)
        bbox = b.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        bx0, by0, bx1, by1 = bbox
        if by1 <= top_lim or by0 >= bot_lim:
            continue

        if btype == 0:
            # 僅保留水平排版（非旋轉斜向浮水印）且非浮水印文字的區塊
            valid_line_rects: list[tuple[float, float, float, float]] = []
            valid_texts: list[str] = []
            for line in b.get("lines", []):
                ldir = line.get("dir", (1.0, 0.0))
                # 排除斜向旋轉浮水印（例如 45° 浮水印）
                if abs(ldir[1]) > 0.15:
                    continue
                ltext = "".join(sp.get("text", "") for sp in line.get("spans", [])).strip()
                if not ltext or _is_watermark_text(ltext):
                    continue
                lb = line.get("bbox")
                if not lb or lb[3] <= top_lim or lb[1] >= bot_lim:
                    continue
                valid_line_rects.append((float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3])))
                valid_texts.append(ltext)

            if not valid_line_rects:
                continue

            ux0 = min(r[0] for r in valid_line_rects)
            uy0 = min(r[1] for r in valid_line_rects)
            ux1 = max(r[2] for r in valid_line_rects)
            uy1 = max(r[3] for r in valid_line_rects)
            # 排除異常巨大文字框（例如超過 45% 頁面面積的隱藏背景框）
            if ((ux1 - ux0) * (uy1 - uy0)) > (pw * ph * 0.45):
                continue

            px0 = max(0, int(round(ux0 * scale)) - pad_x)
            py0 = max(0, int(round(uy0 * scale)) - pad_y)
            px1 = min(max_w, int(round(ux1 * scale)) + pad_x)
            py1 = min(max_h, int(round(uy1 * scale)) + pad_y)
            if px1 - px0 < 6 or py1 - py0 < 6:
                continue

            label = re.sub(r"\s+", " ", " ".join(valid_texts)).strip()[:100]
            matched_idx = _match_best_change_index(label, active_changes, default_idx)
            boxes.append(
                {
                    "x": px0,
                    "y": py0,
                    "w": px1 - px0,
                    "h": py1 - py0,
                    "type": box_type,
                    "text_before": label if side == "before" else "",
                    "text_after": label if side == "after" else "",
                    "change_index": matched_idx,
                    "source": "text",
                }
            )
        elif btype == 1:
            # 圖片區塊：忽略超過半頁的背景底圖，保留正常尺寸的插圖/截圖
            if ((bx1 - bx0) * (by1 - by0)) > (pw * ph * 0.50):
                continue
            px0 = max(0, int(round(bx0 * scale)) - pad_x)
            py0 = max(0, int(round(by0 * scale)) - pad_y)
            px1 = min(max_w, int(round(bx1 * scale)) + pad_x)
            py1 = min(max_h, int(round(by1 * scale)) + pad_y)
            if px1 - px0 < 16 or py1 - py0 < 16:
                continue
            label = "新增圖片區塊" if box_type == "added" else "刪除圖片區塊"
            boxes.append(
                {
                    "x": px0,
                    "y": py0,
                    "w": px1 - px0,
                    "h": py1 - py0,
                    "type": box_type,
                    "text_before": label if side == "before" else "",
                    "text_after": label if side == "after" else "",
                    "change_index": default_idx,
                    "source": "visual",
                }
            )

    boxes = _dedup_overlapping_boxes(boxes)

    # 若為純掃描整頁（blocks 全空），標出整個正文區外框
    if not boxes:
        desc = active_changes[0][1].get("description", "")[:100]
        boxes.append(
            {
                "x": int(round(max_w * 0.05)),
                "y": int(round(max_h * 0.09)),
                "w": max(20, int(round(max_w * 0.90))),
                "h": max(20, int(round(max_h * 0.82))),
                "type": box_type,
                "text_before": desc if side == "before" else "",
                "text_after": desc if side == "after" else "",
                "change_index": default_idx,
                "source": "visual",
            }
        )

    return boxes


def _compute_visual_fallback_boxes(
    before_png: Path | None,
    after_png: Path | None,
    dpi: float,
    fallback_desc: str,
    change_index: int,
) -> tuple[list[dict], list[dict]]:
    """
    視覺差異 Fallback：
    當掃描檔、流程圖或純圖片變更導致文字層比對結果為空時，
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

    scale = dpi / 72.0
    k_group = max(5, int(round(7 * scale)))
    group_kernel = np.ones((k_group, k_group), np.uint8)
    union = cv2.bitwise_or(added_mask, removed_mask)
    grouped = cv2.dilate(union, group_kernel, iterations=1)

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(grouped, connectivity=8)
    min_area = max(35, int(round(50 * scale * scale)))
    max_page_area = common_w * common_h * 0.55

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

    raw_regions.sort(key=lambda r: -r[0])
    raw_regions = raw_regions[:10]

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
    dpi: float = 150.0,
    state: str = "paired",
    before_png: Path | None = None,
    after_png: Path | None = None,
) -> dict:
    """
    對有實質變更的頁面直接計算差異標記框（Word-Level Diff / 整頁區塊 / 視覺 Fallback）。
    """
    active_changes: list[tuple[int, dict]] = []
    for idx, ch in enumerate(changes):
        category = ch.get("category", "")
        desc = ch.get("description", "")
        if category == "reorder" or "頁碼" in desc or "頁碼偏移" in desc or "頁碼遞移" in desc:
            continue
        active_changes.append((idx, ch))

    if not active_changes:
        return {"before_boxes": [], "after_boxes": []}

    before_boxes: list[dict] = []
    after_boxes: list[dict] = []

    before_doc: fitz.Document | None = None
    after_doc: fitz.Document | None = None

    try:
        before_page: fitz.Page | None = None
        after_page: fitz.Page | None = None

        if state != "inserted" and before_page_index >= 0 and before_pdf.exists():
            before_doc = fitz.open(str(before_pdf))
            if 0 <= before_page_index < len(before_doc):
                before_page = before_doc[before_page_index]

        if state != "deleted" and after_page_index >= 0 and after_pdf.exists():
            after_doc = fitz.open(str(after_pdf))
            if 0 <= after_page_index < len(after_doc):
                after_page = after_doc[after_page_index]

        if state == "paired" and before_page is not None and after_page is not None:
            # 封面頁或有版本號變更時保留頁首/頁尾，其餘頁面排除上下 7% 頁碼/樣板區
            has_ver = any(_is_version_change(ch) for _, ch in active_changes)
            clip_hf = (before_page_index > 0) and (not has_ver)
            before_boxes, after_boxes = _diff_paired_pages_words(
                before_page=before_page,
                after_page=after_page,
                dpi=dpi,
                clip_header_footer=clip_hf,
                active_changes=active_changes,
            )

        elif state == "inserted" and after_page is not None:
            after_boxes = _build_full_page_block_boxes(
                page=after_page,
                dpi=dpi,
                box_type="added",
                active_changes=active_changes,
                side="after",
            )

        elif state == "deleted" and before_page is not None:
            before_boxes = _build_full_page_block_boxes(
                page=before_page,
                dpi=dpi,
                box_type="removed",
                active_changes=active_changes,
                side="before",
            )
    finally:
        if before_doc is not None:
            before_doc.close()
        if after_doc is not None:
            after_doc.close()

    # 若配對頁有實質變更但文字層沒有產生框（例如純掃描頁或圖表修改），退回 OpenCV 視覺差異框
    if (
        state == "paired"
        and not before_boxes
        and not after_boxes
        and before_png is not None
        and after_png is not None
    ):
        first_idx, first_ch = active_changes[0]
        before_boxes, after_boxes = _compute_visual_fallback_boxes(
            before_png=before_png,
            after_png=after_png,
            dpi=dpi,
            fallback_desc=first_ch.get("description", ""),
            change_index=first_idx,
        )

    return {
        "before_boxes": _dedup_overlapping_boxes(before_boxes),
        "after_boxes": _dedup_overlapping_boxes(after_boxes),
    }
