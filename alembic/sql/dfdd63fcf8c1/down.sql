DROP INDEX IF EXISTS inventory.one_planned_transfer_per_warehouse_pair;
ALTER TABLE inventory.transfers
    DROP COLUMN IF EXISTS from_warehouse_id,
    DROP COLUMN IF EXISTS to_warehouse_id;
