"""Single settings module. All values come from REELDEX_* env vars or a .env file."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REELDEX_",
        env_file=(".env", str(REPO_ROOT / "deploy/dev/.env")),
        extra="ignore",
    )

    database_url: str = "postgresql://reeldex:change-me@127.0.0.1:54329/reeldex"
    # File holding the Postgres password; it replaces any password in database_url, which then
    # needs only the user: postgresql://reeldex_web@postgres:5432/reeldex
    database_password_file: Path | None = None
    # Long-running processes (worker, bot, telegram) apply pending migrations on start, so an
    # update is pull + restart. Idempotent; a Postgres lock serialises containers starting at once.
    # The web app never migrates on Postgres: it waits until the schema is current.
    auto_migrate: bool = True
    # Bulk media root. Plain files only (may live on NTFS/FUSE: no symlinks/chmod).
    media_dir: Path = REPO_ROOT / "var" / "media"
    # Read-only dir with <platform>.cookies.txt (youtube, tiktok, instagram). Never written.
    secrets_dir: Path = REPO_ROOT / "secrets"
    default_user: str = "default"
    output_language: str = "en"  # language of generated entries (used by later stages)
    # the owner's wall clock: "today" for dates (the what-is-on page, Ask)
    timezone: str = "Europe/Berlin"

    # fetch
    ytdlp_format: str = "bv*[height<=720]+ba/b[height<=720]/b"
    fetch_timeout_s: int = 300
    # Download limits: a source over either is refused for good (no retries). A live stream is
    # always refused. Unknown duration is allowed; the size cap still applies. 0 = no limit.
    max_video_duration_s: int = 3 * 3600
    max_download_bytes: int = 4 * 1024**3
    # Egress proxy for yt-dlp only (deploy/ytdlp-egress: domain allowlist, no private ranges).
    # Empty = direct connection (tests, local runs). Example: http://ytdlp-egress:3128
    ytdlp_proxy: str = ""
    # SponsorBlock: crowd-sourced sponsor/ad segments (YouTube only; sends a 4-char hash prefix)
    sponsorblock: bool = True
    sponsorblock_url: str = "https://sponsor.ajay.app"

    # media
    frame_interval_s: float = 2.0  # fixed-interval frames
    scene_threshold: float = 0.3  # ffmpeg scene score for scene-change frames
    max_frames: int = 40
    frame_max_width: int = 768
    frame_dedup_distance: int = 5  # dhash hamming distance <= this => duplicate
    frame_dedup_color_delta: float = 12.0  # also differ in mean RGB by more than this to keep
    video_retention_days: int = 90  # 0 = keep every video (no expiry date is set)
    retention_sweep_interval_s: float = 3600.0  # idle poll of the video expiry sweep
    retention_sweep_batch: int = 50  # expired videos deleted per pass
    ffmpeg_timeout_s: int = 600

    # matrix capture bot (see reeldex.bot)
    matrix_homeserver: str = "http://127.0.0.1:18008"
    # Comma-separated "<mxid>=<reeldex user>" pairs; anyone else is ignored.
    # Example: REELDEX_MATRIX_ALLOWED_USERS=@leon:reeldex.local=leon
    matrix_allowed_users: str = ""
    # JSON credentials file (mode 600): {user_id, device_id?, access_token? | password?}.
    # Default: <secrets_dir>/matrix.json
    matrix_secrets_file: Path | None = None
    matrix_store_dir: Path = REPO_ROOT / "var" / "matrix-store"  # persistent E2EE crypto store
    matrix_max_upload_mb: int = 500
    matrix_sweep_s: float = 30.0  # periodic sweep for unsent notifications
    matrix_note_window_s: float = 600.0  # a link-less text this soon after a link is its note
    public_base_url: str = ""  # optional; used for result links, e.g. https://reeldex.example/

    # AI link: expiring read-only links for a public AI (see reeldex.ailink). reeldex only signs;
    # nginx (deploy/ai-link) verifies. The feature is off while the secret file does not exist.
    # Default: <secrets_dir>/ai_link_secret.conf
    ai_link_secret_file: Path | None = None
    ai_link_ttl_s: int = 900
    ai_link_base_url: str = ""  # public origin of the links; empty: public_base_url
    ai_export_port: int = 18171

    # telegram capture bot (see reeldex.telegram; optional, off unless configured)
    # Comma-separated "<numeric telegram user id>=<reeldex user>" pairs; anyone else is ignored.
    # Example: REELDEX_TELEGRAM_ALLOWED_USERS=123456789=leon
    telegram_allowed_users: str = ""
    # File holding the BotFather token (mode 600). Default: <secrets_dir>/telegram_bot_token
    telegram_bot_token_file: Path | None = None
    telegram_api_url: str = "https://api.telegram.org"
    # Bot API downloads are capped at 20 MB by Telegram; a lower value only tightens it.
    telegram_max_upload_mb: int = 20
    telegram_sweep_s: float = 30.0  # periodic sweep for unsent notifications
    telegram_poll_timeout_s: int = 30  # getUpdates long-poll timeout

    # asr (reeldex-asr service, Speakr/whisper-asr-webservice compatible)
    asr_base_url: str = "http://127.0.0.1:18090"
    asr_timeout_s: float = 900.0
    asr_diarize: bool = False
    asr_language: str | None = None  # None: auto-detect
    asr_voice_timeout_s: float = 60.0  # web dictation: the owner is waiting, fail fast

    # ocr
    ocr_min_chars: int = 3  # drop results with fewer alphanumeric characters
    ocr_min_score: float = 0.5  # per text line

    # llm (any OpenAI-compatible chat server; scheduling between clients is the server's job)
    llm_base_url: str = "http://127.0.0.1:8086"
    llm_api_key: str = ""  # sent as Bearer token if set; never logged
    # File holding the key (mode 600), used when llm_api_key is empty.
    # Default: <secrets_dir>/llm_api_key if it exists.
    llm_api_key_file: Path | None = None
    # Endpoint paths: llama.cpp uses /v1/...; Open WebUI uses /api/chat/completions, /api/models.
    llm_chat_path: str = "/v1/chat/completions"
    llm_models_path: str = "/v1/models"
    # PEM with the CA that signed an https llm_base_url (internal CA); None: default trust store.
    llm_ca_file: Path | None = None
    llm_vision: bool | None = None  # None: probe the server; True/False: skip the probe
    llm_model: str = ""  # empty: server default
    llm_timeout_s: float = 240.0
    llm_max_tokens: int = 5000  # extract completion budget per call

    # vision
    vision_max_frames: int = 6
    vision_max_tokens: int = 160
    vision_timeout_s: float = 90.0

    # extract
    extract_input_budget_chars: int = 18000  # whole user prompt; slots are ~16k tokens
    # a source whose text does not fit the budget is read in time-ordered parts of about that
    # size, each one extra call (extract_parts); beyond this many parts the rest is cut
    extract_max_chunks: int = 6
    extract_max_entries: int = 60
    # extra LLM calls that ask for named things the first answer missed (0 = off)
    extract_followup_max_calls: int = 8  # each call about 2-3 min on the local model
    # a busy server may take minutes to answer; budget + one call stay below the job lock
    extract_llm_timeout_s: float = 900.0
    extract_followup_budget_s: float = 2400.0
    # list completeness gate (listgate.py): code finds dated names in the OCR text and adds the
    # ones the model missed; a narrow LLM question settles only sentence-like candidates
    extract_list_gate: bool = True
    extract_gate_llm: bool = True
    extract_gate_llm_batch: int = 10  # candidate lines per question, at most one question
    extract_gate_min_items: int = 3  # fewer list-shaped lines than this: not a list, add nothing

    # links
    links_max_per_source: int = 5
    links_max_bytes: int = 2_000_000
    links_timeout_s: float = 10.0
    links_max_redirects: int = 3
    links_max_text_chars: int = 20000

    # saved links that are not videos: articles / web pages and photo posts
    page_max_bytes: int = 3_000_000
    page_timeout_s: float = 20.0
    page_min_chars: int = 300  # less readable text than this and the page is only a bookmark
    page_max_text_chars: int = 60000
    photo_max_images: int = 12  # per carousel
    photo_max_bytes: int = 12_000_000  # per downloaded image

    # reddit (see stages/reddit.py): official Data API, app-only OAuth. The app's credentials
    # are one line "client_id:client_secret" in a file (mode 600).
    # Default: <secrets_dir>/reddit_api. Optional: without it the archive below is used.
    reddit_credentials_file: Path | None = None
    reddit_api_url: str = "https://oauth.reddit.com"
    reddit_token_url: str = "https://www.reddit.com/api/v1/access_token"
    # Arctic Shift: a public archive of Reddit's JSON, needs no key; the fallback (and the
    # only source without credentials). Lags behind Reddit for very new posts.
    # Self-hosted Redlib (an internal container, see deploy/): tried after the official API and
    # before the archive. Empty = off. Example: http://redlib:8080
    reddit_redlib_url: str = ""
    reddit_redlib_max_bytes: int = 8_000_000  # one Redlib page
    reddit_archive: bool = True
    reddit_arctic_url: str = "https://arctic-shift.photon-reddit.com"
    reddit_max_bytes: int = 6_000_000  # one API answer
    reddit_fetch_limit: int = 150  # comments asked from the API per request
    reddit_min_score: int = 1  # comments below this are dropped (never a shared chain)
    reddit_max_comment_chars: int = 1500  # one comment, cut here
    # shared POST: best top-level comments, their best replies, and how many reply levels
    reddit_post_comments: int = 8
    reddit_post_replies: int = 2
    reddit_post_depth: int = 2
    # shared COMMENT: its best direct replies, and the best replies of those (shallow)
    reddit_comment_replies: int = 4
    reddit_reply_replies: int = 1
    reddit_max_thread_chars: int = 24000  # all kept comments of one source together

    # automatic picture for a place without any (Wikidata / Commons, the website a video named);
    # fetched once, stored in web_entry_image_dir, never hotlinked. See reeldex.autophoto.
    auto_photo: bool = True
    auto_photo_interval_s: float = 8.0  # between Wikimedia calls: 10 s held 25, 5 s got 429
    auto_photo_timeout_s: float = 15.0
    auto_photo_max_bytes: int = 8_000_000
    auto_photo_radius_m: int = 250  # a Wikidata item must lie this close to the entry
    auto_photo_retry_days: int = 30  # a "no match" is looked up again after this long
    # OpenStreetMap POI of the entry: found with Photon (local), its tags (image, wikimedia_commons,
    # wikidata, website) read from the OSM API. Overpass was tried and was down or timing out.
    auto_photo_osm_api_url: str = "https://api.openstreetmap.org/api/0.6"
    auto_photo_osm_interval_s: float = 1.5
    auto_photo_osm_radius_m: int = 80
    # last step: web image search, every candidate checked by the local vision model. Needs
    # search_url and a vision model; without them nothing is stored.
    auto_photo_search: bool = True
    # idle worker pass: translate recipes into the owner's language ahead of time (0 = off)
    recipe_translate_batch: int = 3  # recipes per pass
    recipe_translate_interval_s: float = 240.0  # idle poll (nothing to translate)
    # background sweep of the worker (only while no job is claimable): entries without any
    # auto-photo row yet. Passes run back to back while they find something; the interval is
    # only the pause after a pass that found nothing (x5 after an error / services down).
    auto_photo_sweep: bool = True
    auto_photo_sweep_batch: int = 5  # entries per pass
    auto_photo_sweep_interval_s: float = 240.0  # idle poll (nothing found)
    auto_photo_sweep_budget_s: float = 60.0  # no new entry is started after this long in a pass

    # Official homepage and menu of a place (homepage.py): the website tag of the matched OSM
    # object / Wikidata item, else a page a web search (or the model, with search and open tools)
    # found and code verified (the place's name and its street, postcode or city on the page; never
    # a portal or social network). Food and drink places also get their menu: its URL plus our own
    # copy (text, and the PDF itself), re-compared with the site now and then. Needs search_url
    # for everything but the OSM / Wikidata tags; the model is only a helper, code decides.
    homepage: bool = True
    homepage_retry_days: float = 30.0  # a "nothing found" is looked up again after this long
    homepage_max_pages: int = 5  # candidate pages opened per entry
    homepage_max_searches: int = 2  # web searches per entry (before the model agent)
    homepage_agent: bool = True  # the model searches and opens pages if the plain search fails
    homepage_agent_max_steps: int = 8
    homepage_agent_budget_s: float = 120.0
    homepage_stage_budget_s: float = 240.0  # per-video stage: no new entry is started after this
    menu: bool = True
    menu_recheck_days: float = 30.0  # menus change: the copy is compared with the site this often
    menu_max_pages: int = 6  # pages / PDFs opened per entry to find the menu
    menu_portal: bool = True  # second source: allowlisted menu portals (homepage.MENU_PORTALS)
    menu_portal_max_searches: int = 3  # web searches per entry for a portal menu
    menu_max_text_chars: int = 40_000  # stored text of one menu
    menu_pdf_max_bytes: int = 12_000_000  # a bigger PDF is not read at all; scans are read by OCR
    pdf_child_mem_mb: int = 512  # address-space limit of the child that parses a PDF
    pdf_child_timeout_s: float = 30.0  # wall-clock limit of that child; killed after it
    menu_max_images: int = 4  # menu pictures downloaded and read by OCR per place
    menu_image_max_bytes: int = 8_000_000  # a bigger picture is not read
    menu_image_max_pixels: int = 40_000_000  # a bigger picture is refused before it is decoded
    # background sweep (only while no job is claimable): back to back while it finds work
    homepage_sweep: bool = True
    homepage_sweep_batch: int = 3  # entries per pass
    homepage_sweep_interval_s: float = 240.0  # idle poll (nothing to do; x5 when services are down)
    homepage_sweep_budget_s: float = 150.0  # no new entry is started after this long in a pass

    # Calendar out (CalDAV via Radicale in its own container; empty URL: not offered in Settings)
    caldav_url: str = ""  # the address calendar apps are given
    calendar_dir: Path = Path("var/calendar/collections")  # Radicale's storage folder
    calendar_users_dir: Path = Path("var/calendar/users")  # holds the logins file Radicale reads
    calendar_sync_interval_s: float = 60.0

    # embeddings (llama.cpp --embeddings with bge-m3, CPU; see deploy/dev/compose.yaml)
    embed_base_url: str = "http://127.0.0.1:8087"
    embed_model: str = "bge-m3"
    embed_timeout_s: float = 60.0

    # geocode (Photon, local only; see deploy/dev/compose.yaml and scripts/photon_country.sh)
    geocoder: str = "none"  # "none" | "photon"
    photon_url: str = "http://127.0.0.1:18160"  # instance serving `photon_countries`
    photon_countries: str = "de"  # ISO codes the default instance has data for
    photon_urls: str = ""  # extra instances: "br=http://127.0.0.1:18161,at=http://..."
    # the index lives on a spinning disk: cold fuzzy lookups take 5-35 s, warm ones <1 s
    geocode_timeout_s: float = 60.0
    geocode_retries: int = 2  # extra tries per request before the stage skips (Photon down)
    geocode_retry_delay_s: float = 2.0
    # SearXNG for the place web-search fallback (JSON API); empty = fallback disabled
    search_url: str = ""
    # Politeness towards the engines behind SearXNG: a modest minimum spacing, a cap per geocode
    # run, and a high safety cap per rolling hour. SearXNG suspends refusing engines itself and
    # websearch.py backs off exponentially after failed / repeatedly empty searches, so these
    # are not meant to be the throughput bound.
    search_min_interval_s: float = 2.0
    search_max_per_run: int = 15
    search_max_per_hour: int = 600
    # background retry of places whose lookup was deferred (web search was temporarily denied);
    # runs only while the worker is idle. See geocode.retry_deferred / worker.geocode_retry_tick.
    geocode_retry: bool = True
    geocode_retry_batch: int = 3  # places per pass
    geocode_retry_interval_s: float = 600.0  # pause; a place is also not retried sooner than this
    # background web check of event dates (datecheck.py): entries with no usable date, or with
    # extracted dates that overlap and disagree, are searched for on the web and fixed only when
    # code verifies the page. Needs search_url; runs only while the worker is idle, back to back
    # while there are entries to check (the web search pacing below is the real bound).
    dates_verify: bool = True
    dates_verify_batch: int = 5  # entries per pass; the next pass follows at once
    dates_verify_interval_s: float = 900.0  # idle poll (nothing to check; x5 after an error)
    dates_verify_recheck_days: float = 14.0  # an entry is not looked up again sooner than this
    dates_verify_max_checks: int = 4  # unsuccessful lookups before an entry is left alone
    dates_verify_pages: int = 3  # result pages read per entry
    dates_verify_max_age_days: float = 400.0  # entries older than this are not searched for
    # Search-agent mode: the model itself searches, reformulates, opens pages and follows links
    # (native tool calling); code still verifies the quote. False: one fixed query, top pages.
    dates_verify_agent: bool = True
    dates_agent_max_steps: int = 12  # model turns per entry
    dates_agent_max_searches: int = 5
    dates_agent_max_pages: int = 6  # distinct pages opened per entry
    dates_agent_budget_s: float = 300.0  # wall time per entry
    dates_agent_chunk_chars: int = 6000  # page text per open() call
    event_types: bool = True  # the worker gives dated entries a short model-coined event type
    event_types_batch: int = 10  # entries per pass (one short model call each)
    event_types_interval_s: float = 300.0  # idle poll (nothing to type; x5 after an error)
    event_types_recheck_s: float = 6 * 3600.0  # an entry with an unusable answer waits this long
    event_types_max_checks: int = 4  # unusable answers before an entry is left alone

    # automatic duplicate merge (dedupe.py): after a video's geocoding and as a background tick
    dedupe_after_geocode: bool = True
    dedupe_enabled: bool = True  # the background tick (existing entries); False: only after videos
    # (the tick also finds the pairs of the /duplicates page)
    dedupe_llm: bool = True  # ask the model about borderline pairs; off: only clear cases merge
    dedupe_radius_m: float = 150.0  # exact-level positions closer than this are candidates
    dedupe_interval_s: float = 900.0  # idle poll (nothing merged or asked; x5 after an error)
    dedupe_batch: int = 10  # model questions per tick; the next tick follows at once
    dedupe_stage_llm: int = 1  # model questions per video (after its geocoding)
    dedupe_max_merges: int = 10  # merges per tick
    dedupe_retry_after_s: float = 7 * 86400.0  # an undecided pair is asked again after this

    # "Similar entries" on the entry page and the duplicate review page. Cosine distance of the
    # entry embeddings (0 = same text). bge-m3: related topics lie at about 0.25-0.4, the same
    # thing in other words below 0.1. Lower = stricter.
    similar_max_dist: float = 0.35
    duplicate_max_dist: float = 0.08  # closer than this: asked on /duplicates
    duplicate_scan_batch: int = 100  # entries compared per pass of the duplicate scan tick

    # web UI (`reeldex web`; read-only, behind oauth2-proxy; binds 127.0.0.1 unless --host)
    web_port: int = 18170
    # LOCAL DEV ONLY: act as this reeldex user without any identity header.
    web_dev_user: str | None = None
    web_page_size: int = 25
    web_semantic_search: bool = True  # embed the query; degrades to text-only if embed is down
    web_semantic_timeout_s: float = 4.0
    # Protomaps PMTiles basemap (scripts/fetch_tiles.sh); the map shows pins only if missing
    web_tiles_file: Path = REPO_ROOT / "var" / "tiles" / "basemap.pmtiles"
    # AGPL-3.0 section 13: where the Corresponding Source of this running version can be had. The
    # /source page (linked from the account menu) always exists; with a URL it also links there,
    # to the exact commit when git_commit is set (build ARG REELDEX_GIT_COMMIT in the image).
    web_source_url: str = ""
    git_commit: str = ""
    # Profile photos uploaded in the web UI (WebP, <user id>/<token>-<size>.webp). The one
    # directory the web app writes to; the media dir stays read-only for it.
    web_avatar_dir: Path = REPO_ROOT / "var" / "avatars"
    # The owner's own photos on entries (WebP, <user id>/<token>-<size>.webp): the second
    # directory the web app writes to. The worker mounts it too, to delete files of removed
    # entries and accounts (purge_items kind entry_image).
    web_entry_image_dir: Path = REPO_ROOT / "var" / "entry-images"

    # render
    vault_dir: Path = REPO_ROOT / "var" / "vault"

    # memory sink: one short pointer document per source (full text stays in reeldex)
    memory_sink: str = "none"  # "none" | "supermemory"
    supermemory_url: str = "http://127.0.0.1:6767"
    supermemory_container_tag: str = "reeldex"
    supermemory_api_key: str = ""  # sent as Bearer token if set; never logged
    # File holding the key (mode 600), used when supermemory_api_key is empty.
    # Default: <secrets_dir>/supermemory_api_key if it exists.
    supermemory_api_key_file: Path | None = None
    supermemory_timeout_s: float = 15.0
    memory_attempts: int = 3  # tries per sync before it is marked failed (never fails the source)
    memory_retry_delay_s: float = 2.0

    # queue / worker
    max_attempts: int = 4
    backoff_base_s: float = 30.0
    backoff_max_s: float = 3600.0
    llm_down_retry_s: float = 90.0  # wait between tries while the model server is unavailable
    # A job waits for an unavailable model server (outage, 5xx, model not found) at most this
    # long in total, then fails with an error naming the outage so the owner is told (<= 0: never).
    llm_defer_max_s: float = 86400.0
    # A job that failed for a temporary reason (network, TLS, timeout, 5xx, 429, model server
    # gone) is queued again later with fresh attempts. The gaps between these revivals grow;
    # the last one repeats. No revival starts later than revive_window_s after the first
    # failure (<= 0: never revive).
    revive_gaps_s: list[float] = [3600.0, 14400.0, 43200.0, 86400.0]
    revive_window_s: float = 7 * 86400.0
    revive_interval_s: float = 60.0  # how often an idle worker looks for jobs that are due
    lock_timeout_s: float = 3600.0  # running job older than this is considered abandoned
    worker_poll_s: float = 2.0
    # Most jobs of one user that run at once (several workers); <= 0: no cap. Beyond that, other
    # users' jobs go first, so one bulk import cannot take every worker.
    max_running_per_user: int = 2
    purge_max_attempts: int = 10  # account-deletion cleanup items; then they stay 'failed'
    purge_batch: int = 20
    purge_lease_s: float = 600.0  # a claimed item that is not finished by then is retried
    log_level: str = "INFO"
    log_json: bool = True
    log_dir: Path | None = None  # set: each long-running process also writes <name>.log here
    log_keep_days: int = 30  # daily rotation, rotated files gzip-compressed, older ones deleted

    @model_validator(mode="after")
    def _apply_database_password_file(self):
        if self.database_password_file and not self.database_url.startswith("sqlite:"):
            password = self.database_password_file.read_text(encoding="utf-8").rstrip("\r\n")
            if not password:
                raise ValueError(f"{self.database_password_file}: empty database password file")
            parts = urlsplit(self.database_url)
            userinfo, at, hosts = parts.netloc.rpartition("@")
            user = userinfo.partition(":")[0]
            if not at or not user:
                raise ValueError("database_url needs a user name to use database_password_file")
            netloc = f"{user}:{quote(password, safe='')}@{hosts}"
            self.database_url = urlunsplit(parts._replace(netloc=netloc))
        return self

    @property
    def matrix_allowlist(self) -> dict[str, str]:
        return parse_allowlist(self.matrix_allowed_users)

    @property
    def telegram_allowlist(self) -> dict[int, str]:
        return parse_telegram_allowlist(self.telegram_allowed_users)

    def photon_url_for(self, cc: str) -> str | None:
        """Photon instance holding country `cc` (ISO alpha-2, lower case), or None."""
        extra = {
            k.strip().lower(): v.strip()
            for k, _, v in (i.partition("=") for i in self.photon_urls.split(",") if "=" in i)
        }
        if cc in extra:
            return extra[cc]
        have = {c.strip().lower() for c in self.photon_countries.split(",") if c.strip()}
        return self.photon_url if cc in have else None

    def llm_key(self) -> str:
        if self.llm_api_key:
            return self.llm_api_key
        path = self.llm_api_key_file or (self.secrets_dir / "llm_api_key")
        try:
            return path.read_text().strip()
        except FileNotFoundError:
            return ""

    def telegram_token(self) -> str:
        path = self.telegram_bot_token_file or (self.secrets_dir / "telegram_bot_token")
        try:
            return path.read_text().strip()
        except FileNotFoundError:
            return ""

    def supermemory_key(self) -> str:
        if self.supermemory_api_key:
            return self.supermemory_api_key
        path = self.supermemory_api_key_file or (self.secrets_dir / "supermemory_api_key")
        try:
            return path.read_text().strip()
        except FileNotFoundError:
            return ""

    @property
    def reddit_credentials_path(self) -> Path:
        return self.reddit_credentials_file or (self.secrets_dir / "reddit_api")

    def reddit_credentials(self) -> tuple[str, str] | None:
        """(client_id, client_secret) from the credentials file, None when absent or unusable.
        The content is never logged; a file others can read is warned about."""
        import logging
        import stat

        path = self.reddit_credentials_path
        try:
            mode = path.stat().st_mode
            raw = path.read_text().strip()
        except OSError:
            return None
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            logging.getLogger(__name__).warning(
                "%s is readable by group or others; chmod 600 it", path.name)
        cid, sep, secret = raw.partition(":")
        cid, secret = cid.strip(), secret.strip()
        return (cid, secret) if sep and cid and secret and "\n" not in raw else None

    @property
    def ai_link_secret_path(self) -> Path:
        return self.ai_link_secret_file or (self.secrets_dir / "ai_link_secret.conf")

    def ai_link_base(self) -> str:
        return (self.ai_link_base_url or self.public_base_url).strip().rstrip("/")

    @property
    def matrix_credentials_path(self) -> Path:
        return self.matrix_secrets_file or (self.secrets_dir / "matrix.json")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def parse_allowlist(raw: str) -> dict[str, str]:
    """'@a:hs=alice,@b:hs=bob' -> {'@a:hs': 'alice', ...}. Malformed items raise ValueError."""
    out: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        mxid, sep, user = item.partition("=")
        mxid, user = mxid.strip(), user.strip()
        if not sep or not user or not mxid.startswith("@") or ":" not in mxid:
            raise ValueError(f"bad allowlist item {item!r}; want @user:server=name")
        out[mxid] = user
    return out


def parse_telegram_allowlist(raw: str) -> dict[int, str]:
    """'123456=alice,789=bob' -> {123456: 'alice', 789: 'bob'}. The id must be a numeric Telegram
    user id (usernames can be changed and re-registered, so they are never accepted)."""
    out: dict[int, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        uid, sep, user = item.partition("=")
        uid, user = uid.strip(), user.strip()
        if not sep or not user or not (uid.isascii() and uid.isdigit()) or int(uid) <= 0:
            raise ValueError(f"bad telegram allowlist item {item!r}; want <numeric id>=name")
        out[int(uid)] = user
    return out
