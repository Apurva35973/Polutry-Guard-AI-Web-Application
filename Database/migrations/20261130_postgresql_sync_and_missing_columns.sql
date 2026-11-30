-- ====================================================================
-- Migration: 20261130_postgresql_sync_and_missing_columns.sql
-- Description: Adds missing columns to farmers, hardware_kits, and
--              hardware_assignment_requests, and ensures sync_queue table
--              exists for PostgreSQL / Supabase deployments.
-- ====================================================================

-- 1. Farmers: add breed and Wi-Fi columns
ALTER TABLE farmers ADD COLUMN IF NOT EXISTS breed VARCHAR(50) DEFAULT 'Broiler Ross 308';
ALTER TABLE farmers ADD COLUMN IF NOT EXISTS wifi_ssid VARCHAR(100) NULL;
ALTER TABLE farmers ADD COLUMN IF NOT EXISTS wifi_password VARCHAR(255) NULL;

-- 2. Hardware_Kits: add model, ThingSpeak, and Wi-Fi columns
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS model_version VARCHAR(50) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS thingspeak_channel_id VARCHAR(100) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS thingspeak_read_api_key VARCHAR(100) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS thingspeak_write_api_key VARCHAR(100) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS esp8266_device_id VARCHAR(100) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS last_telemetry_at TIMESTAMP WITH TIME ZONE NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS wifi_ssid VARCHAR(100) NULL;
ALTER TABLE hardware_kits ADD COLUMN IF NOT EXISTS wifi_password VARCHAR(255) NULL;

-- 3. Hardware_Assignment_Requests: add Wi-Fi columns
ALTER TABLE hardware_assignment_requests ADD COLUMN IF NOT EXISTS wifi_ssid VARCHAR(100) NULL;
ALTER TABLE hardware_assignment_requests ADD COLUMN IF NOT EXISTS wifi_password VARCHAR(255) NULL;

-- 4. sync_queue: PostgreSQL-compatible outbox table
CREATE TABLE IF NOT EXISTS sync_queue (
    id BIGSERIAL PRIMARY KEY,
    table_name VARCHAR(64) NOT NULL,
    record_id VARCHAR(64) NOT NULL,
    operation VARCHAR(20) NOT NULL,
    payload JSONB NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    last_attempt_at TIMESTAMP WITH TIME ZONE NULL,
    next_retry_at TIMESTAMP WITH TIME ZONE NULL,
    error_message TEXT NULL,
    idempotency_key VARCHAR(128) NOT NULL UNIQUE
);

CREATE INDEX IF NOT EXISTS idx_sync_queue_status_retry ON sync_queue (status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_sync_queue_table_record ON sync_queue (table_name, record_id);

-- 5. vet_consultations: update status check constraint to include Active, In Progress, Resolved
ALTER TABLE vet_consultations DROP CONSTRAINT IF EXISTS vet_consultations_status_check;
ALTER TABLE vet_consultations ADD CONSTRAINT vet_consultations_status_check 
    CHECK (status IN ('Pending', 'Active', 'In Progress', 'Completed', 'Resolved', 'Cancelled'));
