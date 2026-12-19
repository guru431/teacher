-- Для прежних реплик тип неизвестен. NULL позволяет сохранить их учёт
-- по старому правилу, а для новых реплик источник указывает приложение.
ALTER TABLE message ADD COLUMN is_answer INTEGER CHECK (is_answer IN (0, 1));
