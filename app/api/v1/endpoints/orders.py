
# ============================================================
# ENDPOINTS DE PEDIDOS - MACKETI API
# ============================================================

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentAdmin, CurrentUser
from app.db.session import get_db

from app.models.address import Address
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus, PaymentMethod
from app.models.order_item import OrderItem
from app.models.product import Product, ProductApprovalStatus
from app.models.store import Store
from app.models.user import UserRole

from app.schemas.order import (
    OrderCreate,
    OrderRead,
    OrderStatusUpdate,
)


router = APIRouter(
    prefix="/orders",
    tags=["orders"],
)


# ============================================================
# CONSTANTES
# ============================================================

ZERO = Decimal("0.00")

# Importe máximo permitido por Numeric(12, 2).
MAX_ORDER_AMOUNT = Decimal("9999999999.99")

ALLOWED_STATUS_TRANSITIONS = {
    OrderStatus.PENDING: {
        OrderStatus.CONFIRMED,
        OrderStatus.CANCELLED,
    },
    OrderStatus.CONFIRMED: {
        OrderStatus.PREPARING,
        OrderStatus.SHIPPED,
        OrderStatus.CANCELLED,
    },
    OrderStatus.PREPARING: {
        OrderStatus.SHIPPED,
        OrderStatus.CANCELLED,
    },
    OrderStatus.SHIPPED: {
        OrderStatus.DELIVERED,
    },
}


# ============================================================
# HELPER: GENERAR NÚMERO DE PEDIDO
# ============================================================

async def _generate_order_number(
    db: AsyncSession,
) -> str:
    """
    Genera un número de pedido único utilizando
    una secuencia de PostgreSQL.

    Formato: MK-2026-00001
    """

    year = datetime.now(timezone.utc).year

    result = await db.execute(
        text("SELECT nextval('order_number_seq')")
    )

    sequence_number = result.scalar_one()

    return f"MK-{year}-{sequence_number:05d}"


# ============================================================
# HELPER: OBTENER UN PEDIDO
# ============================================================

async def _get_order(
    db: AsyncSession,
    order_number: str,
    *,
    lock: bool = False,
) -> Order:
    """
    Obtiene un pedido con sus artículos.

    Si lock=True, bloquea el registro hasta que
    finalice la transacción.
    """

    query = (
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.order_number == order_number)
    )

    if lock:
        query = query.with_for_update(of=Order)

    result = await db.execute(query)

    order = result.scalar_one_or_none()

    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pedido no encontrado",
        )

    return order


# ============================================================
# HELPER: RESTAURAR INVENTARIO
# ============================================================

async def _restore_order_stock(
    db: AsyncSession,
    order: Order,
) -> None:
    """
    Devuelve al inventario las cantidades de un pedido.

    Debe ejecutarse después de bloquear el pedido
    y validar que puede cancelarse.
    """

    for item in sorted(
        order.items,
        key=lambda item: item.offer_id,
    ):

        result = await db.execute(
            select(Offer)
            .where(Offer.id == item.offer_id)
            .with_for_update(of=Offer)
        )

        offer = result.scalar_one_or_none()

        if offer is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"No se pudo restaurar el inventario "
                    f"de la oferta {item.offer_id}"
                ),
            )

        if item.stock_reserved == 0:
            continue

        offer.stock += item.stock_reserved

        if (
            offer.deleted_at is None
            and offer.status == OfferStatus.OUT_OF_STOCK
            and offer.stock > 0
        ):
            offer.status = OfferStatus.ACTIVE


# ============================================================
# CREAR PEDIDO (COMPRADOR)
# ============================================================

