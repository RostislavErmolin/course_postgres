from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime

from prompt_toolkit import prompt
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.shortcuts import radiolist_dialog
from psycopg.rows import class_row
from rich.panel import Panel
from rich.table import Table

from auth import ROLE_SALES_MANAGER, ROLE_INVENTORY_MANAGER, auth_user
from console import console, render_error
from db import get_conn
from validators import NonEmptyValidator, YesNoValidator, ChoiceValidator
from commands import command, CATEGORY_ORDERS

_SALES_ONLY = [ROLE_SALES_MANAGER]
_INVENTORY_ONLY = [ROLE_INVENTORY_MANAGER]
_SALES_AND_INVENTORY = [ROLE_SALES_MANAGER, ROLE_INVENTORY_MANAGER]


@dataclass
class Order:
    id: int
    status: str
    total_amount: Decimal
    created_at: datetime
    warehouse_id: int
    created_by: int
    processed_by: int | None = None


@dataclass
class OrderItem:
    id: int
    order_id: int
    product_id: int
    price: Decimal
    quantity: int


STATUS_LABELS = {
    "unpublished": "Черновик",
    "new": "Новый",
    "processing": "В обработке",
    "pending": "Ожидает",
    "packing": "Комплектация",
    "shipped": "Отгружен",
}


def _is_editable(order: Order) -> bool:
    return order.status == "unpublished"


def _recalculate_total(conn, order_id: int) -> None:
    conn.execute(
        """UPDATE sales.orders
        SET total_amount = COALESCE(
            (SELECT SUM(price * quantity) FROM sales.order_items WHERE order_id = %s), 0
        )
        WHERE id = %s""",
        (order_id, order_id),
    )


def _get_order(conn, order_id: str) -> Order | None:
    with conn.cursor(row_factory=class_row(Order)) as cur:
        cur.execute("SELECT * FROM sales.orders WHERE id = %s", (order_id,))
        return cur.fetchone()


