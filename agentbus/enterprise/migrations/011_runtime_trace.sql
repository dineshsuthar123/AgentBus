ALTER TABLE runtime_jobs ADD COLUMN traceparent text CHECK (char_length(traceparent) <= 128);
