from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime

from prompt_toolkit import prompt
from prompt_toolkit.shortcuts import radiolist_dialog
from psycopg.rows import class_row
from rich.panel import Panel
from rich.table import Table

from auth import ROLE_INVENTORY_MANAGER, auth_user
from console import console, render_error
from db import get_conn
from validators import NonEmptyValidator, YesNoValidator
from commands import command, CATEGORY_TRANSFERS

_INVENTORY_ONLY = [ROLE_INVENTORY_MANAGER]

STATUS_LABELS = {
    "planned": "Запланировано",
    "shipping": "Отгружается",
    "in_transit": "В пути",
    "arrived": "Прибыло",
    "received": "Принято",
}


@dataclass
class Warehouse:
    id: int
    city_id: int
    city: str
    label: str | None

    @property
    def display_name(self) -> str:
        return f"{self.city}{f' ({self.label})' if self.label else ''}"


@dataclass
class StockProduct:
    id: int
    sku: str
    name: str
    price: Decimal
    qty: int


@dataclass
class TransferRow:
    id: int
    status: str
    total_amount: Decimal
    created_at: datetime
    from_city: str
    from_label: str | None
    to_city: str
    to_label: str | None


@dataclass
class TransferItemRow:
    id: int
    product_id: int
    product_name: str
    qty: int
    price: Decimal
    username: str
    reserve_id: int | None


def _get_from_warehouses() -> list[Warehouse]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(Warehouse)) as cur:
        cur.execute("""
            SELECT DISTINCT w.id, w.city_id, c.name AS city, w.label
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            WHERE c.id IN (SELECT from_city_id FROM inventory.routes)
            ORDER BY c.name
        """)
        return cur.fetchall()


def _get_to_warehouses(from_city_id: int, from_warehouse_id: int) -> list[Warehouse]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(Warehouse)) as cur:
        cur.execute("""
            SELECT w.id, w.city_id, c.name AS city, w.label
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            WHERE c.id IN (
                SELECT to_city_id FROM inventory.routes WHERE from_city_id = %s
            )
            AND w.id != %s
            ORDER BY c.name
        """, (from_city_id, from_warehouse_id))
        return cur.fetchall()


def _get_stock_products(warehouse_id: int) -> list[StockProduct]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(StockProduct)) as cur:
        cur.execute("""
            SELECT p.id, p.sku, p.name, p.price, s.qty
            FROM inventory.stock s
            JOIN catalog.products p ON p.id = s.product_id
            WHERE s.warehouse_id = %s AND s.qty > 0
            ORDER BY p.name
        """, (warehouse_id,))
        return cur.fetchall()


def _pick_warehouse(warehouses: list[Warehouse], title: str, text: str) -> Warehouse | None:
    if not warehouses:
        render_error("Нет доступных складов")
        return None
    values = [(w, w.display_name) for w in warehouses]
    return radiolist_dialog(title=title, text=text, values=values, default=values[0][0]).run()


def _pick_stock_product_or_finish(products: list[StockProduct]) -> StockProduct | None:
    """Возвращает None если пользователь выбрал 'Завершить' или отменил."""
    if not products:
        render_error("В стоке нет товаров")
        return None
    values: list[tuple] = [(p, f"{p.sku} — {p.name}  [{p.qty} шт.]") for p in products]
    values.append((None, "── Завершить добавление ──"))
    return radiolist_dialog(
        title="Выбор товара",
        text="Выберите товар для перемещения:",
        values=values,
        default=values[0][0],
    ).run()


def _get_my_planned_transfers(user_id: int) -> list[TransferRow]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(TransferRow)) as cur:
        cur.execute("""
            SELECT DISTINCT t.id, t.status, t.total_amount, t.created_at,
                   cf.name AS from_city, wf.label AS from_label,
                   ct.name AS to_city, wt.label AS to_label
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            JOIN catalog.warehouses wt ON wt.id = t.to_warehouse_id
            JOIN catalog.cities ct ON ct.id = wt.city_id
            JOIN inventory.transfer_items ti ON ti.transfer_id = t.id
            WHERE t.status = 'planned' AND ti.requested_by = %s
            ORDER BY t.id
        """, (user_id,))
        return cur.fetchall()


