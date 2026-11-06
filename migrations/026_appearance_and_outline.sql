ALTER TABLE child ADD COLUMN theme TEXT NOT NULL DEFAULT 'light' CHECK(theme IN ('light', 'dark', 'system'));
ALTER TABLE child ADD COLUMN density TEXT NOT NULL DEFAULT 'comfortable' CHECK(density IN ('comfortable', 'compact'));
ALTER TABLE account ADD COLUMN theme TEXT NOT NULL DEFAULT 'light' CHECK(theme IN ('light', 'dark', 'system'));
ALTER TABLE account ADD COLUMN density TEXT NOT NULL DEFAULT 'comfortable' CHECK(density IN ('comfortable', 'compact'));
ALTER TABLE textbook ADD COLUMN outline_needs_review INTEGER NOT NULL DEFAULT 0;
