from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from prompt_toolkit import prompt
from psycopg.rows import class_row
from rich.panel import Panel
from rich.table import Table

from auth import ROLE_WORKER, auth_user
from console import console, render_error
from db import get_conn
from validators import YesNoValidator
from commands import command, CATEGORY_TRANSFERS, CATEGORY_ORDERS

_WORKER_ONLY = [ROLE_WORKER]


@dataclass
class TransferInfo:
    id: int
    status: str
    total_amount: Decimal
    created_at: datetime
    from_city: str
    from_label: str | None
    to_city: str
    to_label: str | None
    arriving_at: datetime | None


@dataclass
class TransferItem:
    id: int
    product_id: int
    product_name: str
    product_sku: str
    qty: int
    status: str
    reserve_id: int | None


@dataclass
class DeliveryInfo:
    delivery_id: int
    order_id: int
    delivery_status: str
    warehouse_id: int
    order_status: str


@dataclass
class DeliveryItem:
    id: int
    delivery_id: int
    reserve_id: int
    status: str
    product_id: int
    product_name: str
    product_sku: str
    qty: int


STATUS_LABELS_TRANSFER = {
    "planned": "Запланировано",
    "shipping": "Отгружается",
    "in_transit": "В пути",
    "arrived": "Прибыло",
    "received": "Принято",
}


def _require_warehouse() -> int | None:
    user = auth_user()
    if user.warehouse_id is None:
        render_error("У вашего аккаунта не указан склад. Обратитесь к администратору.")
        return None
    return user.warehouse_id


def _get_transfer(conn, transfer_id: str) -> TransferInfo | None:
    with conn.cursor(row_factory=class_row(TransferInfo)) as cur:
        cur.execute("""
            SELECT t.id, t.status, t.total_amount, t.created_at,
                   cf.name AS from_city, wf.label AS from_label,
                   ct.name AS to_city, wt.label AS to_label,
                   t.arriving_at
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            JOIN catalog.warehouses wt ON wt.id = t.to_warehouse_id
            JOIN catalog.cities ct ON ct.id = wt.city_id
            WHERE t.id = %s
        """, (transfer_id,))
        return cur.fetchone()


def _get_transfer_items(conn, transfer_id: int, status: str | None = None) -> list[TransferItem]:
    with conn.cursor(row_factory=class_row(TransferItem)) as cur:
        if status:
            cur.execute("""
                SELECT ti.id, ti.product_id, p.name AS product_name, p.sku AS product_sku,
                       ti.qty, ti.status, ti.reserve_id
                FROM inventory.transfer_items ti
                JOIN catalog.products p ON p.id = ti.product_id
                WHERE ti.transfer_id = %s AND ti.status = %s
                ORDER BY ti.id
            """, (transfer_id, status))
        else:
            cur.execute("""
                SELECT ti.id, ti.product_id, p.name AS product_name, p.sku AS product_sku,
                       ti.qty, ti.status, ti.reserve_id
                FROM inventory.transfer_items ti
                JOIN catalog.products p ON p.id = ti.product_id
                WHERE ti.transfer_id = %s
                ORDER BY ti.id
            """, (transfer_id,))
        return cur.fetchall()


def _render_transfer(t: TransferInfo, items: list[TransferItem]) -> None:
    from_str = f"{t.from_city}{f' ({t.from_label})' if t.from_label else ''}"
    to_str = f"{t.to_city}{f' ({t.to_label})' if t.to_label else ''}"

    meta = Table(show_header=False, box=None, padding=(0, 2))
    meta.add_column("k", style="bold cyan", width=12)
    meta.add_column("v", style="white")
    meta.add_row("Статус", STATUS_LABELS_TRANSFER.get(t.status, t.status))
    meta.add_row("Сумма", f"{t.total_amount:,.2f} ₽")
    if t.arriving_at:
        meta.add_row("Прибытие", t.arriving_at.strftime("%d.%m.%Y %H:%M"))

    table = Table(show_header=True, header_style="bold cyan", padding=(0, 2))
    table.add_column("SKU", style="green", min_width=10)
    table.add_column("Название", style="yellow", min_width=22)
    table.add_column("Кол-во", style="white", min_width=8, justify="right")
    table.add_column("Статус", style="magenta", min_width=12)
    table.add_column("Резерв", style="dim", min_width=8)
    for item in items:
        table.add_row(
            item.product_sku, item.product_name, str(item.qty),
            item.status, str(item.reserve_id) if item.reserve_id else "—",
        )

    console.print(Panel(
        meta,
        title=f"[bold green]Накладная #{t.id}  {from_str} → {to_str}[/bold green]",
        border_style="green",
        expand=False,
    ))
    console.print(table)
    console.print()


