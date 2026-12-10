from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
import re

import cv2
import numpy as np


def _text_similarity(a: str, b: str) -> float:
    """保留給外部模組（如 llm_analyze）呼叫的雙頁文字相似度函式。"""
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return float(SequenceMatcher(a=a.lower(), b=b.lower()).ratio())

# 同時支援英文單詞/數字編號（如 5.14.2、W-333）與中文雙字詞（2-gram）
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

# 判定頁面是否屬於「高字數正文頁」的非空白字元門檻（排除封面、扉頁、N/A 留白頁等短頁）
_RICH_TEXT_CHARS = 80


def _strip_boilerplate(texts: list[str], threshold: float = 0.4) -> list[str]:
    """
    找出在超過 threshold 比例頁面中出現的行（頁腳/頁首樣板），
    對每頁文字移除這些行後回傳。
    """
    if not texts:
        return texts
    line_count: Counter = Counter()
    for t in texts:
        seen: set[str] = set()
        for line in t.splitlines():
            line = line.strip()
            if line and line not in seen:
                line_count[line] += 1
                seen.add(line)
    total = len(texts)
    boilerplate = {line for line, cnt in line_count.items() if cnt / total >= threshold}

    result = []
    for t in texts:
        lines = [l for l in t.splitlines() if l.strip() not in boilerplate]
        result.append("\n".join(lines))
    return result


def _extract_signature(image_path: Path, thumb_size: int) -> np.ndarray:
    image = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise RuntimeError(f"無法讀取頁面影像: {image_path}")
    thumb = cv2.resize(image, (thumb_size, thumb_size), interpolation=cv2.INTER_AREA)
    norm = thumb.astype(np.float32) / 255.0
    return norm.reshape(-1)


def _tokenize_page(text: str) -> Counter:
    """
    將頁面文字切分為具辨識力的特徵 token：
    - 英數與代號詞（小寫）
    - 中文連續片段切為 2-gram（單字保留）
    """
    counts: Counter = Counter()
    if not text:
        return counts
    lower = text.lower()
    for m in _WORD_TOKEN_RE.finditer(lower):
        tok = m.group(0)
        if len(tok) >= 2:
            counts[tok] += 1
    for m in _CJK_RUN_RE.finditer(text):
        run = m.group(0)
        n = len(run)
        if n == 1:
            counts[run] += 1
        else:
            for i in range(n - 1):
                counts[run[i : i + 2]] += 1
    return counts