@router.post(
    "",
    response_model=OrderRead,
    status_code=status.HTTP_201_CREATED,
    summary="Crear un pedido desde el carrito",
)
async def create_order(
    data: OrderCreate,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Order:
    """
    Crea un pedido a partir del carrito del comprador.

    - Valida la dirección de envío.
    - Valida las ofertas y sus existencias.
    - Bloquea el inventario durante la transacción.
    - Calcula los importes en el servidor.
    - Guarda los datos históricos del pedido.
    """

    # --------------------------------------------------------
    # 1. VALIDAR MÉTODO DE PAGO
    # --------------------------------------------------------

    if data.payment_method != PaymentMethod.COD:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Actualmente solo se admite pago contra entrega",
        )

    # --------------------------------------------------------
    # 2. VALIDAR DIRECCIÓN DE ENVÍO
    # --------------------------------------------------------

    result = await db.execute(
        select(Address)
        .where(Address.id == data.shipping_address_id)
        .where(Address.user_id == current_user.id)
        .where(Address.deleted_at.is_(None))
    )

    address = result.scalar_one_or_none()

    if address is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dirección de envío no encontrada",
        )

    # --------------------------------------------------------
    # 3. VALIDAR ARTÍCULOS
    # --------------------------------------------------------

    if not data.items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El pedido debe contener al menos un artículo",
        )

    offer_ids = [
        item.offer_id for item in data.items
    ]

    if len(offer_ids) != len(set(offer_ids)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se permiten ofertas repetidas en un pedido",
        )

    # --------------------------------------------------------
    # 4. VALIDAR OFERTAS Y CALCULAR IMPORTES
    # --------------------------------------------------------

    subtotal = ZERO

    order_items_to_create: list[dict] = []

    # Ordenamos para adquirir los bloqueos siempre
    # en el mismo orden y reducir posibles deadlocks.

    for item_data in sorted(
        data.items,
        key=lambda item: item.offer_id,
    ):

        # Bloquear la oferta durante la transacción.

        result = await db.execute(
            select(Offer)
            .where(Offer.id == item_data.offer_id)
            .where(
                Offer.store.has(
                    Store.is_active.is_(True)
                    & Store.is_verified.is_(True)
                    & Store.deleted_at.is_(None)
                )
            )
            .where(Offer.deleted_at.is_(None))
            .with_for_update(of=Offer)
        )

        offer = result.scalar_one_or_none()

        if offer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Oferta {item_data.offer_id} no encontrada",
            )

        # Comprobar estado de la oferta.

        if offer.status != OfferStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"La oferta {offer.id} no está activa",
            )

        # No admitir productos que requieran
        # una validación especial aún no implementada.

        if offer.requires_prescription:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Esta oferta requiere autorización especial",
            )

        # Comprobar existencias.

        if (
            not offer.stock_unlimited
            and offer.stock < item_data.quantity
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Stock insuficiente para la oferta {offer.id}",
            )

        # Obtener el producto y sus imágenes.

        result = await db.execute(
            select(Product)
            .options(selectinload(Product.images))
            .where(Product.id == offer.product_id)
            .where(Product.is_active.is_(True))
            .where(
                Product.approval_status
                == ProductApprovalStatus.APPROVED
            )
        )

        product = result.scalar_one_or_none()

        if product is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Producto de la oferta {offer.id} no encontrado",
            )

        # ----------------------------------------------------
        # CALCULAR PRECIO
        # ----------------------------------------------------

        unit_price = Decimal(str(offer.price))

        if not unit_price.is_finite() or unit_price <= ZERO:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Precio inválido para la oferta {offer.id}",
            )

        line_total = unit_price * item_data.quantity

        subtotal += line_total

        if (
            line_total > MAX_ORDER_AMOUNT
            or subtotal > MAX_ORDER_AMOUNT
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El importe supera el máximo permitido",
            )

        # Obtener imagen para el snapshot.

        image_url = (
            product.images[0].url
            if product.images
            else None
        )

        # Preparar el artículo del pedido.

        order_items_to_create.append({
            "offer_id": offer.id,
            "store_id": offer.store_id,
            "product_name": product.name,
            "product_slug": product.slug,
            "product_image_url": image_url,
            "unit_price": unit_price,
            "quantity": item_data.quantity,
                "stock_reserved": 0 if offer.stock_unlimited else item_data.quantity,
            "line_total": line_total,
        })

        # ----------------------------------------------------
        # DESCONTAR INVENTARIO
        # ----------------------------------------------------

        if not offer.stock_unlimited:

            offer.stock -= item_data.quantity

            if offer.stock == 0:
                offer.status = OfferStatus.OUT_OF_STOCK

    # --------------------------------------------------------
    # 5. CALCULAR TOTALES
    # --------------------------------------------------------

    shipping_cost = ZERO
    discount = ZERO

    total = subtotal + shipping_cost - discount

    # --------------------------------------------------------
    # 6. GENERAR NÚMERO DE PEDIDO
    # --------------------------------------------------------

    order_number = await _generate_order_number(db)

    # --------------------------------------------------------
    # 7. CREAR PEDIDO
    # --------------------------------------------------------

    order = Order(
        order_number=order_number,
        buyer_id=current_user.id,
        shipping_address_id=address.id,

        # Snapshot de dirección.
        shipping_recipient_name=address.recipient_name,
        shipping_recipient_phone=address.recipient_phone,
        shipping_city=address.city,
        shipping_neighborhood=address.neighborhood,
        shipping_address_line=address.address_line,
        shipping_reference=address.reference,
        shipping_latitude=address.latitude,
        shipping_longitude=address.longitude,

        # Estado y método de pago.
        status=OrderStatus.PENDING,
        payment_method=data.payment_method,

        # Importes.
        subtotal=subtotal,
        shipping_cost=shipping_cost,
        discount=discount,
        total=total,
        currency="XAF",

        # Información adicional.
        customer_note=data.customer_note,
    )

    db.add(order)

    await db.flush()

    # --------------------------------------------------------
    # 8. CREAR ARTÍCULOS DEL PEDIDO
    # --------------------------------------------------------

    for item_dict in order_items_to_create:

        order_item = OrderItem(
            order_id=order.id,
            **item_dict,
        )

        db.add(order_item)

    await db.flush()

    # Recargar el pedido con sus artículos.

    await db.refresh(order)

    await db.refresh(
        order,
        attribute_names=["items"],
    )

    return order


