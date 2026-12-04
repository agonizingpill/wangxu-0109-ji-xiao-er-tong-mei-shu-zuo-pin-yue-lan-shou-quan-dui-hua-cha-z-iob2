-- Weight A/B evaluation tables for stores created before the evaluation feature.
CREATE TABLE IF NOT EXISTS eval_labeled_questions(
    ref TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    correct_work TEXT NOT NULL REFERENCES catalog_works(code),
    pass_code TEXT NOT NULL REFERENCES visitor_passes(code),
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_batches(
    code TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    trial_weights TEXT NOT NULL,
    current_weights TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('created','running','completed')),
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS eval_questions(
    batch TEXT NOT NULL REFERENCES eval_batches(code),
    position INTEGER NOT NULL CHECK(position>0),
    ref TEXT NOT NULL,
    query TEXT NOT NULL,
    correct_work TEXT NOT NULL,
    pass_code TEXT NOT NULL,
    scope_snapshot TEXT,
    scope_digest TEXT,
    PRIMARY KEY(batch,position),
    UNIQUE(batch,ref)
);
CREATE TABLE IF NOT EXISTS eval_pairs(
    batch TEXT NOT NULL,
    position INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','paired','void')),
    current_rank TEXT,
    trial_rank TEXT,
    current_ranking TEXT,
    trial_ranking TEXT,
    current_top3_hit INTEGER NOT NULL DEFAULT 0 CHECK(current_top3_hit IN (0,1)),
    trial_top3_hit INTEGER NOT NULL DEFAULT 0 CHECK(trial_top3_hit IN (0,1)),
    completed_at INTEGER,
    voided_at INTEGER,
    void_reason TEXT,
    recomputed_current_rank TEXT,
    recomputed_trial_rank TEXT,
    recomputed_at INTEGER,
    PRIMARY KEY(batch,position),
    FOREIGN KEY(batch,position) REFERENCES eval_questions(batch,position)
);
