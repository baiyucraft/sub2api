-- The application domain platform catalog is the source of truth for key
-- platform membership. Keep upstream key storage independent of a duplicated
-- database enum so newly registered concrete platforms can sync immediately.
-- Service validation continues to reject unregistered platform assignments.
ALTER TABLE upstream_keys
    DROP CONSTRAINT IF EXISTS upstream_keys_platform_valid,
    DROP CONSTRAINT IF EXISTS upstream_keys_detected_platform_valid;
