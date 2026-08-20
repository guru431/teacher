-- Как выглядит экран конкретного ребёнка. Одним сервисом пользуются
-- первоклассник и пятиклассник: семилетка теряется в мелком тексте и панелях,
-- одиннадцатилетний считает слишком крупный экран несерьёзным.
-- 'auto' — по классу (1–4 младший, дальше старший), родитель может поправить.
ALTER TABLE child ADD COLUMN ui_profile TEXT NOT NULL DEFAULT 'auto'
    CHECK (ui_profile IN ('auto', 'junior', 'senior'));

ALTER TABLE child ADD COLUMN text_scale TEXT NOT NULL DEFAULT 'normal'
    CHECK (text_scale IN ('normal', 'large'));

-- Доступность настраивается на ребёнка, а не системным параметром устройства:
-- планшет в семье общий.
ALTER TABLE child ADD COLUMN high_contrast INTEGER NOT NULL DEFAULT 0
    CHECK (high_contrast IN (0, 1));

ALTER TABLE child ADD COLUMN reduce_motion INTEGER NOT NULL DEFAULT 0
    CHECK (reduce_motion IN (0, 1));
