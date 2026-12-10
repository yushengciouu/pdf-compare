import tempfile
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "PDF Compare API"
    app_env: str = "dev"
    api_prefix: str = "/api"

    storage_root: Path = Path(tempfile.gettempdir()) / "pdf_compare"
    frontend_dir: Path | None = None
    jobs_dir_name: str = "jobs"
    max_pdf_mb: int = 50
    max_pages: int = 200
    retention_hours: int = 24

    render_dpi: int = 240
    diff_threshold: int = 25
    diff_min_area: int = 40
    mask_alpha: int = 220
    smart_thumb_size: int = 32
    smart_gap_penalty: float = 0.35
    smart_match_bias: float = 0.25
    smart_min_similarity: float = 0.45
    smart_text_weight: float = 0.3
    smart_image_weight: float = 0.7

    compare_task_soft_timeout_sec: int = 1200
    compare_task_hard_timeout_sec: int = 1500

    # LLM 分析相關設定
    llm_base_url: str = "http://ai.sigurd.com.tw:8008"
    llm_api_key: str | None = None
    llm_model: str = "qwen4-35B-A3B"
    llm_max_tokens: int = 16384
    llm_temperature: float = 0.2
    llm_analyze_dpi: int = 72  # 傳給 LLM 的縮圖解析度，越低 token 越少
    preview_render_dpi: int = 150  # 前端預覽與標記框解析度（與 LLM 72 DPI 解耦，字體更銳利）
    llm_timeout_sec: int = 600  # 單次 LLM 請求逾時秒數
    llm_debug_dump: bool = False  # 是否儲存 LLM 除錯截圖與 prompt（預設關閉，不留硬碟殘留）

    # HTML 報告與記錄儲存設定
    log_dir: Path = Path("log")
    log_retention_days: int = 14  # HTML 報告保留天數（預設兩週，超過自動清理）

    model_config = SettingsConfigDict(env_file=".env", env_prefix="PDF_COMPARE_")

    @property
    def jobs_root(self) -> Path:
        return self.storage_root / self.jobs_dir_name


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
