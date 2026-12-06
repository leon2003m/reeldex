-- Ask page: per-user chats over the library (Recent chats) and their messages. The user message
-- is {"text": ...}; the assistant message is the validated answer {"parts": [...], "followups":
-- [...], "checked": {...}} that only holds ids of rows the retrieval returned for that user.
-- Idempotent.
CREATE TABLE IF NOT EXISTS ask_chats (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ask_chats_user_idx ON ask_chats (user_id, updated_at DESC, id);

CREATE TABLE IF NOT EXISTS ask_messages (
    id uuid PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY,
    chat_id uuid NOT NULL REFERENCES ask_chats(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('user', 'assistant')),
    content jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ask_messages_chat_idx ON ask_messages (chat_id, seq);
