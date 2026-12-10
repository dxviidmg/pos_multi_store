from decimal import Decimal, InvalidOperation

from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from logs.models import StoreProductLog
from products.models import CashFlow, StoreProduct


def validate_return_quantities(sale, raw_quantities):
    """Valida {id de ProductSale: cantidad} y devuelve (cantidades, ProductSale a devolver).

    Las cantidades en 0 se ignoran. Solo se aceptan productos de la venta.
    """
    quantities = {}
    for ps_id, raw_qty in raw_quantities.items():
        try:
            qty = Decimal(str(raw_qty))
        except InvalidOperation:
            raise ValidationError({"error": "Cantidad inválida."})
        if qty < 0:
            raise ValidationError({"error": "Cantidad inválida."})
        if qty > 0:
            quantities[str(ps_id)] = qty

    products_to_return = sale.products_sale.filter(id__in=quantities.keys())
    if not quantities or products_to_return.count() != len(quantities):
        raise NotFound("No se encontraron productos.")
    if any(quantities[str(ps.pk)] > ps.quantity for ps in products_to_return):
        raise ValidationError({"error": "No se puede devolver más de lo vendido."})
    return quantities, products_to_return


def register_cash_refund(sale, concept, amount, user):
    """Salida de caja de hoy por dinero devuelto; el corte la identifica por su concepto."""
    if amount > 0:
        CashFlow.objects.create(
            store=sale.store,
            concept=concept,
            transaction_type="S",
            amount=amount,
            user=user,
        )


def return_products(sale, quantities, products_to_return, user, reason=""):
    """Devuelve productos de una venta: stock, logs, nuevo total y salida de caja.

    Los pagos originales no se tocan: el dinero devuelto sale de la caja de hoy.
    Devuelve el monto a reembolsar.
    """
    logs = []
    with transaction.atomic():
        for ps in products_to_return:
            qty = quantities[str(ps.pk)]
            ps.quantity -= qty
            if ps.quantity <= 0:
                ps.delete()
            else:
                ps.save()

            sp = StoreProduct.objects.select_for_update().get(
                store=sale.store, product=ps.product
            )
            previous_stock = sp.stock
            sp.stock += qty
            sp.save()
            logs.append(StoreProductLog(
                store_product=sp, user=user,
                previous_stock=previous_stock, updated_stock=sp.stock,
                action="E", movement="DE",
            ))

        new_total = sum(p.get_total() for p in sale.products_sale.all())
        cash_back = sale.total - new_total

        sale.total = new_total
        sale.has_return = True
        sale.reason_return = reason
        sale.save(update_fields=["total", "has_return", "reason_return"])
        register_cash_refund(sale, f"Devolución venta #{sale.pk}", cash_back, user)
        StoreProductLog.objects.bulk_create(logs)

    return cash_back
