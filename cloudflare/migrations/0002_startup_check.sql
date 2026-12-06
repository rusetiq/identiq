CREATE TABLE startup_check (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
);

INSERT INTO startup_check (id, enabled) VALUES (1, 1);
