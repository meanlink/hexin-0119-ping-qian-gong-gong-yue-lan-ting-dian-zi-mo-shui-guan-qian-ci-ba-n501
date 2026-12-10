CREATE TABLE tickets (
    id INTEGER PRIMARY KEY,
    ticket_no TEXT NOT NULL UNIQUE,
    node TEXT NOT NULL REFERENCES nodes(node),
    request_key TEXT,
    language TEXT NOT NULL,
    heard_term TEXT NOT NULL,
    normalized_term TEXT NOT NULL,
    label TEXT NOT NULL REFERENCES labels(label),
    title TEXT NOT NULL,
    aisle TEXT NOT NULL,
    fragment TEXT NOT NULL REFERENCES fragments(fragment),
    score REAL NOT NULL,
    issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(node, request_key)
);
