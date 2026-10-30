-- One emoji per message: on a user row it's the reaction we put on their message,
-- on an assistant row it's the reaction they put on ours.
ALTER TABLE messages ADD COLUMN reaction TEXT;