@command(
    "list transfers shipping", "трансферы, ожидающие отгрузки с моего склада",
    CATEGORY_TRANSFERS, _WORKER_ONLY,
)
def list_transfers_shipping() -> None:
    wh_id = _require_warehouse()
    if wh_id is None:
        return

    conn = get_conn()
    with conn.cursor(row_factory=class_row(TransferInfo)) as cur:
        cur.execute("""
            SELECT t.id, t.status, t.total_amount, t.created_at,
                   cf.name AS from_city, wf.label AS from_label,
                   ct.name AS to_city, wt.label AS to_label,
                   t.arriving_at
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            JOIN catalog.warehouses wt ON wt.id = t.to_warehouse_id
            JOIN catalog.cities ct ON ct.id = wt.city_id
            WHERE t.status = 'shipping' AND t.from_warehouse_id = %s
            ORDER BY t.id
        """, (wh_id,))
        transfers = cur.fetchall()

    if not transfers:
        console.print("[dim]Нет накладных для отгрузки[/dim]")
        return

    for t in transfers:
        items = _get_transfer_items(conn, t.id)
        _render_transfer(t, items)


@command("ship transfer", "отгрузить трансфер (по позициям)", CATEGORY_TRANSFERS, _WORKER_ONLY)
def ship_transfer(transfer_id: str) -> None:
    wh_id = _require_warehouse()
    if wh_id is None:
        return

    conn = get_conn()
    t = _get_transfer(conn, transfer_id)
    if t is None:
        render_error(f"Накладная #{transfer_id} не найдена")
        return
    if t.status != "shipping":
        render_error(f"Накладная #{transfer_id} не в статусе отгрузки (статус: {t.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            "SELECT from_warehouse_id FROM inventory.transfers WHERE id = %s", (transfer_id,)
        )
        row = cur.fetchone()
    if row is None or row[0] != wh_id:
        render_error("Эта накладная не принадлежит вашему складу")
        return

    items = _get_transfer_items(conn, t.id, status="planned")
    if not items:
        console.print("[dim]Нет позиций для отгрузки[/dim]")
        return

    _render_transfer(t, _get_transfer_items(conn, t.id))

    for item in items:
        answer = prompt(
            f"Отгрузить [{item.product_sku}] {item.product_name} × {item.qty} шт.? (y/n, д/н): ",
            validator=YesNoValidator(),
        )
        if not YesNoValidator.is_yes(answer):
            console.print(f"[dim]Пропущено: {item.product_name}[/dim]")
            continue

        conn.execute(
            "UPDATE inventory.transfer_items SET status = 'shipped' WHERE id = %s", (item.id,)
        )
        console.print(f"[green]✓ {item.product_name} × {item.qty} — отгружено[/green]")

    # Проверяем: остались ли необработанные позиции
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM inventory.transfer_items"
            " WHERE transfer_id = %s AND status = 'planned'",
            (transfer_id,),
        )
        count_row = cur.fetchone()
        remaining = count_row[0] if count_row else 0

    if remaining == 0:
        all_done = False
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM inventory.transfers WHERE id = %s FOR UPDATE",
                    (transfer_id,),
                )
                status_row = cur.fetchone()
                cur_status = status_row[0] if status_row else None
                if cur_status == "shipping":
                    cur.execute("""
                        UPDATE inventory.transfers
                        SET status = 'in_transit',
                            arriving_at = NOW() + (
                                SELECT r.duration FROM inventory.routes r
                                WHERE r.from_city_id = (
                                    SELECT city_id FROM catalog.warehouses WHERE id = %s
                                )
                                AND r.to_city_id = (
                                    SELECT city_id FROM catalog.warehouses WHERE id = t.to_warehouse_id
                                )
                                FROM inventory.transfers t WHERE t.id = %s
                            )
                        WHERE id = %s
                    """, (wh_id, transfer_id, transfer_id))
                    all_done = True

        if all_done:
            console.print(
                f"\n[bold green]Все позиции отгружены. "
                f"Накладная #{transfer_id} переведена в статус 'в пути'.[/bold green]"
            )
    else:
        console.print(f"\n[yellow]Осталось обработать: {remaining} позиций[/yellow]")


