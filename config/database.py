"""
PostgreSQL database connection management
"""
import asyncpg
from typing import Optional, List, Dict, Any
import logging

logger = logging.getLogger(__name__)


class Database:
    """Async PostgreSQL database manager with connection pooling"""
    
    def __init__(self, url: str):
        self.url = url
        self.pool: Optional[asyncpg.Pool] = None
    
    async def connect(self):
        """Create connection pool"""
        try:
            self.pool = await asyncpg.create_pool(
                self.url,
                min_size=1,
                max_size=5,
                command_timeout=60
            )
            logger.info("Database connection pool established")
        except Exception as e:
            logger.error(f"Failed to connect to database: {e}")
            raise
    
    async def disconnect(self):
        """Close connection pool"""
        if self.pool:
            await self.pool.close()
            logger.info("Database connection pool closed")
    
    async def execute(self, query: str, *args) -> str:
        """Execute a query (INSERT, UPDATE, DELETE)"""
        async with self.pool.acquire() as conn:
            return await conn.execute(query, *args)
    
    async def fetch(self, query: str, *args) -> List[asyncpg.Record]:
        """Fetch multiple rows"""
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)
    
    async def fetchrow(self, query: str, *args) -> Optional[asyncpg.Record]:
        """Fetch single row"""
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(query, *args)
    
    async def fetchval(self, query: str, *args) -> Any:
        """Fetch single value"""
        async with self.pool.acquire() as conn:
            return await conn.fetchval(query, *args)
    
    async def initialize_schema(self):
        """Initialize database schema with multi-club support"""
        schema_sql = """
        -- Enable UUID extension
        CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
        
        -- Clubs table
        CREATE TABLE IF NOT EXISTS clubs (
            club_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_name VARCHAR(100) UNIQUE NOT NULL,
            scrape_url TEXT NOT NULL,
            circle_id VARCHAR(100),
            daily_quota BIGINT NOT NULL DEFAULT 1000000,
            quota_period VARCHAR(10) NOT NULL DEFAULT 'daily',
            timezone VARCHAR(100) NOT NULL DEFAULT 'Europe/Amsterdam',
            scrape_time TIME NOT NULL DEFAULT '16:00',
            bomb_trigger_days INTEGER NOT NULL DEFAULT 3,
            bomb_countdown_days INTEGER NOT NULL DEFAULT 7,
            bombs_enabled BOOLEAN DEFAULT TRUE,
            is_active BOOLEAN DEFAULT TRUE,
            report_channel_id BIGINT,
            alert_channel_id BIGINT,
            monthly_info_channel_id BIGINT,
            monthly_info_message_id BIGINT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Migration: Add circle_id column if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='clubs' AND column_name='circle_id'
            ) THEN
                ALTER TABLE clubs ADD COLUMN circle_id VARCHAR(100);
                RAISE NOTICE 'Added circle_id column to clubs';
            END IF;
        END $$;
        
        -- Migration: Add monthly info tracking columns if they don't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='clubs' AND column_name='monthly_info_channel_id'
            ) THEN
                ALTER TABLE clubs ADD COLUMN monthly_info_channel_id BIGINT;
                ALTER TABLE clubs ADD COLUMN monthly_info_message_id BIGINT;
                RAISE NOTICE 'Added monthly_info tracking columns to clubs';
            END IF;
        END $$;
        
        -- Migration: Add live board columns if they don't exist.
        -- A NULL live_board_channel_id means the feature is off for that club —
        -- it is opt-in, so no club is polled until an admin sets a channel.
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='live_board_channel_id'
            ) THEN
                ALTER TABLE clubs ADD COLUMN live_board_channel_id BIGINT;
                ALTER TABLE clubs ADD COLUMN live_board_message_id BIGINT;
                ALTER TABLE clubs ADD COLUMN live_board_day DATE;
                RAISE NOTICE 'Added live board columns to clubs';
            END IF;
        END $$;

        -- Migration: Add guild_id column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='guild_id'
            ) THEN
                ALTER TABLE clubs ADD COLUMN guild_id BIGINT;
                RAISE NOTICE 'Added guild_id column to clubs';
            END IF;
        END $$;

        -- Migration: Add bombs_enabled column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='bombs_enabled'
            ) THEN
                ALTER TABLE clubs ADD COLUMN bombs_enabled BOOLEAN DEFAULT TRUE;
                RAISE NOTICE 'Added bombs_enabled column to clubs';
            END IF;
        END $$;

        -- Migration: Add quota_period column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='quota_period'
            ) THEN
                ALTER TABLE clubs ADD COLUMN quota_period VARCHAR(10) NOT NULL DEFAULT 'daily';
                RAISE NOTICE 'Added quota_period column to clubs';
            END IF;
        END $$;

        -- Migration: Add public_enabled column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='public_enabled'
            ) THEN
                ALTER TABLE clubs ADD COLUMN public_enabled BOOLEAN NOT NULL DEFAULT FALSE;
                RAISE NOTICE 'Added public_enabled column to clubs';
            END IF;
        END $$;

        -- Migration: Add public_slug column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='public_slug'
            ) THEN
                ALTER TABLE clubs ADD COLUMN public_slug TEXT;
                RAISE NOTICE 'Added public_slug column to clubs';
            END IF;
        END $$;

        -- Migration: Set public_slug from circle_id (authoritative source)
        -- Clubs sharing a circle_id get suffixes: 481227375, 481227375-2, 481227375-3, ...
        DO $$
        BEGIN
            UPDATE clubs SET public_slug = NULL;
            UPDATE clubs c
            SET public_slug = CASE WHEN ranked.rn = 1 THEN ranked.circle_id
                                   ELSE ranked.circle_id || '-' || ranked.rn::text END
            FROM (
                SELECT club_id, circle_id,
                       ROW_NUMBER() OVER (PARTITION BY circle_id ORDER BY club_name, club_id) AS rn
                FROM clubs
                WHERE circle_id IS NOT NULL AND circle_id != ''
            ) ranked
            WHERE c.club_id = ranked.club_id;
            RAISE NOTICE 'Synced public_slug from circle_id';
        END $$;

        -- Migration: Create partial unique index on public_slug if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_indexes
                WHERE tablename = 'clubs' AND indexname = 'clubs_public_slug_unique'
            ) THEN
                CREATE UNIQUE INDEX clubs_public_slug_unique ON clubs(public_slug) WHERE public_slug IS NOT NULL;
                RAISE NOTICE 'Created unique index on public_slug';
            END IF;
        END $$;

        -- Members table
        CREATE TABLE IF NOT EXISTS members (
            member_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            trainer_id VARCHAR(50),
            trainer_name VARCHAR(100) NOT NULL,
            join_date DATE NOT NULL,
            is_active BOOLEAN DEFAULT TRUE,
            manually_deactivated BOOLEAN DEFAULT FALSE,
            last_seen DATE NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Migration: Add club_id column if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='members' AND column_name='club_id'
            ) THEN
                ALTER TABLE members ADD COLUMN club_id UUID REFERENCES clubs(club_id) ON DELETE CASCADE;
                RAISE NOTICE 'Added club_id column to members';
            END IF;
        END $$;
        
        -- Migration: Add trainer_id column if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='members' AND column_name='trainer_id'
            ) THEN
                ALTER TABLE members ADD COLUMN trainer_id VARCHAR(50);
                RAISE NOTICE 'Added trainer_id column';
            END IF;
        END $$;
        
        -- Migration: Add manually_deactivated column if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='members' AND column_name='manually_deactivated'
            ) THEN
                ALTER TABLE members ADD COLUMN manually_deactivated BOOLEAN DEFAULT FALSE;
                RAISE NOTICE 'Added manually_deactivated column';
            END IF;
        END $$;
        
        -- Quota history table
        CREATE TABLE IF NOT EXISTS quota_history (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            member_id UUID NOT NULL REFERENCES members(member_id) ON DELETE CASCADE,
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            date DATE NOT NULL,
            cumulative_fans BIGINT NOT NULL,
            expected_fans BIGINT NOT NULL,
            deficit_surplus BIGINT NOT NULL,
            days_behind INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(member_id, date)
        );
        
        -- Migration: Add club_id to quota_history if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='quota_history' AND column_name='club_id'
            ) THEN
                ALTER TABLE quota_history ADD COLUMN club_id UUID REFERENCES clubs(club_id) ON DELETE CASCADE;
                RAISE NOTICE 'Added club_id column to quota_history';
            END IF;
        END $$;
        
        -- Bombs table
        CREATE TABLE IF NOT EXISTS bombs (
            bomb_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            member_id UUID NOT NULL REFERENCES members(member_id) ON DELETE CASCADE,
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            activation_date DATE NOT NULL,
            days_remaining INTEGER NOT NULL,
            is_active BOOLEAN DEFAULT TRUE,
            deactivation_date DATE,
            last_countdown_update DATE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Migration: Add last_countdown_update column to bombs if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='bombs' AND column_name='last_countdown_update'
            ) THEN
                ALTER TABLE bombs ADD COLUMN last_countdown_update DATE;
                UPDATE bombs SET last_countdown_update = activation_date WHERE last_countdown_update IS NULL;
                RAISE NOTICE 'Added last_countdown_update column to bombs table';
            END IF;
        END $$;
        
        -- Migration: Add club_id to bombs if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='bombs' AND column_name='club_id'
            ) THEN
                ALTER TABLE bombs ADD COLUMN club_id UUID REFERENCES clubs(club_id) ON DELETE CASCADE;
                RAISE NOTICE 'Added club_id column to bombs';
            END IF;
        END $$;
        
        -- Quota requirements table
        CREATE TABLE IF NOT EXISTS quota_requirements (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            effective_date DATE NOT NULL,
            daily_quota BIGINT NOT NULL,
            set_by VARCHAR(100),
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Migration: Add club_id to quota_requirements if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='quota_requirements' AND column_name='club_id'
            ) THEN
                ALTER TABLE quota_requirements ADD COLUMN club_id UUID REFERENCES clubs(club_id) ON DELETE CASCADE;
                RAISE NOTICE 'Added club_id column to quota_requirements';
            END IF;
        END $$;
        
        -- Scrape history table
        CREATE TABLE IF NOT EXISTS scrape_history (
            scrape_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            scrape_date TIMESTAMPTZ NOT NULL,
            success BOOLEAN NOT NULL,
            error_message TEXT,
            members_scraped INTEGER,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Migration: Add club_id to scrape_history if it doesn't exist
        DO $$ 
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns 
                WHERE table_name='scrape_history' AND column_name='club_id'
            ) THEN
                ALTER TABLE scrape_history ADD COLUMN club_id UUID REFERENCES clubs(club_id) ON DELETE CASCADE;
                RAISE NOTICE 'Added club_id column to scrape_history';
            END IF;
        END $$;
        
        -- Bot settings table
        CREATE TABLE IF NOT EXISTS bot_settings (
            setting_key VARCHAR(100) PRIMARY KEY,
            setting_value TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- User links table
        CREATE TABLE IF NOT EXISTS user_links (
            discord_user_id BIGINT PRIMARY KEY,
            member_id UUID NOT NULL REFERENCES members(member_id) ON DELETE CASCADE,
            notify_on_bombs BOOLEAN DEFAULT TRUE,
            notify_on_deficit BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        
        -- Scrape locks table
        CREATE TABLE IF NOT EXISTS scrape_locks (
            club_id UUID PRIMARY KEY REFERENCES clubs(club_id) ON DELETE CASCADE,
            locked_at TIMESTAMPTZ NOT NULL,
            locked_by VARCHAR(100) NOT NULL
        );
        
        -- Club rank history table
        CREATE TABLE IF NOT EXISTS club_rank_history (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            date DATE NOT NULL,
            club_rank INTEGER,
            monthly_rank INTEGER,
            scraped_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(club_id, date)
        );

        -- Migration: Add club_rank_history table if it doesn't exist (handled by CREATE TABLE IF NOT EXISTS above)
        CREATE INDEX IF NOT EXISTS idx_club_rank_history_club_date
            ON club_rank_history(club_id, date DESC);

        -- Indexes for performance
        CREATE INDEX IF NOT EXISTS idx_members_club_id ON members(club_id);
        -- club + date covers "latest day of a club" and "club on a day" lookups;
        -- (member_id, date) is already indexed by the UNIQUE constraint.
        CREATE INDEX IF NOT EXISTS idx_quota_history_club_date ON quota_history(club_id, date);
        DROP INDEX IF EXISTS idx_quota_history_club_id;
        DROP INDEX IF EXISTS idx_quota_history_member_date;
        CREATE INDEX IF NOT EXISTS idx_bombs_club_id ON bombs(club_id);
        CREATE INDEX IF NOT EXISTS idx_quota_requirements_club_id ON quota_requirements(club_id);
        CREATE INDEX IF NOT EXISTS idx_bombs_active
            ON bombs(member_id) WHERE is_active = TRUE;
        CREATE INDEX IF NOT EXISTS idx_members_active 
            ON members(is_active) WHERE is_active = TRUE;
        CREATE INDEX IF NOT EXISTS idx_members_trainer_id
            ON members(trainer_id);
        CREATE INDEX IF NOT EXISTS idx_quota_requirements_date
            ON quota_requirements(effective_date DESC);
        CREATE INDEX IF NOT EXISTS idx_user_links_member_id
            ON user_links(member_id);
        
        -- Unique constraint for trainer_id per club
        DROP INDEX IF EXISTS members_trainer_id_key;
        CREATE UNIQUE INDEX IF NOT EXISTS members_trainer_id_club_unique
            ON members(trainer_id, club_id) WHERE trainer_id IS NOT NULL;

        -- Migration: Add image_report_enabled column if it doesn't exist
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='image_report_enabled'
            ) THEN
                ALTER TABLE clubs ADD COLUMN image_report_enabled BOOLEAN NOT NULL DEFAULT FALSE;
                RAISE NOTICE 'Added image_report_enabled column to clubs';
            END IF;
        END $$;

        -- Migration: report lines show the day's gain instead of the running surplus
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='report_daily_gain'
            ) THEN
                ALTER TABLE clubs ADD COLUMN report_daily_gain BOOLEAN NOT NULL DEFAULT FALSE;
                RAISE NOTICE 'Added report_daily_gain column to clubs';
            END IF;
        END $$;

        -- Migration: per-club look of the report and live board, only what was
        -- changed ({"report": {...}, "live": {...}}); see services/embed_style.py
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='embed_style'
            ) THEN
                ALTER TABLE clubs ADD COLUMN embed_style JSONB NOT NULL DEFAULT '{}'::jsonb;
                RAISE NOTICE 'Added embed_style column to clubs';
            END IF;
        END $$;

        -- Migration: how "days behind" is counted, for the report and for bombs.
        -- 'streak' = days in a row under quota, 'quota' = deficit / daily quota
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='days_behind_mode'
            ) THEN
                ALTER TABLE clubs ADD COLUMN days_behind_mode TEXT NOT NULL DEFAULT 'streak';
                RAISE NOTICE 'Added days_behind_mode column to clubs';
            END IF;
        END $$;

        -- Migration: Add last_report_date column if it doesn't exist.
        -- The club's local date of its last scheduled daily report. The tick
        -- claims a date here before running, so a restart inside a club's
        -- trigger hour can't re-post a report that already went out.
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='last_report_date'
            ) THEN
                ALTER TABLE clubs ADD COLUMN last_report_date DATE;
                RAISE NOTICE 'Added last_report_date column to clubs';
            END IF;
        END $$;

        -- Set when a daily report is claimed, cleared once its data is saved.
        -- Whatever is still set after a restart gets queued again.
        ALTER TABLE clubs ADD COLUMN IF NOT EXISTS report_pending_since TIMESTAMPTZ;

        -- Broken channels a club was already told about.
        CREATE TABLE IF NOT EXISTS club_notices (
            club_id     UUID        NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            kind        TEXT        NOT NULL,
            channel_id  BIGINT      NOT NULL,
            sent_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (club_id, kind, channel_id)
        );

        -- Migration: Add transfer_channel_id column if it doesn't exist.
        -- Where new transfer requests are announced. NULL means no announcement —
        -- the queue is still readable with /transfer_queue and on the dashboard.
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='transfer_channel_id'
            ) THEN
                ALTER TABLE clubs ADD COLUMN transfer_channel_id BIGINT;
                RAISE NOTICE 'Added transfer_channel_id column to clubs';
            END IF;
        END $$;

        -- Migration: Add period_anchor_date column if it doesn't exist.
        -- The first day of any biweek in a club's own 14-day cycle. NULL keeps
        -- biweeks on calendar blocks (1st-14th, 15th-28th, 29th-end).
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name='clubs' AND column_name='period_anchor_date'
            ) THEN
                ALTER TABLE clubs ADD COLUMN period_anchor_date DATE;
                RAISE NOTICE 'Added period_anchor_date column to clubs';
            END IF;
        END $$;

        -- Transfer requests: someone queues for a spot in another club and a
        -- club leader approves or rejects it. Replaces the hand-run flow where
        -- people posted their trainer ID in a channel and pinged a mod, which
        -- left no record of who was still waiting once the messages scrolled off.
        --
        -- from_club_id is NULL for anyone arriving from outside the tracked
        -- clubs; from_club_name then carries whatever they typed instead.
        CREATE TABLE IF NOT EXISTS transfer_requests (
            request_id          UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            to_club_id          UUID        NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            from_club_id        UUID        REFERENCES clubs(club_id) ON DELETE SET NULL,
            from_club_name      TEXT,
            discord_user_id     BIGINT      NOT NULL,
            discord_name        TEXT        NOT NULL,
            trainer_name        TEXT        NOT NULL,
            trainer_id          TEXT,
            note                TEXT,
            status              TEXT        NOT NULL DEFAULT 'pending',
            decided_by_name     TEXT,
            decided_at          TIMESTAMPTZ,
            decision_note       TEXT,
            announce_channel_id BIGINT,
            announce_message_id BIGINT,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- One open request per person per club. Running the command again edits
        -- the request that exists rather than taking a second place in the same
        -- queue, and a decided request never blocks a later re-application.
        CREATE UNIQUE INDEX IF NOT EXISTS transfer_requests_one_pending
            ON transfer_requests(to_club_id, discord_user_id) WHERE status = 'pending';

        CREATE INDEX IF NOT EXISTS idx_transfer_requests_queue
            ON transfer_requests(to_club_id, status, created_at);
        CREATE INDEX IF NOT EXISTS idx_transfer_requests_user
            ON transfer_requests(discord_user_id, status);

        -- Audit log table (web dashboard actions)
        CREATE TABLE IF NOT EXISTS audit_logs (
            id          UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            actor_id    TEXT        NOT NULL,
            actor_name  TEXT        NOT NULL,
            action      TEXT        NOT NULL,
            entity_type TEXT        NOT NULL,
            entity_id   TEXT,
            club_id     UUID        REFERENCES clubs(club_id) ON DELETE CASCADE,
            details     JSONB,
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_audit_logs_club_created
            ON audit_logs(club_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_created
            ON audit_logs(created_at DESC);

        -- Club editor role permissions: which Discord roles may manage which club.
        -- A user holding any of a club's bound roles can manage that club (but not others).
        -- Holding any editor role also grants the ability to create new clubs.
        CREATE TABLE IF NOT EXISTS club_role_permissions (
            club_id UUID NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            role_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (club_id, role_id)
        );

        CREATE INDEX IF NOT EXISTS idx_club_role_permissions_role
            ON club_role_permissions(role_id);

        -- Guild manager roles: a role that can manage EVERY club in its guild
        -- (create, edit, delete, assign club editors) — role-based equivalent of
        -- a Discord administrator for this bot. Does NOT include the ability to
        -- assign manager roles (that stays Discord-admin only).
        CREATE TABLE IF NOT EXISTS guild_manager_roles (
            guild_id BIGINT NOT NULL,
            role_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (guild_id, role_id)
        );

        CREATE INDEX IF NOT EXISTS idx_guild_manager_roles_role
            ON guild_manager_roles(role_id);

        -- External API usage log: one row per outbound request to a third-party
        -- API (uma.moe circle/profile data, gametora portraits). Powers the
        -- owner-only API analytics page so we can watch volume, error/429 rate
        -- and rate-limit headroom now that the bot makes more requests.
        CREATE TABLE IF NOT EXISTS api_usage (
            id          BIGSERIAL   PRIMARY KEY,
            provider    TEXT        NOT NULL,   -- 'uma.moe' | 'gametora'
            endpoint    TEXT        NOT NULL,   -- 'circles' | 'profile' | 'portrait'
            status_code INTEGER,                -- HTTP status, NULL on network error
            ok          BOOLEAN     NOT NULL,   -- request succeeded
            duration_ms INTEGER,                -- round-trip latency
            context     TEXT,                   -- free-form: circle/viewer/card id, caller
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_api_usage_created
            ON api_usage(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_api_usage_provider_created
            ON api_usage(provider, created_at DESC);
        DROP INDEX IF EXISTS idx_api_usage_endpoint_created;

        -- Channel name templates: rename a Discord channel (typically a locked
        -- voice channel used as a display board) to show a club's live figures.
        -- A row per channel rather than a column per club, so one club can drive
        -- several channels — rank in one, monthly fans in another.
        --
        -- last_rendered holds the name this bot last wrote. Discord throttles
        -- renames hard (2 per 10 minutes, per channel), so the updater compares
        -- against it and skips the API call entirely when nothing changed.
        CREATE TABLE IF NOT EXISTS club_channel_names (
            id            UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            club_id       UUID        NOT NULL REFERENCES clubs(club_id) ON DELETE CASCADE,
            channel_id    BIGINT      NOT NULL UNIQUE,
            template      TEXT        NOT NULL,
            enabled       BOOLEAN     NOT NULL DEFAULT TRUE,
            last_rendered TEXT,
            last_updated  TIMESTAMPTZ,
            created_at    TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_club_channel_names_club
            ON club_channel_names(club_id);

        -- Where the Uma Musume event feed is announced. One channel per guild;
        -- the feed is game-wide news, not per-club, so it is keyed by guild
        -- rather than hanging off clubs.
        CREATE TABLE IF NOT EXISTS event_feed_channels (
            guild_id     BIGINT      PRIMARY KEY,
            channel_id   BIGINT      NOT NULL,
            ping_role_id BIGINT,
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            updated_at   TIMESTAMPTZ DEFAULT NOW()
        );

        -- Every event key already posted. GameTora publishes schedules ahead of
        -- time and re-serves the same entries on every poll, so "is this new"
        -- can only be answered against our own record of what went out.
        --
        -- Rows are never deleted: an expired event that reappears in the feed
        -- must not be announced a second time.
        CREATE TABLE IF NOT EXISTS announced_events (
            event_key    TEXT        PRIMARY KEY,
            kind         VARCHAR(32) NOT NULL,
            name         TEXT        NOT NULL,
            start_ts     BIGINT      NOT NULL,
            end_ts       BIGINT,
            announced_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- umapyoi keys carry the full notice title slug, longer than 64 chars.
        ALTER TABLE announced_events ALTER COLUMN event_key TYPE TEXT;

        -- Recruiting board on the website. Images live in the DB so they ride
        -- along with the daily backup and need no volume on the web container.
        CREATE TABLE IF NOT EXISTS recruit_images (
            image_id         UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            owner_discord_id BIGINT      NOT NULL,
            content_type     TEXT        NOT NULL,
            data             BYTEA       NOT NULL,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- One listing per tracked club. Its stats are read live from the club's
        -- own scrape data, so nothing about the numbers is stored here.
        CREATE TABLE IF NOT EXISTS recruit_club_posts (
            club_id          UUID        PRIMARY KEY REFERENCES clubs(club_id) ON DELETE CASCADE,
            headline         TEXT        NOT NULL DEFAULT '',
            description      TEXT        NOT NULL DEFAULT '',
            discord_invite   TEXT,
            discord_required BOOLEAN     NOT NULL DEFAULT FALSE,
            min_daily_fans   BIGINT,
            language         TEXT,
            tags             TEXT[]      NOT NULL DEFAULT '{}',
            accent           TEXT,
            banner_image_id  UUID        REFERENCES recruit_images(image_id) ON DELETE SET NULL,
            is_open          BOOLEAN     NOT NULL DEFAULT TRUE,
            updated_by_id    BIGINT,
            updated_by_name  TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            bumped_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- One LFC post per Discord account. stats is a snapshot of the trainer's
        -- uma.moe profile, refreshed about daily by the recruit stats task.
        CREATE TABLE IF NOT EXISTS recruit_player_posts (
            post_id          UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            discord_user_id  BIGINT      NOT NULL UNIQUE,
            discord_name     TEXT        NOT NULL,
            discord_avatar   TEXT,
            trainer_id       TEXT        NOT NULL,
            trainer_name     TEXT        NOT NULL,
            min_grade        TEXT,
            daily_fans       BIGINT,
            description      TEXT        NOT NULL DEFAULT '',
            language         TEXT,
            tags             TEXT[]      NOT NULL DEFAULT '{}',
            stats            JSONB,
            stats_updated_at TIMESTAMPTZ,
            is_open          BOOLEAN     NOT NULL DEFAULT TRUE,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            bumped_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- Board numbers for a club, straight from uma.moe. Filled when a listing
        -- is saved and refreshed every few hours, so it never waits on the daily
        -- check (which a club without a report channel may never get).
        CREATE TABLE IF NOT EXISTS recruit_club_stats (
            club_id     UUID        PRIMARY KEY REFERENCES clubs(club_id) ON DELETE CASCADE,
            stats       JSONB,
            checked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ
        );

        CREATE INDEX IF NOT EXISTS idx_recruit_player_posts_trainer
            ON recruit_player_posts(trainer_id);
        CREATE INDEX IF NOT EXISTS idx_recruit_club_posts_bumped
            ON recruit_club_posts(bumped_at DESC) WHERE is_open;
        CREATE INDEX IF NOT EXISTS idx_recruit_player_posts_bumped
            ON recruit_player_posts(bumped_at DESC) WHERE is_open;

        -- Alliances: sister clubs sharing one leaderboard. A club is in at most
        -- one alliance. The owner club's managers rename it, kick clubs and
        -- decide if the leaderboard is public; other clubs can only leave.
        CREATE TABLE IF NOT EXISTS alliances (
            alliance_id    UUID        PRIMARY KEY DEFAULT uuid_generate_v4(),
            name           TEXT        NOT NULL,
            slug           TEXT        NOT NULL UNIQUE,
            owner_club_id  UUID        REFERENCES clubs(club_id) ON DELETE SET NULL,
            invite_code    TEXT        NOT NULL UNIQUE,
            is_public      BOOLEAN     NOT NULL DEFAULT FALSE,
            created_by_id  BIGINT,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS alliance_clubs (
            club_id      UUID        PRIMARY KEY REFERENCES clubs(club_id) ON DELETE CASCADE,
            alliance_id  UUID        NOT NULL REFERENCES alliances(alliance_id) ON DELETE CASCADE,
            joined_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_alliance_clubs_alliance
            ON alliance_clubs(alliance_id, joined_at);
        """
        
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(schema_sql)
            logger.info("Database schema initialized successfully with multi-club support and monthly info tracking")
        except Exception as e:
            logger.error(f"Failed to initialize schema: {e}")
            raise


# Global database instance
db = Database(url="")