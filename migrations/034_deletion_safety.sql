-- A reused row number must never authorize deleting a different record.
CREATE TABLE deletion_identity (
    table_name TEXT NOT NULL,
    record_id  INTEGER NOT NULL,
    token      TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    PRIMARY KEY (table_name, record_id)
) WITHOUT ROWID;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'child', id FROM child;
CREATE TRIGGER child_deletion_identity_insert AFTER INSERT ON child BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('child', NEW.id);
END;
CREATE TRIGGER child_deletion_identity_delete AFTER DELETE ON child BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'child' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'teacher', id FROM teacher;
CREATE TRIGGER teacher_deletion_identity_insert AFTER INSERT ON teacher BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('teacher', NEW.id);
END;
CREATE TRIGGER teacher_deletion_identity_delete AFTER DELETE ON teacher BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'teacher' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'subject', id FROM subject;
CREATE TRIGGER subject_deletion_identity_insert AFTER INSERT ON subject BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('subject', NEW.id);
END;
CREATE TRIGGER subject_deletion_identity_delete AFTER DELETE ON subject BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'subject' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'schedule_period', id FROM schedule_period;
CREATE TRIGGER schedule_period_deletion_identity_insert AFTER INSERT ON schedule_period BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('schedule_period', NEW.id);
END;
CREATE TRIGGER schedule_period_deletion_identity_delete AFTER DELETE ON schedule_period BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'schedule_period' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'schedule_slot', id FROM schedule_slot;
CREATE TRIGGER schedule_slot_deletion_identity_insert AFTER INSERT ON schedule_slot BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('schedule_slot', NEW.id);
END;
CREATE TRIGGER schedule_slot_deletion_identity_delete AFTER DELETE ON schedule_slot BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'schedule_slot' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'schedule_override', id FROM schedule_override;
CREATE TRIGGER schedule_override_deletion_identity_insert AFTER INSERT ON schedule_override BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('schedule_override', NEW.id);
END;
CREATE TRIGGER schedule_override_deletion_identity_delete AFTER DELETE ON schedule_override BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'schedule_override' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'lesson_mark', id FROM lesson_mark;
CREATE TRIGGER lesson_mark_deletion_identity_insert AFTER INSERT ON lesson_mark BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('lesson_mark', NEW.id);
END;
CREATE TRIGGER lesson_mark_deletion_identity_delete AFTER DELETE ON lesson_mark BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'lesson_mark' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'textbook', id FROM textbook;
CREATE TRIGGER textbook_deletion_identity_insert AFTER INSERT ON textbook BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('textbook', NEW.id);
END;
CREATE TRIGGER textbook_deletion_identity_delete AFTER DELETE ON textbook BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'textbook' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'chapter', id FROM chapter;
CREATE TRIGGER chapter_deletion_identity_insert AFTER INSERT ON chapter BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('chapter', NEW.id);
END;
CREATE TRIGGER chapter_deletion_identity_delete AFTER DELETE ON chapter BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'chapter' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'account', id FROM account;
CREATE TRIGGER account_deletion_identity_insert AFTER INSERT ON account BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('account', NEW.id);
END;
CREATE TRIGGER account_deletion_identity_delete AFTER DELETE ON account BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'account' AND record_id = OLD.id;
END;

INSERT INTO deletion_identity (table_name, record_id) SELECT 'session', id FROM session;
CREATE TRIGGER session_deletion_identity_insert AFTER INSERT ON session BEGIN
    INSERT OR REPLACE INTO deletion_identity (table_name, record_id) VALUES ('session', NEW.id);
END;
CREATE TRIGGER session_deletion_identity_delete AFTER DELETE ON session BEGIN
    DELETE FROM deletion_identity WHERE table_name = 'session' AND record_id = OLD.id;
END;

-- Queue IDs survive acknowledgements from previous workers.
ALTER TABLE pending_file_delete RENAME TO pending_file_delete_old;
CREATE TABLE pending_file_delete (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    path         TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_try_at  TEXT,
    available_at TEXT
);
INSERT INTO pending_file_delete (id, path, created_at, attempts, last_try_at)
SELECT id, path, created_at, attempts, last_try_at FROM pending_file_delete_old;
DROP TABLE pending_file_delete_old;

ALTER TABLE feature_state RENAME TO feature_state_old;
CREATE TABLE feature_state (
    name       TEXT PRIMARY KEY,
    ok         INTEGER NOT NULL CHECK (ok IN (0, 1)),
    checked_at TEXT NOT NULL
);
INSERT INTO feature_state
SELECT name, ok, checked_at FROM feature_state_old WHERE ok IN (0, 1);
DROP TABLE feature_state_old;