# ============================================================
# MIS PEDIDOS (COMPRADOR)
# ============================================================

@router.get(
    "/me",
    response_model=list[OrderRead],
    summary="Listar mis pedidos",
)
async def list_my_orders(
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Order]:

    result = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.buyer_id == current_user.id)
        .order_by(
            Order.created_at.desc(),
            Order.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    return list(result.scalars().all())


# ============================================================
# PEDIDOS DE VENDEDORES
# ============================================================

@router.get(
    "/store/me",
    response_model=list[OrderRead],
    summary="Pedidos de mis tiendas",
    deprecated=True,
)
async def list_store_orders(
    current_user: CurrentUser,
) -> list[Order]:
    """
    Endpoint reservado para la futura gestión
    independiente de pedidos por vendedor.
    """

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "La gestión de pedidos se realiza "
            "actualmente desde administración"
        ),
    )


# ============================================================
# OBTENER PEDIDO POR NÚMERO
# ============================================================

@router.get(
    "/{order_number}",
    response_model=OrderRead,
    summary="Obtener un pedido por número",
)
async def get_order(
    order_number: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Order:

    order = await _get_order(
        db,
        order_number,
    )

    is_admin = UserRole.ADMIN in current_user.roles

    is_buyer = order.buyer_id == current_user.id

    if not (is_admin or is_buyer):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para ver este pedido",
        )

    return order


# ============================================================
# CANCELAR PEDIDO (COMPRADOR)
# ============================================================

@router.post(
    "/{order_number}/cancel",
    response_model=OrderRead,
    summary="Cancelar un pedido pendiente",
)
async def cancel_order(
    order_number: str,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Order:
    """
    Permite al comprador cancelar un pedido pendiente.

    Restaura el inventario dentro de la misma
    transacción de base de datos.
    """

    order = await _get_order(
        db,
        order_number,
        lock=True,
    )

    if order.buyer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo el comprador puede cancelar este pedido",
        )

    if order.payment_method != PaymentMethod.COD:
        raise HTTPException(
            status_code=409,
            detail="This order requires payment review",
        )

    if order.status != OrderStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Solo se pueden cancelar pedidos pendientes",
        )

    await _restore_order_stock(
        db,
        order,
    )

    order.status = OrderStatus.CANCELLED

    order.cancelled_at = datetime.now(timezone.utc)

    await db.flush()

    await db.refresh(order)

    await db.refresh(
        order,
        attribute_names=["items"],
    )

    return order


# ============================================================
# ACTUALIZAR ESTADO DEL PEDIDO (ADMIN)
# ============================================================

@router.patch(
    "/{order_number}/status",
    response_model=OrderRead,
    summary="Cambiar el estado de un pedido",
)
async def update_order_status(
    order_number: str,
    data: OrderStatusUpdate,
    current_admin: CurrentAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Order:
    """
    Permite al administrador cambiar el estado
    del pedido respetando las transiciones válidas.
    """

    order = await _get_order(
        db,
        order_number,
        lock=True,
    )

    # Una actualización repetida no tiene efectos adicionales.

    if order.status == data.status:
        return order

    allowed_statuses = ALLOWED_STATUS_TRANSITIONS.get(
        order.status,
        set(),
    )

    if data.status not in allowed_statuses:

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"No se permite cambiar el estado "
                f"de {order.status.value} "
                f"a {data.status.value}"
            ),
        )

    now = datetime.now(timezone.utc)

    # Restaurar inventario si el administrador cancela.

    if data.status == OrderStatus.CANCELLED:

        # No cancelar pagos que necesiten reembolso.
        if order.payment_method != PaymentMethod.COD:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Este pedido requiere una revisión del pago",
            )

        await _restore_order_stock(
            db,
            order,
        )

        order.cancelled_at = now

    elif data.status == OrderStatus.CONFIRMED:

        order.confirmed_at = now

    elif data.status == OrderStatus.SHIPPED:

        order.shipped_at = now

    elif data.status == OrderStatus.DELIVERED:

        order.delivered_at = now

    order.status = data.status

    await db.flush()

    await db.refresh(order)

    await db.refresh(
        order,
        attribute_names=["items"],
    )

    return order


# ============================================================
# LISTAR TODOS LOS PEDIDOS (ADMIN)
# ============================================================

@router.get(
    "",
    response_model=list[OrderRead],
    summary="Listar todos los pedidos",
)
async def list_all_orders(
    current_admin: CurrentAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    order_status: OrderStatus | None = None,
) -> list[Order]:
    """
    Lista todos los pedidos del marketplace.

    Permite paginación y filtrado por estado.
    Solo disponible para administradores.
    """

    query = (
        select(Order)
        .options(selectinload(Order.items))
    )

    if order_status is not None:

        query = query.where(
            Order.status == order_status
        )

    query = (
        query
        .order_by(
            Order.created_at.desc(),
            Order.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    result = await db.execute(query)

    return list(result.scalars().all())
