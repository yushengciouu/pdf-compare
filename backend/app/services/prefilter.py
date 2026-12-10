from __future__ import annotations

import re
import shutil
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import mkdtemp

import cv2
import fitz
import numpy as np

from app.core.config import Settings
from app.services.page_match import _strip_boilerplate, build_smart_page_map
from app.services.render import extract_page_texts, get_page_count, render_pdf_pages


@dataclass
class Thresholds:
    image: float = 0.005  # 顯著變化像素比例（>15/255），對稀疏改動（如新增表格行）靈敏
    text: float = 0.05    # 降低門檻：避免少量文字修訂被過濾
    min_candidates: int = 6
    neighbor_window: int = 1


_PURE_PAGE_NUM_RE = re.compile(
    r"^(?:page|p\.?|第)?\s*\d{1,4}\s*(?:of|/|共|\s)?\s*\d{0,4}\s*(?:頁)?$",
    flags=re.IGNORECASE,
)
# 移除目錄點線後的頁碼（如 "5.12 Test Spec ....... 24"）避免 TOC 頁碼順延觸發數值差異
_TOC_TRAILING_NUM_RE = re.compile(r"[.·…]{2,}\s*\d{1,4}\s*$")
# 擷取規格數值、版本號、百分比、日期、金額、溫度等關鍵數字 token
_NUMERIC_TOKEN_RE = re.compile(
    r"\b\d+(?:[.,]\d+)*(?:\s*(?:%|°C|℃|mV|V|mA|A|MHz|GHz|KHz|mm|cm|um|μm|ms|us|ns|hr|hrs|min|sec|pcs|ppm|元|萬|天|小時))?",
    flags=re.IGNORECASE,
)


def _extract_body_texts(pdf_path: Path, margin_ratio: float = 0.08) -> list[str]:
    """
    抽取每頁「正文區」文字（依 y 座標排除頂部/底部 margin_ratio 的頁首、頁尾、頁碼與版本號），
    並保留換行結構讓 _strip_boilerplate 能有效移除重複浮水印與樣板行。
    """
    pages_text: list[str] = []
    with fitz.open(str(pdf_path)) as doc:
        for page in doc:
            h = page.rect.height
            top_lim = h * margin_ratio
            bot_lim = h * (1.0 - margin_ratio)
            lines: list[str] = []
            for b in page.get_text("blocks"):
                if len(b) >= 7 and b[6] == 0:
                    y0, y1 = b[1], b[3]
                    if y1 <= top_lim or y0 >= bot_lim:
                        continue
                    for ln in b[4].splitlines():
                        s = re.sub(r"\s+", " ", ln).strip()
                        if s:
                            lines.append(s)
            pages_text.append("\n".join(lines))
    return pages_text


def _clean_page_text_for_prefilter(text: str) -> str:
    """移除純頁碼行與多餘空白，並忽略目錄點線尾端的頁碼數字。"""
    if not text:
        return ""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        if _PURE_PAGE_NUM_RE.fullmatch(line):
            continue
        line = _TOC_TRAILING_NUM_RE.sub("", line).strip()
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _has_numeric_change(clean_a: str, clean_b: str) -> bool:
    """
    偵測長頁中「單一或少量關鍵數值/規格」變動（例如 85°C → 95°C、10% → 20%），
    避免被整頁字數稀釋而低於 text_threshold 遭漏篩。
    """
    if not clean_a and not clean_b:
        return False
    nums_a = Counter(m.group(0).lower().replace(" ", "") for m in _NUMERIC_TOKEN_RE.finditer(clean_a))
    nums_b = Counter(m.group(0).lower().replace(" ", "") for m in _NUMERIC_TOKEN_RE.finditer(clean_b))
    return nums_a != nums_b


