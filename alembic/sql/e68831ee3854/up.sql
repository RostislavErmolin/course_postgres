ALTER TABLE sales.orders ADD COLUMN processed_by INTEGER REFERENCES auth.users(id);
