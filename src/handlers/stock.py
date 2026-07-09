from dataclasses import dataclass

from prompt_toolkit.shortcuts import radiolist_dialog
from psycopg.rows import class_row
from rich.table import Table

from auth import ROLE_INVENTORY_MANAGER
from console import console, render_error
from db import get_conn
from commands import command, CATEGORY_STOCK

_INVENTORY_ONLY = [ROLE_INVENTORY_MANAGER]


@dataclass
class Warehouse:
    id: int
    city: str
    label: str | None


@dataclass
class Product:
    id: int
    sku: str
    name: str


def _get_warehouses() -> list[Warehouse]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(Warehouse)) as cur:
        cur.execute(
            """SELECT w.id, c.name AS city, w.label
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            ORDER BY w.is_central DESC, c.name"""
        )
        return cur.fetchall()


def _get_products() -> list[Product]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute("SELECT id, sku, name FROM catalog.products ORDER BY name")
        return cur.fetchall()


def _pick_warehouse(warehouses: list[Warehouse]) -> Warehouse | None:
    if not warehouses:
        render_error("Нет складов")
        return None
    values = [
        (w, f"{w.city}{f' ({w.label})' if w.label else ''}") for w in warehouses
    ]
    return radiolist_dialog(
        title="Выбор склада",
        text="Выберите склад:",
        values=values,
        default=values[0][0],
    ).run()


def _pick_product(products: list[Product]) -> Product | None:
    if not products:
        render_error("Нет товаров в каталоге")
        return None
    values = [(p, f"{p.sku} — {p.name}") for p in products]
    return radiolist_dialog(
        title="Выбор товара",
        text="Выберите товар:",
        values=values,
        default=values[0][0],
    ).run()


@command("view warehouse stock", "остатки по складу", CATEGORY_STOCK, _INVENTORY_ONLY)
def view_warehouse_stock() -> None:
    conn = get_conn()
    warehouses = _get_warehouses()
    warehouse = _pick_warehouse(warehouses)
    if warehouse is None:
        return

    with conn.cursor() as cur:
        cur.execute(
            """SELECT
                p.sku,
                p.name,
                COALESCE(s.qty, 0) AS available,
                COALESCE(
                    (SELECT SUM(r.qty)
                     FROM inventory.reserves r
                     WHERE r.product_id = p.id
                       AND r.order_id IN (
                           SELECT id FROM sales.orders WHERE warehouse_id = %s
                       )
                    ), 0
                ) AS reserved
            FROM catalog.products p
            LEFT JOIN inventory.stock s
                ON s.product_id = p.id AND s.warehouse_id = %s
            ORDER BY p.name""",
            (warehouse.id, warehouse.id),
        )
        rows = cur.fetchall()

    warehouse_label = f"{warehouse.city}{f' ({warehouse.label})' if warehouse.label else ''}"
    table = Table(
        title=f"Остатки: {warehouse_label}",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("SKU", style="green", min_width=12)
    table.add_column("Название", style="yellow", min_width=25)
    table.add_column("Доступно", style="bold white", min_width=10, justify="right")
    table.add_column("В резерве", style="magenta", min_width=10, justify="right")
    table.add_column("Итого", style="cyan", min_width=10, justify="right")

    for sku, name, available, reserved in rows:
        total = available + reserved
        table.add_row(
            sku, name, str(available), str(reserved), str(total)
        )

    console.print(table)


@command("view product stock", "остатки по товару на всех складах", CATEGORY_STOCK, _INVENTORY_ONLY)
def view_product_stock() -> None:
    conn = get_conn()
    products = _get_products()
    product = _pick_product(products)
    if product is None:
        return

    with conn.cursor() as cur:
        cur.execute(
            """SELECT
                c.name AS city,
                w.label,
                COALESCE(s.qty, 0) AS available,
                COALESCE(
                    (SELECT SUM(r.qty)
                     FROM inventory.reserves r
                     WHERE r.product_id = %s
                       AND r.order_id IN (
                           SELECT id FROM sales.orders WHERE warehouse_id = w.id
                       )
                    ), 0
                ) AS reserved
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            LEFT JOIN inventory.stock s
                ON s.warehouse_id = w.id AND s.product_id = %s
            ORDER BY available DESC, c.name""",
            (product.id, product.id),
        )
        rows = cur.fetchall()

    table = Table(
        title=f"Остатки: {product.sku} — {product.name}",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Склад", style="green", min_width=25)
    table.add_column("Доступно", style="bold white", min_width=10, justify="right")
    table.add_column("В резерве", style="magenta", min_width=10, justify="right")
    table.add_column("Итого", style="cyan", min_width=10, justify="right")

    for city, label, available, reserved in rows:
        warehouse_label = f"{city}{f' ({label})' if label else ''}"
        total = available + reserved
        table.add_row(warehouse_label, str(available), str(reserved), str(total))

    console.print(table)