def _image_diff_score(before_png: Path, after_png: Path) -> float:
    img_a = cv2.imread(str(before_png), cv2.IMREAD_GRAYSCALE)
    img_b = cv2.imread(str(after_png), cv2.IMREAD_GRAYSCALE)
    if img_a is None or img_b is None:
        return 1.0

    h = min(img_a.shape[0], img_b.shape[0])
    w = min(img_a.shape[1], img_b.shape[1])
    if h <= 0 or w <= 0:
        return 1.0

    img_a = cv2.resize(img_a, (w, h), interpolation=cv2.INTER_AREA)
    img_b = cv2.resize(img_b, (w, h), interpolation=cv2.INTER_AREA)
    img_a = cv2.GaussianBlur(img_a, (3, 3), 0)
    img_b = cv2.GaussianBlur(img_b, (3, 3), 0)

    # 輕量平移對齊（限制在 5% 頁面範圍內），避免 1~2px 掃描/渲染位移造成整頁誤報
    try:
        shift, _ = cv2.phaseCorrelate(img_a.astype(np.float32), img_b.astype(np.float32))
        dx, dy = shift
        if (abs(dx) >= 0.5 or abs(dy) >= 0.5) and abs(dx) <= w * 0.05 and abs(dy) <= h * 0.05:
            mat = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
            img_b = cv2.warpAffine(
                img_b, mat, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
            )
    except Exception:
        pass

    diff = cv2.absdiff(img_a, img_b)

    # 排除頂部與底部 7% 頁首/頁尾區域，減少純頁碼遞增造成的無效候選頁
    margin = int(h * 0.07)
    if h - 2 * margin >= 20:
        body_diff = diff[margin : h - margin, :]
    else:
        body_diff = diff

    # 使用「顯著變化像素比例」而非全頁均值
    return float((body_diff > 15).mean())


def _text_diff_score(text_a: str, text_b: str) -> float:
    if not text_a and not text_b:
        return 0.0
    if not text_a or not text_b:
        return 1.0
    sim = SequenceMatcher(a=text_a.lower(), b=text_b.lower()).ratio()
    return float(1.0 - sim)


