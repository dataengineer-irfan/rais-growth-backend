import asyncio
import logging
from typing import AsyncGenerator, Dict, Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import text
from app.core.config import settings

logger = logging.getLogger("rais.database")

_db_bootstrap_loop: Optional[asyncio.AbstractEventLoop] = None
_db_ready_event: Optional[asyncio.Event] = None


def begin_db_bootstrap() -> asyncio.Event:
    """Marks that background DB init/seeding is underway on the current event loop."""
    global _db_bootstrap_loop, _db_ready_event
    loop = asyncio.get_running_loop()
    ev = asyncio.Event()
    _db_bootstrap_loop = loop
    _db_ready_event = ev
    return ev


def finish_db_bootstrap() -> None:
    """Signals waiting endpoints that background DB init/seeding has completed."""
    if _db_ready_event is not None:
        _db_ready_event.set()


async def wait_for_db_ready(timeout: float = 45.0) -> None:
    """Waits briefly if the lifespan DB bootstrap task on this loop is still running."""
    if _db_ready_event is None or _db_bootstrap_loop is None:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _db_bootstrap_loop is not running or _db_ready_event.is_set():
        return
    try:
        await asyncio.wait_for(_db_ready_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("Timed out after %.1fs waiting for background DB bootstrap", timeout)


def normalize_async_db_url(raw_url: str) -> tuple[str, Dict[str, Any]]:
    """Normalizes postgres:// / postgresql:// URLs cleanly for SQLAlchemy + asyncpg."""
    url = (raw_url or "").strip()
    connect_args: Dict[str, Any] = {}
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://") and "+asyncpg" not in url.split("://", 1)[0]:
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]

    if url.startswith("postgresql+asyncpg://"):
        parsed = urlparse(url)
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        filtered = []
        needs_ssl = False
        for k, v in pairs:
            lk = k.lower()
            if lk == "sslmode":
                if v.lower() in ("require", "verify-ca", "verify-full"):
                    needs_ssl = True
            elif lk == "channel_binding":
                continue
            else:
                filtered.append((k, v))
        if needs_ssl or any(h in (parsed.hostname or "") for h in ("neon.tech", "supabase.co", "render.com")):
            connect_args["ssl"] = "require"
        if "-pooler" in (parsed.hostname or ""):
            connect_args["statement_cache_size"] = 0
        url = urlunparse(parsed._replace(query=urlencode(filtered)))

    return url, connect_args


_db_url, _db_connect_args = normalize_async_db_url(settings.DATABASE_URL)