def _get_username(conn, user_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT username FROM auth.users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return row[0] if row else str(user_id)


def _get_warehouse_label(conn, warehouse_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT c.name, w.label
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            WHERE w.id = %s""",
            (warehouse_id,),
        )
        row = cur.fetchone()
        if row:
            return f"{row[0]}{f' ({row[1]})' if row[1] else ''}"
        return str(warehouse_id)


def _pick_warehouse(default_id: int | None = None) -> int | None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            """SELECT w.id, c.name, w.label
            FROM catalog.warehouses w
            JOIN catalog.cities c ON c.id = w.city_id
            ORDER BY w.is_central DESC, c.name"""
        )
        warehouses = cur.fetchall()

    if not warehouses:
        render_error("Нет складов. Сначала добавьте склад через 'add warehouse'.")
        return None

    values = [
        (row[0], f"{row[1]}{f' ({row[2]})' if row[2] else ''}") for row in warehouses
    ]
    default_value = default_id if default_id is not None else values[0][0]

    return radiolist_dialog(
        title="Выбор склада",
        text="Выберите склад отгрузки (стрелки + Enter):",
        values=values,
        default=default_value,
    ).run()


def _pick_product(excluded_ids: list[int]) -> tuple | None:
    conn = get_conn()
    with conn.cursor() as cur:
        if excluded_ids:
            cur.execute(
                "SELECT id, sku, name, price FROM catalog.products"
                " WHERE id != ALL(%s) ORDER BY name",
                (excluded_ids,),
            )
        else:
            cur.execute(
                "SELECT id, sku, name, price FROM catalog.products ORDER BY name"
            )
        products = cur.fetchall()

    if not products:
        render_error("Нет доступных товаров для добавления.")
        return None

    product_map = {f"{p[1]} — {p[2]}": p for p in products}
    completer = WordCompleter(list(product_map.keys()), ignore_case=True, sentence=True)
    validator = ChoiceValidator(list(product_map.keys()))

    choice = prompt(
        "Товар (SKU — Название, Tab для автодополнения): ",
        completer=completer,
        validator=validator,
    ).strip()

    return product_map[choice]


def _add_order_item_interactive(order_id: int, excluded_ids: list[int]) -> int | None:
    conn = get_conn()

    product = _pick_product(excluded_ids)
    if product is None:
        return None

    product_id, _sku, name, price = product

    quantity_str = prompt(
        f"Количество ({name}): ",
        validator=NonEmptyValidator("Введите количество"),
    ).strip()

    try:
        quantity = int(quantity_str)
        if quantity <= 0:
            render_error("Количество должно быть больше 0")
            return None
    except ValueError:
        render_error("Введите целое число")
        return None

    conn.execute(
        "INSERT INTO sales.order_items (order_id, product_id, price, quantity)"
        " VALUES (%s, %s, %s, %s)",
        (order_id, product_id, price, quantity),
    )
    _recalculate_total(conn, order_id)
    console.print(f"[green]Добавлено: {name} × {quantity} по {price:.2f} ₽[/green]")
    return product_id


def _compute_item_status(
    order_status: str,
    reserved_qty: int | None,
    item_qty: int,
    delivery_status: str | None,
    transfer_status: str | None,
    transfer_from_city: str | None,
    arriving_at: datetime | None,
) -> str:
    if order_status == "new":
        return "ожидает обработки"
    if delivery_status == "shipped":
        return "[bold green]отгружено[/bold green]"
    if delivery_status is not None:
        return "[cyan]запланирована отгрузка[/cyan]"
    if reserved_qty is not None and reserved_qty >= item_qty:
        return "[yellow]в резерве[/yellow]"
    if transfer_status is not None:
        info = f"[blue]в пути из {transfer_from_city}[/blue]"
        if arriving_at:
            info += f" (прибытие: {arriving_at.strftime('%d.%m %H:%M')})"
        return info
    return "ожидает обработки"


def _render_order_items(order: Order) -> None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            """SELECT
                oi.id,
                p.sku,
                p.name,
                oi.price,
                oi.quantity,
                r.qty AS reserved_qty,
                di.status AS delivery_status,
                (SELECT t.status
                 FROM inventory.transfer_items ti2
                 JOIN inventory.transfers t ON t.id = ti2.transfer_id
                 WHERE ti2.reserve_id = r.id AND ti2.status != 'received'
                 ORDER BY ti2.id DESC LIMIT 1) AS transfer_status,
                (SELECT cf.name
                 FROM inventory.transfer_items ti2
                 JOIN inventory.transfers t ON t.id = ti2.transfer_id
                 JOIN catalog.cities cf ON cf.id = t.from_city_id
                 WHERE ti2.reserve_id = r.id AND ti2.status != 'received'
                 LIMIT 1) AS transfer_from_city,
                (SELECT t.arriving_at
                 FROM inventory.transfer_items ti2
                 JOIN inventory.transfers t ON t.id = ti2.transfer_id
                 WHERE ti2.reserve_id = r.id AND ti2.status != 'received'
                 LIMIT 1) AS arriving_at
            FROM sales.order_items oi
            JOIN catalog.products p ON p.id = oi.product_id
            LEFT JOIN inventory.reserves r
                ON r.order_id = oi.order_id AND r.product_id = oi.product_id
            LEFT JOIN inventory.delivery_items di ON di.reserve_id = r.id
            WHERE oi.order_id = %s
            ORDER BY oi.id""",
            (order.id,),
        )
        items = cur.fetchall()

    if not items:
        console.print("[dim]  Нет позиций[/dim]")
        return

    table = Table(show_header=True, header_style="bold cyan", padding=(0, 2))
    table.add_column("SKU", style="green", min_width=12)
    table.add_column("Название", style="yellow", min_width=20)
    table.add_column("Цена", style="cyan", min_width=10, justify="right")
    table.add_column("Кол-во", style="white", min_width=8, justify="right")
    table.add_column("Сумма", style="bold", min_width=12, justify="right")
    table.add_column("Статус", min_width=20)

    for row in items:
        _oid, sku, name, price, qty, reserved_qty, del_status, tr_status, tr_city, arriving = row
        status_str = _compute_item_status(
            order.status, reserved_qty, qty, del_status, tr_status, tr_city, arriving
        )
        table.add_row(
            sku, name, f"{price:.2f} ₽", str(qty), f"{price * qty:.2f} ₽", status_str
        )

    console.print(table)


def _render_order(order: Order) -> None:
    conn = get_conn()
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("Поле", style="bold cyan", width=15)
    table.add_column("Значение", style="white")

    table.add_row("ID", str(order.id))
    table.add_row("Статус", STATUS_LABELS.get(order.status, order.status))
    table.add_row("Сумма", f"{order.total_amount:.2f} ₽")
    table.add_row("Создан", order.created_at.strftime("%d.%m.%Y %H:%M"))
    table.add_row("Склад", _get_warehouse_label(conn, order.warehouse_id))
    table.add_row("Автор", _get_username(conn, order.created_by))
    if order.processed_by:
        table.add_row("Обработчик", _get_username(conn, order.processed_by))

    console.print(Panel(
        table,
        expand=False,
        title=f"[bold green]Заказ #{order.id}[/bold green]",
        border_style="green",
    ))
    _render_order_items(order)


def _list_orders_table(rows: list, title: str) -> None:
    table = Table(title=title, show_header=True, header_style="bold cyan")
    table.add_column("ID", style="dim", width=6, justify="right")
    table.add_column("Статус", style="green", min_width=15)
    table.add_column("Сумма", style="cyan", min_width=12, justify="right")
    table.add_column("Создан", style="yellow", min_width=18)
    table.add_column("Склад", style="magenta", min_width=20)

    for row in rows:
        warehouse = f"{row[4]}{f' ({row[5]})' if row[5] else ''}"
        table.add_row(
            str(row[0]),
            STATUS_LABELS.get(row[1], row[1]),
            f"{row[2]:.2f} ₽",
            row[3].strftime("%d.%m.%Y %H:%M"),
            warehouse,
        )
    console.print(table)


_ORDERS_SELECT = """
    SELECT o.id, o.status, o.total_amount, o.created_at, c.name, w.label
    FROM sales.orders o
    JOIN catalog.warehouses w ON w.id = o.warehouse_id
    JOIN catalog.cities c ON c.id = w.city_id
"""


@command("list orders", "список всех заказов", CATEGORY_ORDERS, _SALES_ONLY)
def list_orders() -> None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(f"{_ORDERS_SELECT} ORDER BY o.id DESC")
        rows = cur.fetchall()
    _list_orders_table(rows, "Заказы")


@command("list orders new", "новые заказы (статус: new)", CATEGORY_ORDERS, _INVENTORY_ONLY)
def list_orders_new() -> None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(f"{_ORDERS_SELECT} WHERE o.status = 'new' ORDER BY o.created_at")
        rows = cur.fetchall()
    if not rows:
        console.print("[dim]Нет новых заказов[/dim]")
        return
    _list_orders_table(rows, "Новые заказы")


@command("list orders processing", "заказы в обработке", CATEGORY_ORDERS, _INVENTORY_ONLY)
def list_orders_processing() -> None:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(f"{_ORDERS_SELECT} WHERE o.status = 'processing' ORDER BY o.created_at")
        rows = cur.fetchall()
    if not rows:
        console.print("[dim]Нет заказов в обработке[/dim]")
        return
    _list_orders_table(rows, "Заказы в обработке")


@command("list orders my", "мои заказы (взятые в обработку)", CATEGORY_ORDERS, _INVENTORY_ONLY)
def list_orders_my() -> None:
    conn = get_conn()
    user = auth_user()
    with conn.cursor() as cur:
        cur.execute(
            f"{_ORDERS_SELECT} WHERE o.processed_by = %s ORDER BY o.created_at",
            (user.id,),
        )
        rows = cur.fetchall()
    if not rows:
        console.print("[dim]У вас нет заказов в обработке[/dim]")
        return
    _list_orders_table(rows, "Мои заказы")


@command("show order", "информация о заказе", CATEGORY_ORDERS, _SALES_AND_INVENTORY)
def show_order(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return
    _render_order(order)


@command(
    "mark order processing",
    "взять заказ в обработку",
    CATEGORY_ORDERS,
    _INVENTORY_ONLY,
)
def mark_order_processing(_id: str) -> None:
    conn = get_conn()

    # Первое чтение без блокировки — только для отображения пользователю
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return
    if order.status != "new":
        render_error(
            f"Заказ #{_id} нельзя взять в обработку (статус: {order.status})"
        )
        return

    _render_order(order)
    answer = prompt("Взять заказ в обработку? (y/n, д/н): ", validator=YesNoValidator())
    if not YesNoValidator.is_yes(answer):
        console.print("[dim]Отменено[/dim]")
        return

    # После подтверждения — повторное чтение с блокировкой внутри транзакции.
    # Гарантирует сериализуемость: второй менеджер заблокируется до коммита первого,
    # увидит status='processing' и получит сообщение об ошибке.
    user = auth_user()
    already_taken = False
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM sales.orders WHERE id = %s FOR UPDATE",
                (_id,),
            )
            row = cur.fetchone()
            if row is None or row[0] != "new":
                already_taken = True
            else:
                cur.execute(
                    """UPDATE sales.orders
                    SET status = 'processing', processed_by = %s
                    WHERE id = %s""",
                    (user.id, _id),
                )

    if already_taken:
        render_error(f"Заказ #{_id} уже взят в обработку другим менеджером")
        return
    console.print(f"[bold green]Заказ #{_id} взят в обработку[/bold green]")


_BACK = object()  # sentinel для "назад" в диалоге выбора склада


@dataclass
class _ProductItem:
    product_id: int
    sku: str
    name: str
    price: Decimal
    quantity: int


@dataclass
class _TransferCtx:
    order_id: int
    user_id: int
    to_wh_id: int
    to_city_id: int


def _get_local_stock_qty(conn, warehouse_id: int, product_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(qty, 0) FROM inventory.stock"
            " WHERE warehouse_id = %s AND product_id = %s",
            (warehouse_id, product_id),
        )
        row = cur.fetchone()
    return row[0] if row else 0


def _do_reserve_from_local(conn, order_id: int, product_id: int, qty: int, wh_id: int) -> bool:
    insufficient = False
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT qty FROM inventory.stock"
                " WHERE warehouse_id = %s AND product_id = %s FOR UPDATE",
                (wh_id, product_id),
            )
            row = cur.fetchone()
            if row is None or row[0] < qty:
                insufficient = True
            else:
                cur.execute(
                    "INSERT INTO inventory.reserves (order_id, product_id, qty)"
                    " VALUES (%s, %s, %s)"
                    " ON CONFLICT (order_id, product_id) DO UPDATE SET qty = EXCLUDED.qty",
                    (order_id, product_id, qty),
                )
                cur.execute(
                    "UPDATE inventory.stock SET qty = qty - %s"
                    " WHERE warehouse_id = %s AND product_id = %s",
                    (qty, wh_id, product_id),
                )
    if insufficient:
        render_error("Количество на складе изменилось, повторите попытку")
    return not insufficient


def _do_reserve_via_transfer(
    conn, ctx: _TransferCtx, item: _ProductItem, from_wh: tuple,
) -> bool:
    from_wh_id, _, _, _, from_city_id = from_wh
    insufficient = False
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO inventory.reserves (order_id, product_id, qty)"
                " VALUES (%s, %s, 0) ON CONFLICT DO NOTHING",
                (ctx.order_id, item.product_id),
            )
            cur.execute(
                "SELECT id FROM inventory.reserves"
                " WHERE order_id = %s AND product_id = %s FOR UPDATE",
                (ctx.order_id, item.product_id),
            )
            reserve_id = cur.fetchone()[0]

            cur.execute(
                "INSERT INTO inventory.transfers"
                " (from_city_id, to_city_id, from_warehouse_id, to_warehouse_id)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (from_warehouse_id, to_warehouse_id) WHERE status = 'planned'"
                " DO NOTHING",
                (from_city_id, ctx.to_city_id, from_wh_id, ctx.to_wh_id),
            )
            cur.execute(
                "SELECT id FROM inventory.transfers"
                " WHERE from_warehouse_id = %s AND to_warehouse_id = %s AND status = 'planned'"
                " FOR UPDATE",
                (from_wh_id, ctx.to_wh_id),
            )
            transfer_id = cur.fetchone()[0]

            cur.execute(
                "SELECT qty FROM inventory.stock"
                " WHERE warehouse_id = %s AND product_id = %s FOR UPDATE",
                (from_wh_id, item.product_id),
            )
            stock_row = cur.fetchone()
            if stock_row is None or stock_row[0] < item.quantity:
                insufficient = True
            else:
                cur.execute(
                    "INSERT INTO inventory.transfer_items"
                    " (transfer_id, product_id, qty, reserve_id, requested_by)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (transfer_id, item.product_id, item.quantity, reserve_id, ctx.user_id),
                )
                cur.execute(
                    "UPDATE inventory.stock SET qty = qty - %s"
                    " WHERE warehouse_id = %s AND product_id = %s",
                    (item.quantity, from_wh_id, item.product_id),
                )
                cur.execute(
                    "UPDATE inventory.transfers"
                    " SET total_amount = total_amount + %s WHERE id = %s",
                    (item.quantity * item.price, transfer_id),
                )
    if insufficient:
        render_error("Количество на складе изменилось, повторите попытку")
    return not insufficient


def _process_order_item(conn, order: "Order", item: _ProductItem, user_id: int) -> None:
    """Обрабатывает одну позицию заказа: выбор откуда резервировать."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT city_id FROM catalog.warehouses WHERE id = %s", (order.warehouse_id,)
        )
        to_city_id = cur.fetchone()[0]

    while True:
        local_qty = _get_local_stock_qty(conn, order.warehouse_id, item.product_id)
        wh_label = _get_warehouse_label(conn, order.warehouse_id)
        console.print(
            f"\n[bold cyan]{item.sku} — {item.name}[/bold cyan]"
            f"  нужно: {item.quantity} шт.,  на складе {wh_label}: {local_qty}"
        )

        options = []
        if local_qty >= item.quantity:
            options.append(("local", f"Зарезервировать со склада {wh_label} ({local_qty} шт.)"))
        options.append(("other", "Искать на другом складе"))

        action = radiolist_dialog(
            title=f"{item.sku} — {item.name}",
            text="Выберите действие:",
            values=options,
            default=options[0][0],
        ).run()
        if action is None:
            console.print("[dim]Позиция пропущена[/dim]")
            return

        if action == "local":
            if _do_reserve_from_local(
                conn, order.id, item.product_id, item.quantity, order.warehouse_id
            ):
                console.print(f"[green]✓ Зарезервировано {item.quantity} шт.[/green]")
            return

        # action == "other": поиск склада с нужным количеством
        with conn.cursor() as cur:
            cur.execute("""
                SELECT w.id, c.name, w.label, s.qty, w.city_id
                FROM inventory.stock s
                JOIN catalog.warehouses w ON w.id = s.warehouse_id
                JOIN catalog.cities c ON c.id = w.city_id
                WHERE s.product_id = %s AND s.qty >= %s AND w.id != %s
                AND c.id IN (
                    SELECT from_city_id FROM inventory.routes WHERE to_city_id = %s
                )
                ORDER BY s.qty DESC
            """, (item.product_id, item.quantity, order.warehouse_id, to_city_id))
            sources = cur.fetchall()

        if not sources:
            render_error("Нет складов с достаточным количеством и маршрутом к складу заказа")
            continue

        src_values: list = [
            (s, f"{s[1]}{f' ({s[2]})' if s[2] else ''} — {s[3]} шт.") for s in sources
        ]
        src_values.append((_BACK, "← Вернуться к предыдущему выбору"))

        selected = radiolist_dialog(
            title="Выбор склада-источника",
            text=f"Нужно {item.quantity} шт. Выберите склад:",
            values=src_values,
            default=src_values[0][0],
        ).run()

        if selected is None or selected is _BACK:
            continue

        ctx = _TransferCtx(
            order_id=order.id, user_id=user_id,
            to_wh_id=order.warehouse_id, to_city_id=to_city_id,
        )
        if _do_reserve_via_transfer(conn, ctx, item, selected):
            console.print(
                f"[green]✓ Добавлено в трансфер со склада "
                f"{selected[1]}{f' ({selected[2]})' if selected[2] else ''}[/green]"
            )
            return


@command("process order", "обработать заказ", CATEGORY_ORDERS, _INVENTORY_ONLY)
def process_order(_id: str) -> None:
    conn = get_conn()
    user = auth_user()

    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ #{_id} не найден")
        return
    if order.status != "processing":
        render_error(f"Заказ #{_id} не в статусе обработки (статус: {order.status})")
        return
    if order.processed_by != user.id:
        render_error(f"Заказ #{_id} обрабатывается другим менеджером")
        return

    _render_order(order)

    with conn.cursor() as cur:
        cur.execute("""
            SELECT oi.product_id, p.sku, p.name, p.price, oi.quantity,
                   COALESCE(r.qty, 0) AS reserved_qty,
                   EXISTS (
                       SELECT 1 FROM inventory.transfer_items ti
                       JOIN inventory.transfers t ON t.id = ti.transfer_id
                       WHERE ti.reserve_id = r.id AND ti.status != 'received'
                   ) AS has_pending_transfer
            FROM sales.order_items oi
            JOIN catalog.products p ON p.id = oi.product_id
            LEFT JOIN inventory.reserves r
                ON r.order_id = oi.order_id AND r.product_id = oi.product_id
            WHERE oi.order_id = %s
            ORDER BY oi.id
        """, (order.id,))
        items = cur.fetchall()

    for product_id, sku, name, price, quantity, reserved_qty, has_transfer in items:
        if reserved_qty >= quantity:
            console.print(f"[dim]✓ {sku} — {name}: уже в резерве[/dim]")
            continue
        if has_transfer:
            console.print(f"[dim]↻ {sku} — {name}: ожидает прибытия трансфера[/dim]")
            continue
        _process_order_item(
            conn, order, _ProductItem(product_id, sku, name, price, quantity), user.id
        )

    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                COUNT(*) FILTER (WHERE COALESCE(r.qty, 0) >= oi.quantity) AS done,
                COUNT(*) AS total
            FROM sales.order_items oi
            LEFT JOIN inventory.reserves r
                ON r.order_id = oi.order_id AND r.product_id = oi.product_id
            WHERE oi.order_id = %s
        """, (order.id,))
        summary = cur.fetchone()
        done, total = summary if summary else (0, 0)

    if done == total:
        console.print("\n[bold green]Все товары в резерве![/bold green]")
    else:
        console.print(f"\n[yellow]В резерве {done} из {total} позиций[/yellow]")


@command("add order", "создать заказ (интерактивно)", CATEGORY_ORDERS, _SALES_ONLY)
def add_order() -> None:
    conn = get_conn()

    warehouse_id = _pick_warehouse()
    if warehouse_id is None:
        return

    user = auth_user()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sales.orders (warehouse_id, created_by) VALUES (%s, %s) RETURNING id",
            (warehouse_id, user.id),
        )
        row = cur.fetchone()
        assert row is not None
        order_id = row[0]

    console.print(f"[green]Заказ #{order_id} создан[/green]")

    excluded_ids: list[int] = []
    while True:
        answer = prompt("Добавить товар? (y/n, д/н): ", validator=YesNoValidator())
        if YesNoValidator.is_no(answer):
            break
        product_id = _add_order_item_interactive(order_id, excluded_ids)
        if product_id is not None:
            excluded_ids.append(product_id)


@command("edit order", "редактировать заказ", CATEGORY_ORDERS, _SALES_ONLY)
def edit_order(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if not _is_editable(order):
        render_error(f"Заказ #{_id} нельзя редактировать (статус: {order.status})")
        return

    warehouse_id = _pick_warehouse(default_id=order.warehouse_id)
    if warehouse_id is None:
        return

    conn.execute(
        "UPDATE sales.orders SET warehouse_id = %s WHERE id = %s",
        (warehouse_id, _id),
    )
    console.print(f"[green]Заказ #{_id} обновлён[/green]")


@command("delete order", "удалить заказ", CATEGORY_ORDERS, _SALES_ONLY)
def delete_order(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if not _is_editable(order):
        render_error(f"Заказ #{_id} нельзя удалить (статус: {order.status})")
        return

    _render_order(order)
    answer = prompt("Вы уверены? (y/n, д/н): ", validator=YesNoValidator())

    if YesNoValidator.is_yes(answer):
        conn.execute("DELETE FROM sales.order_items WHERE order_id = %s", (_id,))
        conn.execute("DELETE FROM sales.orders WHERE id = %s", (_id,))
        console.print(f"[green]Заказ #{_id} удалён[/green]")


@command("add order_item", "добавить товар в заказ", CATEGORY_ORDERS, _SALES_ONLY)
def add_order_item(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if not _is_editable(order):
        render_error(f"Заказ #{_id} нельзя редактировать (статус: {order.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            "SELECT product_id FROM sales.order_items WHERE order_id = %s", (_id,)
        )
        excluded_ids = [row[0] for row in cur.fetchall()]

    _add_order_item_interactive(int(_id), excluded_ids)


@command("edit order_item", "редактировать позицию заказа", CATEGORY_ORDERS, _SALES_ONLY)
def edit_order_item(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if not _is_editable(order):
        render_error(f"Заказ #{_id} нельзя редактировать (статус: {order.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            """SELECT oi.id, p.name, oi.quantity, oi.price
            FROM sales.order_items oi
            JOIN catalog.products p ON p.id = oi.product_id
            WHERE oi.order_id = %s
            ORDER BY oi.id""",
            (_id,),
        )
        items = cur.fetchall()

    if not items:
        render_error(f"В заказе #{_id} нет позиций")
        return

    values = [
        (item[0], f"{item[1]} × {item[2]} шт. по {item[3]:.2f} ₽") for item in items
    ]
    item_id = radiolist_dialog(
        title="Редактировать позицию",
        text="Выберите позицию:",
        values=values,
        default=values[0][0],
    ).run()

    if item_id is None:
        return

    selected = next(i for i in items if i[0] == item_id)
    quantity_str = prompt(
        f"Количество ({selected[1]}): ",
        default=str(selected[2]),
        validator=NonEmptyValidator("Введите количество"),
    ).strip()

    try:
        quantity = int(quantity_str)
        if quantity <= 0:
            render_error("Количество должно быть больше 0")
            return
    except ValueError:
        render_error("Введите целое число")
        return

    conn.execute(
        "UPDATE sales.order_items SET quantity = %s WHERE id = %s",
        (quantity, item_id),
    )
    _recalculate_total(conn, int(_id))
    console.print("[green]Позиция обновлена[/green]")


@command("delete order_item", "удалить позицию из заказа", CATEGORY_ORDERS, _SALES_ONLY)
def delete_order_item(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if not _is_editable(order):
        render_error(f"Заказ #{_id} нельзя редактировать (статус: {order.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            """SELECT oi.id, p.name, oi.quantity, oi.price
            FROM sales.order_items oi
            JOIN catalog.products p ON p.id = oi.product_id
            WHERE oi.order_id = %s
            ORDER BY oi.id""",
            (_id,),
        )
        items = cur.fetchall()

    if not items:
        render_error(f"В заказе #{_id} нет позиций")
        return

    values = [
        (item[0], f"{item[1]} × {item[2]} шт. по {item[3]:.2f} ₽") for item in items
    ]
    item_id = radiolist_dialog(
        title="Удалить позицию",
        text="Выберите позицию для удаления:",
        values=values,
        default=values[0][0],
    ).run()

    if item_id is None:
        return

    answer = prompt("Вы уверены? (y/n, д/н): ", validator=YesNoValidator())
    if YesNoValidator.is_yes(answer):
        conn.execute("DELETE FROM sales.order_items WHERE id = %s", (item_id,))
        _recalculate_total(conn, int(_id))
        console.print("[green]Позиция удалена[/green]")


@command("publish order", "опубликовать заказ (unpublished → new)", CATEGORY_ORDERS, _SALES_ONLY)
def publish_order(_id: str) -> None:
    conn = get_conn()
    order = _get_order(conn, _id)
    if order is None:
        render_error(f"Заказ с ID {_id} не найден")
        return

    if order.status != "unpublished":
        render_error(f"Заказ #{_id} уже опубликован (статус: {order.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM sales.order_items WHERE order_id = %s", (_id,)
        )
        count_row = cur.fetchone()
        assert count_row is not None
        count = count_row[0]

    if count == 0:
        render_error("Нельзя опубликовать пустой заказ. Сначала добавьте товары.")
        return

    conn.execute(
        "UPDATE sales.orders SET status = 'new' WHERE id = %s", (_id,)
    )
    console.print(
        f"[bold green]Заказ #{_id} опубликован — статус изменён на 'new'[/bold green]"
    )
