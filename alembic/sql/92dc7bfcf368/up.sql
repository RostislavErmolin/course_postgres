-- VIEW для worker: даёт доступ к данным доставок без прямого доступа к sales
CREATE OR REPLACE VIEW inventory.worker_deliveries AS
SELECT
    d.id           AS delivery_id,
    d.order_id,
    d.status       AS delivery_status,
    d.shipped_at,
    o.warehouse_id,
    o.status       AS order_status
FROM inventory.deliveries d
JOIN sales.orders o ON o.id = d.order_id;

-- Явный грант на случай если DEFAULT PRIVILEGES не покрыл view
GRANT SELECT ON inventory.worker_deliveries TO worker;
