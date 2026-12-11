from pathlib import Path

import fitz


def get_page_count(pdf_path: Path) -> int:
    with fitz.open(pdf_path) as doc:
        return doc.page_count


def render_pdf_pages(
    pdf_path: Path,
    output_dir: Path,
    dpi: int,
    image_format: str = "png",
    quality: int = 82,
) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    fmt = image_format.lower()

    if fmt == "webp":
        import cv2
        import numpy as np

    with fitz.open(pdf_path) as doc:
        for index, page in enumerate(doc, start=1):
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            if fmt == "webp":
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                    pix.height, pix.width, pix.n
                )
                bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                out = output_dir / f"{index:04d}.webp"
                cv2.imwrite(str(out), bgr, [cv2.IMWRITE_WEBP_QUALITY, int(quality)])
            else:
                out = output_dir / f"{index:04d}.png"
                pix.save(out)
        return doc.page_count


def extract_page_texts(pdf_path: Path) -> list[str]:
    texts: list[str] = []
    with fitz.open(pdf_path) as doc:
        for page in doc:
            raw = page.get_text("text") or ""
            compact = " ".join(raw.split())
            texts.append(compact)
    return texts
