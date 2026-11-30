ALTER TABLE startup_check ADD COLUMN password_salt TEXT;
ALTER TABLE startup_check ADD COLUMN password_hash TEXT
    CHECK ((password_hash IS NULL) = (password_salt IS NULL));
