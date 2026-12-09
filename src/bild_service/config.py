"""Configuration: defaults in code, optional overrides from config.json, secrets only from env vars."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

CONFIG_FILENAME = "config.json"


@dataclass
class Settings:
    # --- locations (relative to project root) ---
    root: Path = field(default_factory=Path.cwd)
    db_file: str = "data/pipeline.db"
    images_dir: str = "data/images"
    batches_dir: str = "batches"
    results_dir: str = "chatgpt_results"
    outputs_dir: str = "outputs"
    log_dir: str = "logs"
    csv_delimiter: str = ";"            # ';' for German Excel, ',' for English Excel / other tools

    # --- web collection (secure defaults: nothing allowed until configured) ---
    allowed_domains: list[str] = field(default_factory=list)  # e.g. ["images.example-publisher.de"]
    allow_http: bool = False             # HTTPS only by default
    max_redirects: int = 3
    max_download_bytes: int = 15 * 1024 * 1024
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 30.0
    max_retries: int = 3
    backoff_base_s: float = 1.0
    max_retry_after_s: float = 60.0
    concurrency: int = 2
    min_request_interval_s: float = 1.0  # per host
    user_agent: str = "EberleinKunz-ImagePipeline/0.1 (authorized research; contact: data team)"

    # --- image validation ---
    allowed_formats: list[str] = field(default_factory=lambda: ["JPEG", "PNG", "WEBP", "GIF"])
    min_width: int = 50
    min_height: int = 50
    max_pixels: int = 50_000_000         # decompression-bomb guard
    min_file_bytes: int = 500

    # --- ChatGPT batch prep ---
    batch_max_images: int = 20           # adjust to your ChatGPT upload limit
    upload_max_edge: int = 2048          # resize copies for upload (originals untouched); 0 = no resize

    # --- optional live VLB-TIX adapter (disabled until authorization is confirmed) ---
    vlbtix_live_enabled: bool = False
    vlbtix_allowed_page_domains: list[str] = field(default_factory=list)
    vlbtix_permission_reference: str = ""            # REQUIRED to enable: who approved, when, ticket/email ref
    vlbtix_login_url: str = ""                       # page where you log in manually (vlbtix-login)
    vlbtix_product_url_template: str = ""            # product page per book, e.g. "https://<host>/<path>/{isbn}"
    vlbtix_search_url_template: str = ""             # OR a search page: "...?q={isbn}" or VLB-TIX "...?qp={qp}"
    vlbtix_search_backlist_fallback: bool = True     # {qp}: if not in current titles, search the backlist too
    vlbtix_profile_dir: str = ".auth/vlbtix_profile" # dedicated browser profile; git-ignored; treat as secret
    vlbtix_skip_icon_names: list[str] = field(default_factory=lambda: [
        "instagram", "tiktok", "facebook", "youtube", "twitter", "x", "linkedin", "spotify", "pinterest",
        "threads", "bluesky", "podcast", "website", "homepage"])   # link icons, not book images
    vlbtix_relation_sections: list[str] = field(default_factory=lambda: [   # sections whose cards we save
        "Referenztitel", "Enthalten in Vorschauen", "Enthalten in Specials", "Weitere Ausgabearten"])
    vlbtix_relation_labels: list[str] = field(default_factory=lambda: [     # link-type labels inside them
        "Ähnliches Produkt", "Ähnliche Produkte", "Produkt derselben Reihe", "Produkte derselben Reihe"])
    vlbtix_page_sections: list[str] = field(default_factory=lambda: [      # top-level headings (section ends)
        "Cover & Inhalt", "Bibliografie", "Marketing", "Instagram", "TikTok", "Verkaufshinweise", "Referenztitel",
        "Urheber*innen", "Urheber", "Enthalten in Vorschauen", "Enthalten in Specials", "Specials",
        "Weitere Ausgabearten", "Bühne", "Inhalt"])
    vlbtix_card_badges: list[str] = field(default_factory=list)  # extra highlight labels on result cards
    vlbtix_save_relations: bool = True
    vlbtix_min_image_edge: int = 200                 # skip thumbnails smaller than this (longest side, px)
    vlbtix_page_interval_s: float = 3.0              # pause between product pages
    vlbtix_max_workers: int = 4                      # upper limit for discover-vlbtix --workers

    # --- evidence extraction: OCR first, Gemini optional (see README section 4.9) ---
    ocr_engine: str = "rapidocr"                     # rapidocr (PaddleOCR models, ONNX) | tesseract
    ocr_fallback: str = "tesseract"                  # used if the main engine is not installed; "" = none
    ocr_extra_engines: list[str] = field(default_factory=list)  # e.g. ["tesseract"]: second reading, texts are combined
    ocr_workers: int = 2                             # parallel OCR processes
    ocr_upscale_below: int = 1200                    # small images are enlarged x2 before OCR
    ocr_params_version: str = "ocr-v1"               # change when OCR settings change -> images are read again
    similarity_max_distance: int = 6                 # dHash bits; near-duplicate candidate at or below
    similarity_text_overlap: float = 0.9             # near-duplicates with this OCR word overlap reuse extraction
    image_policy_file: str = "config/image_policy.yaml"
    ocr_lexicon_file: str = "config/ocr_lexicon.yaml"
    features_dir: str = "features"                   # feature definitions (YAML), added over time
    gemini_mode: str = "off"                         # off | ambiguous_only | all_relevant
    gemini_spending_limit_usd: float = 10.0          # per run; the run stops sending when reached
    gemini_low_ocr_score: float = 0.80               # OCR mean score below this -> ambiguous
    gemini_prompt_version: str = "obs-v3"

    # --- optional automatic extraction with Google Gemini (disabled until IT/legal approval) ---
    gemini_enabled: bool = False
    gemini_permission_reference: str = ""            # REQUIRED to enable: who approved, when, ticket/email ref
    gemini_allow_unattended: bool = False            # allow --yes (no confirmation) only if the approval covers it
    gemini_model: str = "gemini-2.5-flash-lite"
    gemini_backend: str = "developer"                # "developer" (API key, paid tier) or "vertex" (Google Cloud)
    gemini_vertex_project: str = ""
    gemini_vertex_location: str = ""                 # EU region approved by IT, e.g. a europe-* region
    gemini_media_resolution: str = ""                # "", "low", "medium" or "high"
    gemini_max_output_tokens: int = 32768
    gemini_max_request_mb: float = 15.0              # images per request are split above this size
    gemini_min_interval_s: float = 1.0               # pause between requests
    gemini_max_retries: int = 4
    gemini_thinking_level: str = ""                  # "", "minimal", "low", "medium", "high" ("" = model default)
    gemini_price_in_per_mtok: float = 0.10           # USD, for the cost report only
    gemini_price_out_per_mtok: float = 0.40

    # --- shared fact store (REST API hosted by the team; token only in env FEATURE_STORE_TOKEN) ---
    image_archive_dir: str = "data/bildarchiv"       # export-katalog: one file per SHA-256 (hard link or copy)
    feature_store_url: str = ""                      # e.g. "http://<teammate-pc>:8000" (pilot) or the IT VM's https URL
    feature_store_allow_http: bool = False           # plain http only inside the company network (pilot)
    feature_store_auto_push: bool = False            # extract-all (and gemini-usernames) push new facts at the end
    feature_store_producer: str = "bild"
    feature_store_batch_size: int = 500
    feature_store_timeout_s: float = 60.0
    feature_store_methods: list[str] = field(default_factory=lambda: ["ocr_rule", "gemini", "page_structure"])
    feature_store_skip_attributes: list[str] = field(default_factory=lambda: [
        "ocr_word_count", "gemini_no_findings", "gemini_no_accounts", "image_unreadable"])   # process markers
    feature_store_current_versions_only: bool = True  # per image only the newest word list / Gemini prompt version

    # --- central MariaDB through the DB service (BAI); its key only in the env variable BAI_KEY_BILD_EXTRAKTION ---
    db_service_url: str = ""                         # "" = env BAI_URL, else http://127.0.0.1:8000 (container: host.docker.internal)
    db_service_allow_http: bool = False              # plain http to hosts other than localhost / host.docker.internal
    db_service_auto_send: bool = False               # run API: send every finished run (per request also with db=send)
    db_service_upload_images: bool = True            # upload released images before the delivery (archive_allowed)
    db_service_timeout_s: float = 60.0
    db_service_wait_s: float = 120.0                 # how long to wait for the import result (status polling)

    def path(self, rel: str) -> Path:
        return (self.root / rel).resolve()

    @property
    def db_path(self) -> Path:
        return self.path(self.db_file)


def load_settings(root: Path | None = None) -> Settings:
    root = (root or Path.cwd()).resolve()
    s = Settings(root=root)
    cfg = root / CONFIG_FILENAME
    if cfg.exists():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        known = {f.name for f in fields(Settings)} - {"root"}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"Unbekannte Schlüssel in {CONFIG_FILENAME}: {sorted(unknown)}")
        for k, v in data.items():
            setattr(s, k, v)
    # Non-secret env overrides (useful for CI); secrets are never read into Settings.
    if os.environ.get("PIPELINE_CONCURRENCY"):
        s.concurrency = int(os.environ["PIPELINE_CONCURRENCY"])
    s.allowed_domains = [d.lower().strip() for d in s.allowed_domains if d.strip()]
    s.concurrency = max(1, min(int(s.concurrency), 16))
    return s