@command(
    "check transfers", "проверить прибытие трансферов на мой склад",
    CATEGORY_TRANSFERS, _WORKER_ONLY,
)
def check_transfers() -> None:
    wh_id = _require_warehouse()
    if wh_id is None:
        return

    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT t.id, cf.name, wf.label
            FROM inventory.transfers t
            JOIN catalog.warehouses wf ON wf.id = t.from_warehouse_id
            JOIN catalog.cities cf ON cf.id = wf.city_id
            WHERE t.status = 'in_transit'
            AND t.to_warehouse_id = %s
            AND t.arriving_at <= NOW()
        """, (wh_id,))
        arrived = cur.fetchall()

    if not arrived:
        console.print("[dim]Нет прибывших накладных[/dim]")
        return

    for transfer_id, from_city, from_label in arrived:
        conn.execute(
            "UPDATE inventory.transfers SET status = 'arrived' WHERE id = %s",
            (transfer_id,),
        )
        src = f"{from_city}{f' ({from_label})' if from_label else ''}"
        console.print(
            f"[green]✓ Накладная #{transfer_id} из {src} — отмечена как прибывшая[/green]"
        )


@command("receive transfer", "разгрузить трансфер", CATEGORY_TRANSFERS, _WORKER_ONLY)
def receive_transfer(transfer_id: str) -> None:
    wh_id = _require_warehouse()
    if wh_id is None:
        return

    conn = get_conn()
    t = _get_transfer(conn, transfer_id)
    if t is None:
        render_error(f"Накладная #{transfer_id} не найдена")
        return
    if t.status != "arrived":
        render_error(f"Накладная #{transfer_id} не прибыла (статус: {t.status})")
        return

    with conn.cursor() as cur:
        cur.execute(
            "SELECT to_warehouse_id FROM inventory.transfers WHERE id = %s", (transfer_id,)
        )
        row = cur.fetchone()
    if row is None or row[0] != wh_id:
        render_error("Эта накладная адресована другому складу")
        return

    items = _get_transfer_items(conn, t.id, status="shipped")
    if not items:
        console.print("[dim]Нет позиций для разгрузки[/dim]")
        return

    _render_transfer(t, _get_transfer_items(conn, t.id))

    for item in items:
        dest = "в резерв" if item.reserve_id else "в сток"
        answer = prompt(
            f"Принять [{item.product_sku}] {item.product_name} × {item.qty} шт. ({dest})?"
            " (y/n, д/н): ",
            validator=YesNoValidator(),
        )
        if not YesNoValidator.is_yes(answer):
            console.print(f"[dim]Пропущено: {item.product_name}[/dim]")
            continue

        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE inventory.transfer_items SET status = 'received' WHERE id = %s",
                    (item.id,),
                )
                if item.reserve_id is not None:
                    cur.execute(
                        "UPDATE inventory.reserves SET qty = qty + %s WHERE id = %s",
                        (item.qty, item.reserve_id),
                    )
                else:
                    cur.execute("""
                        INSERT INTO inventory.stock (warehouse_id, product_id, qty)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (warehouse_id, product_id)
                        DO UPDATE SET qty = inventory.stock.qty + EXCLUDED.qty
                    """, (wh_id, item.product_id, item.qty))

        console.print(f"[green]✓ {item.product_name} × {item.qty} — принято ({dest})[/green]")

    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM inventory.transfer_items"
            " WHERE transfer_id = %s AND status != 'received'",
            (transfer_id,),
        )
        count_row = cur.fetchone()
        remaining = count_row[0] if count_row else 0

    if remaining == 0:
        conn.execute(
            "UPDATE inventory.transfers SET status = 'received', received_at = NOW()"
            " WHERE id = %s",
            (transfer_id,),
        )
        console.print(f"\n[bold green]Накладная #{transfer_id} полностью разгружена[/bold green]")
    else:
        console.print(f"\n[yellow]Осталось принять: {remaining} позиций[/yellow]")


@command("ship delivery", "отгрузить заказ (по позициям)", CATEGORY_ORDERS, _WORKER_ONLY)
def ship_delivery(order_id: str) -> None:
    wh_id = _require_warehouse()
    if wh_id is None:
        return

    conn = get_conn()
    with conn.cursor(row_factory=class_row(DeliveryInfo)) as cur:
        cur.execute(
            "SELECT delivery_id, order_id, delivery_status, warehouse_id, order_status"
            " FROM inventory.worker_deliveries WHERE order_id = %s AND warehouse_id = %s",
            (order_id, wh_id),
        )
        delivery = cur.fetchone()

    if delivery is None:
        render_error(f"Доставка для заказа #{order_id} не найдена на вашем складе")
        return
    if delivery.delivery_status not in ("planned", "shipping"):
        render_error(
            f"Доставка для заказа #{order_id} уже завершена (статус: {delivery.delivery_status})"
        )
        return

    # Переводим в shipping при первой обработке
    if delivery.delivery_status == "planned":
        conn.execute(
            "UPDATE inventory.deliveries SET status = 'shipping' WHERE id = %s",
            (delivery.delivery_id,),
        )

    with conn.cursor(row_factory=class_row(DeliveryItem)) as cur:
        cur.execute("""
            SELECT di.id, di.delivery_id, di.reserve_id, di.status,
                   p.id AS product_id, p.name AS product_name, p.sku AS product_sku,
                   r.qty
            FROM inventory.delivery_items di
            JOIN inventory.reserves r ON r.id = di.reserve_id
            JOIN catalog.products p ON p.id = r.product_id
            WHERE di.delivery_id = %s AND di.status = 'planned'
            ORDER BY di.id
        """, (delivery.delivery_id,))
        items = cur.fetchall()

    if not items:
        console.print("[dim]Нет позиций для отгрузки[/dim]")
        return

    console.print(f"\n[bold cyan]Доставка для заказа #{order_id}[/bold cyan]\n")

    for item in items:
        answer = prompt(
            f"Отгрузить [{item.product_sku}] {item.product_name} × {item.qty} шт.? (y/n, д/н): ",
            validator=YesNoValidator(),
        )
        if not YesNoValidator.is_yes(answer):
            console.print(f"[dim]Пропущено: {item.product_name}[/dim]")
            continue

        conn.execute(
            "UPDATE inventory.delivery_items SET status = 'shipped' WHERE id = %s",
            (item.id,),
        )
        console.print(f"[green]✓ {item.product_name} × {item.qty} — отгружено[/green]")

    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM inventory.delivery_items"
            " WHERE delivery_id = %s AND status != 'shipped'",
            (delivery.delivery_id,),
        )
        count_row = cur.fetchone()
        remaining = count_row[0] if count_row else 0

    if remaining == 0:
        conn.execute(
            "UPDATE inventory.deliveries SET status = 'shipped', shipped_at = NOW()"
            " WHERE id = %s",
            (delivery.delivery_id,),
        )
        console.print(
            f"\n[bold green]Все позиции отгружены. "
            f"Доставка для заказа #{order_id} завершена.[/bold green]"
        )
    else:
        console.print(f"\n[yellow]Осталось отгрузить: {remaining} позиций[/yellow]")
