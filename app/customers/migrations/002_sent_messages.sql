-- Every message the agent sent, by provider id, so a swipe-reply to it can be resolved
-- to the exact text the user is replying to (one reply can be split into several messages).
CREATE TABLE sent_messages (
    provider_id TEXT PRIMARY KEY,
    message_row INTEGER,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX messages_channel_id ON messages(channel_message_id);
