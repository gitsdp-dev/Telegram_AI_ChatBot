-- ==============================================================================
-- Supabase Postgres Schema + Row Level Security (RLS)
-- ==============================================================================
-- Note: The bot auto-creates these tables on first connection if your Postgres
-- role has DDL privileges, or you can run this script once in Supabase SQL Editor.
-- Enabling RLS with NO anon policies ensures Supabase's public anon key cannot
-- read or modify any user data or quota tables.
-- ==============================================================================

CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    intro_sent INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'balanced',
    is_blocked INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id BIGINT PRIMARY KEY,
    chat_type TEXT NOT NULL,
    title TEXT,
    is_paused INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_chat_id ON turns(chat_id, id);

CREATE TABLE IF NOT EXISTS model_minute_usage (
    id BIGSERIAL PRIMARY KEY,
    model TEXT NOT NULL,
    ts DOUBLE PRECISION NOT NULL,
    tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_minute ON model_minute_usage(model, ts);

CREATE TABLE IF NOT EXISTS model_daily_usage (
    model TEXT NOT NULL,
    pt_date TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (model, pt_date)
);

CREATE TABLE IF NOT EXISTS user_usage (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    ts DOUBLE PRECISION NOT NULL,
    pt_date TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_usage_ts ON user_usage(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_user_usage_date ON user_usage(user_id, pt_date);

CREATE TABLE IF NOT EXISTS prompt_cache (
    cache_key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    response_text TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_media (
    token TEXT PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    file_id TEXT NOT NULL,
    media_kind TEXT NOT NULL,
    file_name TEXT,
    mime_type TEXT,
    file_size BIGINT,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS processed_updates (
    update_id BIGINT PRIMARY KEY,
    created_at DOUBLE PRECISION NOT NULL
);

ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE chats ENABLE ROW LEVEL SECURITY;
ALTER TABLE turns ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_minute_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_daily_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE prompt_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE pending_media ENABLE ROW LEVEL SECURITY;
ALTER TABLE processed_updates ENABLE ROW LEVEL SECURITY;