def build_prefilter_report(
    before_pdf: Path,
    after_pdf: Path,
    settings: Settings,
    thresholds: Thresholds | None = None,
    before_render_dir: Path | None = None,
    after_render_dir: Path | None = None,
) -> dict:
    thresholds = thresholds or Thresholds()
    _owns_temp = before_render_dir is None
    if _owns_temp:
        temp_root = Path(mkdtemp(prefix="pdf-prefilter-"))
        before_dir = temp_root / "before"
        after_dir = temp_root / "after"
    else:
        temp_root = None
        before_dir = before_render_dir
        after_dir = after_render_dir

    try:
        pages_before = get_page_count(before_pdf)
        pages_after = get_page_count(after_pdf)

        if _owns_temp:
            render_pdf_pages(before_pdf, before_dir, max(96, settings.render_dpi // 2))
            render_pdf_pages(after_pdf, after_dir, max(96, settings.render_dpi // 2))

        before_texts = extract_page_texts(before_pdf)
        after_texts = extract_page_texts(after_pdf)

        # 抽取正文區（排除頂部/底部 8% 頁首頁尾與版本號）並保留換行，再分別移除前後文件重複樣板行
        body_before = _strip_boilerplate(_extract_body_texts(before_pdf))
        body_after = _strip_boilerplate(_extract_body_texts(after_pdf))
        clean_before_texts = [
            _clean_page_text_for_prefilter(t) for t in body_before
        ]
        clean_after_texts = [
            _clean_page_text_for_prefilter(t) for t in body_after
        ]

        page_map = build_smart_page_map(
            before_render_dir=before_dir,
            after_render_dir=after_dir,
            pages_before=pages_before,
            pages_after=pages_after,
            thumb_size=settings.smart_thumb_size,
            gap_penalty=settings.smart_gap_penalty,
            match_bias=settings.smart_match_bias,
            min_similarity=settings.smart_min_similarity,
            before_texts=clean_before_texts,
            after_texts=clean_after_texts,
            image_weight=settings.smart_image_weight,
            text_weight=settings.smart_text_weight,
        )

        entries: list[dict] = []
        for slot in page_map:
            state = slot["state"]
            before_page = slot.get("before_page")
            after_page = slot.get("after_page")

            if state == "inserted":
                entries.append(
                    {
                        "slot": slot["slot"],
                        "state": state,
                        "before_page": None,
                        "after_page": after_page,
                        "image_diff": 1.0,
                        "text_diff": 1.0,
                        "reason": "inserted_page",
                        "send_to_llm": True,
                        "combined_score": 1.0,
                    }
                )
                continue

            if state == "deleted":
                entries.append(
                    {
                        "slot": slot["slot"],
                        "state": state,
                        "before_page": before_page,
                        "after_page": None,
                        "image_diff": 1.0,
                        "text_diff": 1.0,
                        "reason": "deleted_page",
                        "send_to_llm": True,
                        "combined_score": 1.0,
                    }
                )
                continue

            assert before_page is not None and after_page is not None

            image_diff = _image_diff_score(
                before_dir / f"{int(before_page):04d}.png",
                after_dir / f"{int(after_page):04d}.png",
            )
            cb = clean_before_texts[int(before_page) - 1]
            ca = clean_after_texts[int(after_page) - 1]
            text_diff = _text_diff_score(cb, ca)
            numeric_changed = _has_numeric_change(cb, ca)

            send = (
                image_diff >= thresholds.image
                or text_diff >= thresholds.text
                or numeric_changed
            )
            reason = "none"
            if send:
                if image_diff >= thresholds.image and text_diff >= thresholds.text:
                    reason = "image_and_text_diff"
                elif image_diff >= thresholds.image:
                    reason = "image_diff"
                elif text_diff >= thresholds.text:
                    reason = "text_diff"
                else:
                    reason = "numeric_diff"

            combined_score = max(image_diff, text_diff)
            if numeric_changed:
                combined_score = max(combined_score, thresholds.text)
            entries.append(
                {
                    "slot": slot["slot"],
                    "state": state,
                    "before_page": before_page,
                    "after_page": after_page,
                    "image_diff": round(image_diff, 4),
                    "text_diff": round(text_diff, 4),
                    "combined_score": round(combined_score, 4),
                    "reason": reason,
                    "send_to_llm": send,
                }
            )

        slot_map = {int(e["slot"]): e for e in entries}

        def mark_candidate(slot_no: int, reason: str) -> None:
            entry = slot_map.get(slot_no)
            if not entry:
                return
            if entry["send_to_llm"]:
                return
            entry["send_to_llm"] = True
            entry["reason"] = reason

        structural_slots = [
            int(e["slot"]) for e in entries if e["state"] in {"inserted", "deleted"}
        ]

        for s in structural_slots:
            for d in range(-thresholds.neighbor_window, thresholds.neighbor_window + 1):
                if d == 0:
                    continue
                mark_candidate(s + d, "neighbor_of_structural_change")

        candidates = [e for e in entries if e["send_to_llm"]]

        if len(candidates) < thresholds.min_candidates:
            paired_rank = sorted(
                [e for e in entries if e["state"] == "paired" and not e["send_to_llm"]],
                key=lambda x: float(x.get("combined_score", 0.0)),
                reverse=True,
            )
            for e in paired_rank:
                if len(candidates) >= thresholds.min_candidates:
                    break
                e["send_to_llm"] = True
                e["reason"] = "top_rank_backup"
                candidates.append(e)

        return {
            "summary": {
                "pages_before": pages_before,
                "pages_after": pages_after,
                "total_slots": len(entries),
                "candidate_pages": len(candidates),
            },
            "thresholds": {
                "image": thresholds.image,
                "text": thresholds.text,
                "min_candidates": thresholds.min_candidates,
                "neighbor_window": thresholds.neighbor_window,
            },
            "candidates": candidates,
            "all_pages": entries,
        }
    finally:
        if _owns_temp and temp_root is not None:
            shutil.rmtree(temp_root, ignore_errors=True)