def _get_transfer_from_warehouse_id(transfer_id: int) -> int | None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT from_warehouse_id FROM inventory.transfers WHERE id = %s",
            (transfer_id,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def _get_transfer_items_by_user(
    transfer_id: int, user_id: int
) -> list[TransferItemRow]:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(TransferItemRow)) as cur:
        cur.execute("""
            SELECT ti.id, ti.product_id, p.name AS product_name, ti.qty,
                   p.price, u.username, ti.reserve_id
            FROM inventory.transfer_items ti
            JOIN catalog.products p ON p.id = ti.product_id
            JOIN auth.users u ON u.id = ti.requested_by
            WHERE ti.transfer_id = %s AND ti.requested_by = %s
            AND ti.reserve_id IS NULL
            ORDER BY p.name
        """, (transfer_id, user_id))
        return cur.fetchall()


def _render_transfer_items(transfer_id: int) -> None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.name, ti.qty, u.username, ti.reserve_id
            FROM inventory.transfer_items ti
            JOIN catalog.products p ON p.id = ti.product_id
            JOIN auth.users u ON u.id = ti.requested_by
            WHERE ti.transfer_id = %s
            ORDER BY ti.id
        """, (transfer_id,))
        rows = cur.fetchall()

    if not rows:
        console.print("  [dim]Нет позиций[/dim]")
        return

    table = Table(show_header=True, header_style="bold cyan", padding=(0, 2))
    table.add_column("ID товара", style="dim", width=9, justify="right")
    table.add_column("Название", style="yellow", min_width=22)
    table.add_column("Кол-во", style="white", min_width=8, justify="right")
    table.add_column("Запросил", style="green", min_width=12)
    table.add_column("Заказ", style="magenta", min_width=8)

    for product_id, name, qty, username, reserve_id in rows:
        order_cell = f"#{reserve_id}" if reserve_id else "—"
        table.add_row(str(product_id), name, str(qty), username, order_cell)

    console.print(table)


def _add_to_transfer(
    from_wh: Warehouse,
    to_wh: Warehouse,
    product: StockProduct,
    qty: int,
    user_id: int,
) -> tuple[bool, str]:
    """Атомарно: создаёт/находит накладную, уменьшает сток, добавляет позицию."""
    conn = get_conn()
    transfer_id: int = -1
    with conn.transaction():
        with conn.cursor() as cur:
            # Создаём накладную если не существует (concurrent-safe через ON CONFLICT)
            cur.execute("""
                INSERT INTO inventory.transfers
                    (from_city_id, to_city_id, from_warehouse_id, to_warehouse_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (from_warehouse_id, to_warehouse_id) WHERE status = 'planned'
                DO NOTHING
            """, (from_wh.city_id, to_wh.city_id, from_wh.id, to_wh.id))

            # Блокируем накладную
            cur.execute("""
                SELECT id FROM inventory.transfers
                WHERE from_warehouse_id = %s AND to_warehouse_id = %s AND status = 'planned'
                FOR UPDATE
            """, (from_wh.id, to_wh.id))
            row = cur.fetchone()
            assert row is not None
            transfer_id = row[0]

            # Блокируем строку стока и проверяем доступное количество
            cur.execute("""
                SELECT qty FROM inventory.stock
                WHERE warehouse_id = %s AND product_id = %s FOR UPDATE
            """, (from_wh.id, product.id))
            stock_row = cur.fetchone()
            available = stock_row[0] if stock_row else 0
            if available < qty:
                return False, f"Недостаточно товара (доступно: {available})"

            # Если позиция уже есть у этого пользователя — обновляем qty
            cur.execute("""
                SELECT id FROM inventory.transfer_items
                WHERE transfer_id = %s AND requested_by = %s
                AND product_id = %s AND reserve_id IS NULL
                FOR UPDATE
            """, (transfer_id, user_id, product.id))
            existing = cur.fetchone()

            if existing:
                cur.execute(
                    "UPDATE inventory.transfer_items SET qty = qty + %s WHERE id = %s",
                    (qty, existing[0]),
                )
            else:
                cur.execute("""
                    INSERT INTO inventory.transfer_items
                        (transfer_id, product_id, qty, reserve_id, requested_by)
                    VALUES (%s, %s, %s, NULL, %s)
                """, (transfer_id, product.id, qty, user_id))

            # Уменьшаем сток
            cur.execute("""
                UPDATE inventory.stock SET qty = qty - %s
                WHERE warehouse_id = %s AND product_id = %s
            """, (qty, from_wh.id, product.id))

            # Обновляем сумму накладной
            cur.execute("""
                UPDATE inventory.transfers
                SET total_amount = total_amount + %s
                WHERE id = %s
            """, (qty * product.price, transfer_id))

    return True, f"Накладная #{transfer_id}"


def _remove_from_transfer(
    transfer_id: int,
    item: TransferItemRow,
    qty: int,
    warehouse_id: int,
) -> tuple[bool, str]:
    """Атомарно: удаляет/уменьшает позицию, восстанавливает сток."""
    conn = get_conn()
    with conn.transaction():
        with conn.cursor() as cur:
            # Блокируем позицию
            cur.execute(
                "SELECT qty FROM inventory.transfer_items WHERE id = %s FOR UPDATE",
                (item.id,),
            )
            row = cur.fetchone()
            if row is None:
                return False, "Позиция не найдена"
            current_qty = row[0]
            if qty > current_qty:
                return False, f"Нельзя убрать {qty}, в накладной только {current_qty}"

            if qty == current_qty:
                cur.execute(
                    "DELETE FROM inventory.transfer_items WHERE id = %s", (item.id,)
                )
            else:
                cur.execute(
                    "UPDATE inventory.transfer_items SET qty = qty - %s WHERE id = %s",
                    (qty, item.id),
                )

            # Восстанавливаем сток
            cur.execute("""
                INSERT INTO inventory.stock (warehouse_id, product_id, qty)
                VALUES (%s, %s, %s)
                ON CONFLICT (warehouse_id, product_id)
                DO UPDATE SET qty = inventory.stock.qty + EXCLUDED.qty
            """, (warehouse_id, item.product_id, qty))

            # Обновляем сумму накладной
            cur.execute("""
                UPDATE inventory.transfers
                SET total_amount = total_amount - %s
                WHERE id = %s
            """, (qty * item.price, transfer_id))

    return True, ""


@command("add transfer items", "добавить товары в перемещение", CATEGORY_TRANSFERS, _INVENTORY_ONLY)
def add_transfer_items() -> None:
    # 1. Выбор склада отправления
    from_warehouses = _get_from_warehouses()
    if not from_warehouses:
        render_error("Нет складов с доступными маршрутами. Сначала добавьте маршруты.")
        return
    from_wh = _pick_warehouse(from_warehouses, "Склад отправления", "Откуда:")
    if from_wh is None:
        return

    # 2. Выбор склада назначения
    to_warehouses = _get_to_warehouses(from_wh.city_id, from_wh.id)
    if not to_warehouses:
        render_error(f"Нет маршрутов из города {from_wh.city}")
        return
    to_wh = _pick_warehouse(to_warehouses, "Склад назначения", "Куда:")
    if to_wh is None:
        return

    user = auth_user()
    console.print(
        f"\n[cyan]Маршрут: {from_wh.display_name} → {to_wh.display_name}[/cyan]\n"
    )

    # 3-5. Цикл добавления товаров
    while True:
        products = _get_stock_products(from_wh.id)
        product = _pick_stock_product_or_finish(products)
        if product is None:
            console.print("[dim]Завершено[/dim]")
            break

        qty_str = prompt(
            f"Количество ({product.name}, доступно: {product.qty}): ",
            validator=NonEmptyValidator(),
        ).strip()
        try:
            qty = int(qty_str)
            if qty <= 0 or qty > product.qty:
                render_error(f"Введите число от 1 до {product.qty}")
                continue
        except ValueError:
            render_error("Введите целое число")
            continue

        answer = prompt("Добавить в накладную? (y/n, д/н): ", validator=YesNoValidator())
        if not YesNoValidator.is_yes(answer):
            continue

        ok, msg = _add_to_transfer(from_wh, to_wh, product, qty, user.id)
        if ok:
            console.print(f"[green]Добавлено: {qty} × {product.name}. {msg}[/green]")
        else:
            render_error(msg)


@command(
    "remove transfer items", "убрать товары из перемещения", CATEGORY_TRANSFERS, _INVENTORY_ONLY
)
def remove_transfer_items() -> None:
    user = auth_user()
    transfers = _get_my_planned_transfers(user.id)
    if not transfers:
        console.print("[dim]Нет запланированных накладных с вашими товарами[/dim]")
        return

    values = [
        (t, f"#{t.id}  {t.from_city} → {t.to_city}  ({t.total_amount:.0f} ₽)")
        for t in transfers
    ]
    selected_transfer = radiolist_dialog(
        title="Выбор накладной",
        text="Выберите накладную:",
        values=values,
        default=values[0][0],
    ).run()
    if selected_transfer is None:
        return

    warehouse_id = _get_transfer_from_warehouse_id(selected_transfer.id)
    if warehouse_id is None:
        render_error("Накладная не найдена")
        return

    # Цикл удаления позиций
    while True:
        items = _get_transfer_items_by_user(selected_transfer.id, user.id)
        if not items:
            console.print("[dim]Нет ваших товаров в этой накладной[/dim]")
            break

        item_values: list[tuple] = [
            (item, f"{item.product_name}  [{item.qty} шт.]") for item in items
        ]
        item_values.append((None, "── Завершить ──"))
        selected_item = radiolist_dialog(
            title="Убрать товар",
            text="Выберите товар для удаления из накладной:",
            values=item_values,
            default=item_values[0][0],
        ).run()
        if selected_item is None:
            break

        qty_str = prompt(
            f"Сколько убрать (1–{selected_item.qty}): ",
            validator=NonEmptyValidator(),
        ).strip()
        try:
            qty = int(qty_str)
            if qty <= 0 or qty > selected_item.qty:
                render_error(f"Введите число от 1 до {selected_item.qty}")
                continue
        except ValueError:
            render_error("Введите целое число")
            continue

        answer = prompt("Убрать? (y/n, д/н): ", validator=YesNoValidator())
        if not YesNoValidator.is_yes(answer):
            continue

        ok, msg = _remove_from_transfer(
            selected_transfer.id, selected_item, qty, warehouse_id
        )
        if ok:
            console.print(
                f"[green]Убрано {qty} × {selected_item.product_name} из накладной "
                f"#{selected_transfer.id}[/green]"
            )
        else:
            render_error(msg)


@command(
    "list transfers planned all", "все запланированные перемещения",
    CATEGORY_TRANSFERS, _INVENTORY_ONLY,
)
def list_transfers_planned_all() -> None:
    conn = get_conn()
    with conn.cursor(row_factory=class_row(TransferRow)) as cur:
        cur.execute("""
            SELECT t.id, t.status, t.total_amount, t.created_at,
                   cf.name AS from_city, wf.label AS from_label,
                   ct.name AS to_city, wt.label AS to_label
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            JOIN catalog.warehouses wt ON wt.id = t.to_warehouse_id
            JOIN catalog.cities ct ON ct.id = wt.city_id
            WHERE t.status = 'planned'
            ORDER BY t.id
        """)
        transfers = cur.fetchall()

    if not transfers:
        console.print("[dim]Нет запланированных перемещений[/dim]")
        return

    for t in transfers:
        from_label = f"{t.from_city}{f' ({t.from_label})' if t.from_label else ''}"
        to_label = f"{t.to_city}{f' ({t.to_label})' if t.to_label else ''}"
        header = Table(show_header=False, box=None, padding=(0, 2))
        header.add_column("k", style="bold cyan", width=12)
        header.add_column("v", style="white")
        header.add_row("Статус", STATUS_LABELS.get(t.status, t.status))
        header.add_row("Сумма", f"{t.total_amount:,.2f} ₽")
        header.add_row("Создана", t.created_at.strftime("%d.%m.%Y %H:%M"))
        console.print(Panel(
            header,
            title=f"[bold green]#{t.id}  {from_label} → {to_label}[/bold green]",
            border_style="green",
            expand=False,
        ))
        _render_transfer_items(t.id)
        console.print()


@command(
    "list transfers planned my", "мои запланированные перемещения",
    CATEGORY_TRANSFERS, _INVENTORY_ONLY,
)
def list_transfers_planned_my() -> None:
    user = auth_user()
    transfers = _get_my_planned_transfers(user.id)
    if not transfers:
        console.print("[dim]У вас нет запланированных перемещений[/dim]")
        return

    conn = get_conn()
    for t in transfers:
        from_label = f"{t.from_city}{f' ({t.from_label})' if t.from_label else ''}"
        to_label = f"{t.to_city}{f' ({t.to_label})' if t.to_label else ''}"

        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id, p.name, ti.qty, ti.reserve_id
                FROM inventory.transfer_items ti
                JOIN catalog.products p ON p.id = ti.product_id
                WHERE ti.transfer_id = %s AND ti.requested_by = %s
                ORDER BY p.name
            """, (t.id, user.id))
            my_items = cur.fetchall()

        table = Table(show_header=True, header_style="bold cyan", padding=(0, 2))
        table.add_column("ID товара", style="dim", width=9, justify="right")
        table.add_column("Название", style="yellow", min_width=22)
        table.add_column("Кол-во", style="white", min_width=8, justify="right")
        table.add_column("Заказ", style="magenta", min_width=8)
        for product_id, name, qty, reserve_id in my_items:
            table.add_row(
                str(product_id), name, str(qty),
                f"#{reserve_id}" if reserve_id else "—",
            )

        console.print(Panel(
            table,
            title=f"[bold green]#{t.id}  {from_label} → {to_label}[/bold green]",
            border_style="green",
            expand=False,
        ))
        console.print()


