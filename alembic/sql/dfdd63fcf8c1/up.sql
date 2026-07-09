ALTER TABLE inventory.transfers
    ADD COLUMN from_warehouse_id INTEGER REFERENCES catalog.warehouses(id),
    ADD COLUMN to_warehouse_id   INTEGER REFERENCES catalog.warehouses(id);

-- Единственная накладная со статусом planned для каждой пары складов
CREATE UNIQUE INDEX one_planned_transfer_per_warehouse_pair
    ON inventory.transfers (from_warehouse_id, to_warehouse_id)
    WHERE status = 'planned';