def _build_text_similarity_matrix(
    before_texts: list[str], after_texts: list[str]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    使用 TF-IDF 加權 + L2 正規化餘弦相似度，以單次矩陣乘法計算全部頁對的文字相似度。
    相較 O(N*M) 逐對 SequenceMatcher，速度提升 50 倍以上且對同頁段落重排更穩定。

    回傳：(text_sims [M, N], has_text_before [M], has_text_after [N])
    """
    m = len(before_texts)
    n = len(after_texts)
    len_before = np.array(
        [len(re.sub(r"\s+", "", t)) for t in before_texts],
        dtype=np.int32,
    )
    len_after = np.array(
        [len(re.sub(r"\s+", "", t)) for t in after_texts],
        dtype=np.int32,
    )

    if m == 0 or n == 0:
        return np.zeros((m, n), dtype=np.float32), len_before, len_after

    before_counts = [_tokenize_page(t) for t in before_texts]
    after_counts = [_tokenize_page(t) for t in after_texts]

    # 計算跨兩份文件的 document frequency (df) 與詞彙表
    df: Counter = Counter()
    for cnt in before_counts:
        for tok in cnt:
            df[tok] += 1
    for cnt in after_counts:
        for tok in cnt:
            df[tok] += 1

    vocab = {tok: idx for idx, tok in enumerate(df.keys())}
    v_size = len(vocab)
    if v_size == 0:
        return np.zeros((m, n), dtype=np.float32), len_before, len_after

    total_docs = m + n
    idf = np.empty(v_size, dtype=np.float32)
    for tok, idx in vocab.items():
        idf[idx] = np.float32(np.log((total_docs + 1.0) / (df[tok] + 1.0)) + 1.0)

    def to_norm_matrix(doc_counts: list[Counter]) -> np.ndarray:
        mat = np.zeros((len(doc_counts), v_size), dtype=np.float32)
        for row_idx, cnt in enumerate(doc_counts):
            if not cnt:
                continue
            for tok, tf in cnt.items():
                col_idx = vocab[tok]
                # sublinear TF: 1 + log(tf)
                mat[row_idx, col_idx] = (1.0 + np.log(float(tf))) * idf[col_idx]
            norm = float(np.linalg.norm(mat[row_idx]))
            if norm > 0.0:
                mat[row_idx] /= norm
        return mat

    mat_b = to_norm_matrix(before_counts)
    mat_a = to_norm_matrix(after_counts)
    text_sims = np.clip(mat_b @ mat_a.T, 0.0, 1.0).astype(np.float32)
    return text_sims, len_before, len_after


def _build_signatures(
    render_dir: Path, pages: int, thumb_size: int
) -> np.ndarray:
    if pages == 0:
        return np.zeros((0, thumb_size * thumb_size), dtype=np.float32)
    sigs = [
        _extract_signature(render_dir / f"{i:04d}.png", thumb_size)
        for i in range(1, pages + 1)
    ]
    return np.stack(sigs, axis=0)


def _traceback(
    score: np.ndarray,
    trace: np.ndarray,
    sims: np.ndarray,
    min_similarity: float,
) -> list[tuple[str, int | None, int | None]]:
    i = score.shape[0] - 1
    j = score.shape[1] - 1
    actions: list[tuple[str, int | None, int | None]] = []

    while i > 0 or j > 0:
        move = int(trace[i, j])
        if move == 0:
            sim = float(sims[i - 1, j - 1])
            if sim >= min_similarity:
                actions.append(("paired", i, j))
            else:
                actions.append(("inserted", None, j))
                actions.append(("deleted", i, None))
            i -= 1
            j -= 1
        elif move == 1:
            actions.append(("deleted", i, None))
            i -= 1
        elif move == 2:
            actions.append(("inserted", None, j))
            j -= 1
        else:
            if i > 0:
                actions.append(("deleted", i, None))
                i -= 1
            elif j > 0:
                actions.append(("inserted", None, j))
                j -= 1

    actions.reverse()
    return actions


def build_smart_page_map(
    before_render_dir: Path,
    after_render_dir: Path,
    pages_before: int,
    pages_after: int,
    thumb_size: int,
    gap_penalty: float,
    match_bias: float,
    min_similarity: float,
    before_texts: list[str] | None = None,
    after_texts: list[str] | None = None,
    image_weight: float = 0.7,
    text_weight: float = 0.3,
) -> list[dict]:
    if pages_before == 0 and pages_after == 0:
        return []

    sig_before = _build_signatures(before_render_dir, pages_before, thumb_size)
    sig_after = _build_signatures(after_render_dir, pages_after, thumb_size)

    # 向量化計算全部頁對的縮圖 MAD 影像相似度
    img_sims = np.zeros((pages_before, pages_after), dtype=np.float32)
    if pages_before > 0 and pages_after > 0:
        for i in range(pages_before):
            mad = np.mean(np.abs(sig_after - sig_before[i]), axis=1)
            img_sims[i] = np.clip(1.0 - mad, 0.0, 1.0)

    # 若提供文字層，分別移除前後文件各自樣板（含版本號頁首/頁尾）後以 TF-IDF 餘弦相似度向量化計算
    if before_texts is not None and after_texts is not None:
        stripped_before = _strip_boilerplate(list(before_texts))
        stripped_after = _strip_boilerplate(list(after_texts))
        text_sims, len_before, len_after = _build_text_similarity_matrix(
            stripped_before, stripped_after
        )

        # 動態權重：
        # - 兩頁皆為高字數正文頁（>= 80 字）→ 平衡偏重文字（0.55 文字 + 0.45 影像），
        #   兼顧「不因 32x32 縮圖誤配不同文字頁」與「單頁大幅修訂仍維持配對」
        # - 兩頁皆完全無文字（掃描/純圖頁） → 100% 影像相似度
        # - 其餘情況（含短頁如封面、扉頁、N/A 擴充頁）→ 維持原版 0.70 影像 + 0.30 文字，不施以單側無字懲罰
        both_rich = np.outer(len_before >= _RICH_TEXT_CHARS, len_after >= _RICH_TEXT_CHARS)
        neither_text = np.outer(len_before == 0, len_after == 0)

        rich_text_w = max(0.55, text_weight)
        rich_img_w = 1.0 - rich_text_w
        default_blend = image_weight * img_sims + text_weight * text_sims

        sims = np.where(
            both_rich,
            rich_text_w * text_sims + rich_img_w * img_sims,
            np.where(neither_text, img_sims, default_blend),
        ).astype(np.float32)
        sims = np.clip(sims, 0.0, 1.0)
    else:
        sims = img_sims

    score = np.full((pages_before + 1, pages_after + 1), -1e9, dtype=np.float32)
    trace = np.full((pages_before + 1, pages_after + 1), -1, dtype=np.int8)
    score[0, 0] = 0.0

    for i in range(1, pages_before + 1):
        score[i, 0] = score[i - 1, 0] - gap_penalty
        trace[i, 0] = 1
    for j in range(1, pages_after + 1):
        score[0, j] = score[0, j - 1] - gap_penalty
        trace[0, j] = 2

    for i in range(1, pages_before + 1):
        for j in range(1, pages_after + 1):
            match_score = score[i - 1, j - 1] + float(sims[i - 1, j - 1]) - match_bias
            delete_score = score[i - 1, j] - gap_penalty
            insert_score = score[i, j - 1] - gap_penalty

            best = match_score
            move = 0
            if delete_score > best:
                best = delete_score
                move = 1
            if insert_score > best:
                best = insert_score
                move = 2

            score[i, j] = best
            trace[i, j] = move

    actions = _traceback(score, trace, sims, min_similarity)

    page_map: list[dict] = []
    for slot, (state, before_page, after_page) in enumerate(actions, start=1):
        page_map.append(
            {
                "slot": slot,
                "before_page": before_page,
                "after_page": after_page,
                "state": state,
            }
        )
    return page_map