engine = create_async_engine(
    _db_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
    connect_args=_db_connect_args,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

class Base(DeclarativeBase):
    pass

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    await wait_for_db_ready()
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        
        # SQLite schema auto-migration for newly added columns
        if _db_url.startswith("sqlite"):
            def migrate_sqlite_schema(sync_conn):
                try:
                    # 1. Check reviews table
                    res = sync_conn.execute(text("PRAGMA table_info(reviews)"))
                    r_cols = [row[1] for row in res.fetchall()]
                    if r_cols and 'origin' not in r_cols:
                        sync_conn.execute(text("ALTER TABLE reviews ADD COLUMN origin VARCHAR(50) DEFAULT 'LOCAL_DIRECT'"))
                    
                    # 2. Check google_connections table
                    res_g = sync_conn.execute(text("PRAGMA table_info(google_connections)"))
                    g_cols = [row[1] for row in res_g.fetchall()]
                    if g_cols:
                        for col_name, col_type in [
                            ('token_expiry', 'DATETIME'),
                            ('location_id', 'VARCHAR(100)'),
                            ('location_name', 'VARCHAR(200)'),
                            ('scopes_granted', 'TEXT'),
                            ('updated_at', 'DATETIME')
                        ]:
                            if col_name not in g_cols:
                                sync_conn.execute(text(f"ALTER TABLE google_connections ADD COLUMN {col_name} {col_type}"))

                    # 3. Check youtube_queue_items cross-platform columns
                    res_yq = sync_conn.execute(text("PRAGMA table_info(youtube_queue_items)"))
                    yq_cols = [row[1] for row in res_yq.fetchall()]
                    if yq_cols:
                        for col_name, col_type in [
                            ('ig_status', "VARCHAR(50) DEFAULT 'PENDING'"),
                            ('ig_media_id', 'VARCHAR(100)'),
                            ('ig_url', 'VARCHAR(255)'),
                            ('ig_published_at', 'DATETIME'),
                            ('ig_error', 'TEXT'),
                            ('fb_status', "VARCHAR(50) DEFAULT 'PENDING'"),
                            ('fb_video_id', 'VARCHAR(100)'),
                            ('fb_url', 'VARCHAR(255)'),
                            ('fb_published_at', 'DATETIME'),
                            ('fb_error', 'TEXT'),
                            ('first_comment', 'TEXT'),
                            ('ig_comment_id', 'VARCHAR(100)'),
                            ('fb_comment_id', 'VARCHAR(100)'),
                            ('ai_analyzed', 'BOOLEAN DEFAULT 0')
                        ]:
                            if col_name not in yq_cols:
                                sync_conn.execute(text(f"ALTER TABLE youtube_queue_items ADD COLUMN {col_name} {col_type}"))

                    # 4. Check youtube_drive_settings cross-platform & auto-pilot flags
                    res_ys = sync_conn.execute(text("PRAGMA table_info(youtube_drive_settings)"))
                    ys_cols = [row[1] for row in res_ys.fetchall()]
                    if ys_cols:
                        for col_name, col_type in [
                            ('auto_publish_instagram', 'BOOLEAN DEFAULT 1'),
                            ('auto_publish_facebook', 'BOOLEAN DEFAULT 1'),
                            ('auto_post_immediately', 'BOOLEAN DEFAULT 1'),
                            ('auto_first_comment', 'BOOLEAN DEFAULT 1'),
                            ('encrypted_gemini_api_key', 'TEXT')
                        ]:
                            if col_name not in ys_cols:
                                sync_conn.execute(text(f"ALTER TABLE youtube_drive_settings ADD COLUMN {col_name} {col_type}"))

                    # 5. Additive columns for CRM, Catalog, Competitors & Media
                    additive_sqlite = {
                        "catalog_skus": [
                            ("selling_price", "FLOAT"),
                            ("price_unit", "VARCHAR(40)"),
                            ("stock_quantity", "INTEGER"),
                            ("updated_at", "DATETIME"),
                        ],
                        "competitor_snapshots": [
                            ("website_url", "VARCHAR(500)"),
                            ("public_offers", "TEXT"),
                            ("last_checked_at", "DATETIME"),
                            ("change_history_json", "TEXT"),
                            ("confidence", "VARCHAR(30) DEFAULT 'MANUAL'"),
                        ],
                        "b2b_leads": [
                            ("assigned_owner", "VARCHAR(100) DEFAULT 'Depot Sales Lead'"),
                            ("lead_score", "INTEGER DEFAULT 50"),
                            ("segment", "VARCHAR(50) DEFAULT 'General B2B'"),
                            ("last_interaction_at", "DATETIME"),
                            ("next_followup_at", "DATETIME"),
                            ("preferences_json", "TEXT"),
                            ("opted_out_whatsapp", "BOOLEAN DEFAULT 0"),
                            ("updated_at", "DATETIME"),
                        ],
                        "media_assets": [
                            ("media_type", "VARCHAR(30) DEFAULT 'image'"),
                            ("tags", "VARCHAR(300)"),
                            ("sku", "VARCHAR(50)"),
                            ("campaign_id", "INTEGER"),
                            ("file_hash", "VARCHAR(64)"),
                            ("usage_count", "INTEGER DEFAULT 0"),
                            ("thumbnail_url", "VARCHAR(500)"),
                        ],
                        "admin_accounts": [
                            ("token_version", "INTEGER DEFAULT 1"),
                        ],
                        "automation_settings": [
                            ("ga4_property_id", "VARCHAR(64)"),
                        ],
                        "customer_enquiries": [
                            ("line_items_json", "TEXT"),
                        ],
                    }
                    for tbl, cols in additive_sqlite.items():
                        res_t = sync_conn.execute(text(f"PRAGMA table_info({tbl})"))
                        existing_t = [row[1] for row in res_t.fetchall()]
                        if existing_t:
                            for col_name, col_type in cols:
                                if col_name not in existing_t:
                                    sync_conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_type}"))
                except Exception:
                    pass

            await conn.run_sync(migrate_sqlite_schema)
        else:
            def migrate_postgres_schema(sync_conn):
                existing_cols = {
                    (row[0], row[1])
                    for row in sync_conn.execute(
                        text(
                            "SELECT table_name, column_name FROM information_schema.columns "
                            "WHERE table_schema = 'public'"
                        )
                    ).fetchall()
                }
                pg_col_alters = [
                    ("catalog_skus", "selling_price", "DOUBLE PRECISION"),
                    ("catalog_skus", "price_unit", "VARCHAR(40)"),
                    ("catalog_skus", "stock_quantity", "INTEGER"),
                    ("catalog_skus", "updated_at", "TIMESTAMPTZ"),
                    ("competitor_snapshots", "website_url", "VARCHAR(500)"),
                    ("competitor_snapshots", "public_offers", "TEXT"),
                    ("competitor_snapshots", "last_checked_at", "TIMESTAMPTZ"),
                    ("competitor_snapshots", "change_history_json", "TEXT"),
                    ("competitor_snapshots", "confidence", "VARCHAR(30) DEFAULT 'MANUAL'"),
                    ("b2b_leads", "assigned_owner", "VARCHAR(100) DEFAULT 'Depot Sales Lead'"),
                    ("b2b_leads", "lead_score", "INTEGER DEFAULT 50"),
                    ("b2b_leads", "segment", "VARCHAR(50) DEFAULT 'General B2B'"),
                    ("b2b_leads", "last_interaction_at", "TIMESTAMPTZ"),
                    ("b2b_leads", "next_followup_at", "TIMESTAMPTZ"),
                    ("b2b_leads", "preferences_json", "TEXT"),
                    ("b2b_leads", "opted_out_whatsapp", "BOOLEAN DEFAULT FALSE"),
                    ("b2b_leads", "updated_at", "TIMESTAMPTZ"),
                    ("media_assets", "media_type", "VARCHAR(30) DEFAULT 'image'"),
                    ("media_assets", "tags", "VARCHAR(300)"),
                    ("media_assets", "sku", "VARCHAR(50)"),
                    ("media_assets", "campaign_id", "INTEGER"),
                    ("media_assets", "file_hash", "VARCHAR(64)"),
                    ("media_assets", "usage_count", "INTEGER DEFAULT 0"),
                    ("media_assets", "thumbnail_url", "VARCHAR(500)"),
                    ("admin_accounts", "token_version", "INTEGER NOT NULL DEFAULT 1"),
                    ("automation_settings", "ga4_property_id", "VARCHAR(64)"),
                    ("customer_enquiries", "line_items_json", "TEXT"),
                ]
                for tbl, col, col_def in pg_col_alters:
                    if (tbl, col) not in existing_cols:
                        stmt = f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {col_def}"
                        try:
                            sync_conn.execute(text(stmt))
                        except Exception as exc:
                            print(f"[DB MIGRATION WARNING] {stmt}: {exc}")

                # Expand media_assets.file_path from VARCHAR(500) -> TEXT on existing Neon Postgres tables
                try:
                    fp_type = sync_conn.execute(
                        text(
                            "SELECT data_type FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = 'media_assets' AND column_name = 'file_path'"
                        )
                    ).scalar()
                    if fp_type and fp_type.lower() != "text":
                        sync_conn.execute(text("ALTER TABLE media_assets ALTER COLUMN file_path TYPE TEXT"))
                except Exception as exc:
                    print(f"[DB MIGRATION WARNING] ALTER media_assets.file_path TYPE TEXT: {exc}")

                has_idx = sync_conn.execute(
                    text("SELECT 1 FROM pg_indexes WHERE indexname = 'ix_media_assets_file_hash'")
                ).scalar()
                if not has_idx:
                    try:
                        sync_conn.execute(
                            text("CREATE INDEX IF NOT EXISTS ix_media_assets_file_hash ON media_assets (file_hash)")
                        )
                    except Exception as exc:
                        print(f"[DB MIGRATION WARNING] ix_media_assets_file_hash: {exc}")

            await conn.run_sync(migrate_postgres_schema)

    if not _db_url.startswith("sqlite"):
        async with engine.connect() as ac_conn:
            ac_conn = await ac_conn.execution_options(isolation_level="AUTOCOMMIT")
            existing_enums = {
                row[0]
                for row in (
                    await ac_conn.execute(
                        text(
                            "SELECT e.enumlabel FROM pg_enum e "
                            "JOIN pg_type t ON e.enumtypid = t.oid "
                            "WHERE t.typname = 'leadstatus'"
                        )
                    )
                ).fetchall()
            }
            for enum_val in (
                "QUALIFIED",
                "INTERESTED",
                "QUOTATION_REQUESTED",
                "NOT_INTERESTED",
                "FOLLOW_UP_REQUIRED",
            ):
                if enum_val not in existing_enums:
                    try:
                        await ac_conn.execute(
                            text(f"ALTER TYPE leadstatus ADD VALUE IF NOT EXISTS '{enum_val}'")
                        )
                    except Exception as exc:
                        print(f"[DB MIGRATION WARNING] enum leadstatus add {enum_val}: {exc}")