@command("start shipping", "начать отгрузку накладной", CATEGORY_TRANSFERS, _INVENTORY_ONLY)
def start_shipping(_id: str) -> None:
    conn = get_conn()

    with conn.cursor(row_factory=class_row(TransferRow)) as cur:
        cur.execute("""
            SELECT t.id, t.status, t.total_amount, t.created_at,
                   cf.name AS from_city, wf.label AS from_label,
                   ct.name AS to_city, wt.label AS to_label
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            JOIN catalog.warehouses wt ON wt.id = t.to_warehouse_id
            JOIN catalog.cities ct ON ct.id = wt.city_id
            WHERE t.id = %s
        """, (_id,))
        transfer = cur.fetchone()

    if transfer is None:
        render_error(f"Накладная #{_id} не найдена")
        return
    if transfer.status != "planned":
        render_error(
            f"Накладная #{_id} уже не запланирована (статус: {transfer.status})"
        )
        return

    from_label = (
        f"{transfer.from_city}"
        f"{f' ({transfer.from_label})' if transfer.from_label else ''}"
    )
    to_label = (
        f"{transfer.to_city}"
        f"{f' ({transfer.to_label})' if transfer.to_label else ''}"
    )
    console.print(
        f"\n[cyan]Накладная #{transfer.id}: {from_label} → {to_label}[/cyan]"
        f"\nСумма: {transfer.total_amount:,.2f} ₽\n"
    )
    _render_transfer_items(transfer.id)

    answer = prompt("\nНачать отгрузку? (y/n, д/н): ", validator=YesNoValidator())
    if not YesNoValidator.is_yes(answer):
        console.print("[dim]Отменено[/dim]")
        return

    # Транзакция с блокировкой — предотвращает гонку при параллельном запуске
    already_changed = False
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM inventory.transfers WHERE id = %s FOR UPDATE",
                (_id,),
            )
            row = cur.fetchone()
            if row is None or row[0] != "planned":
                already_changed = True
            else:
                cur.execute(
                    """UPDATE inventory.transfers
                    SET status = 'shipping', started_at = NOW()
                    WHERE id = %s""",
                    (_id,),
                )

    if already_changed:
        render_error(f"Накладная #{_id} уже изменена другим менеджером")
        return
    console.print(f"[bold green]Накладная #{_id} переведена в статус 'отгружается'[/bold green]")
