from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import pandas as pd
from django.db import transaction
from django.db.models import Count, DecimalField, F, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from rest_framework import status, viewsets
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from logs.models import StoreProductLog
from notifications.utils import notify_store
from products.decorators import get_store
from products.import_utils import (
    validate_store_product_columns,
    rename_store_product_columns,
    validate_quantities,
)
from products.models import CashFlow, Product, Store, StoreProduct, StoreWorker
from .cash_summary_utils import counted_payments, calculate_cash_summary
from .models import Sale, ProductSale, Payment
from .refunds import register_cash_refund, return_products, validate_return_quantities
from .serializers import SaleSerializer, SaleCreateSerializer, SaleAuditSerializer
from .tasks import get_sales_for_dashboard, get_cancellations_dashboard, get_department_dashboard, get_products_dashboard

# Límites para archivos Excel
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
MAX_ROWS = 10000
ALLOWED_EXTENSIONS = ['.xlsx', '.xls']
ALLOWED_MIME_TYPES = [
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-excel'
]


def validate_excel_file(file_obj):
    """Valida tamaño, tipo y formato de archivo Excel"""
    if file_obj.size > MAX_FILE_SIZE:
        raise ValueError(f"Archivo muy grande. Máximo: {MAX_FILE_SIZE / 1024 / 1024}MB")
    
    import os
    ext = os.path.splitext(file_obj.name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Extensión no permitida. Use: {', '.join(ALLOWED_EXTENSIONS)}")
    
    if hasattr(file_obj, 'content_type') and file_obj.content_type not in ALLOWED_MIME_TYPES:
        raise ValueError("Tipo de archivo no válido")
    
    return True

def can_manage_store(user, store):
    """El owner opera en cualquier sucursal de su negocio; los demás, solo en la suya."""
    if store is None:
        return False
    if store.tenant.owner_id == user.pk:
        return True
    return (
        store.manager_id == user.pk
        or StoreWorker.objects.filter(store=store, worker=user).exists()
    )


class DuplicateSale(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = {"error": "Venta duplicada detectada. Por favor espera un momento."}


@method_decorator(get_store(), name="dispatch")
# Create your views here.
class SaleViewSet(viewsets.ModelViewSet):
    def get_serializer_class(self):
        if self.request.method == "POST":
            return SaleCreateSerializer
        return SaleSerializer

    def get_queryset(self):
        store = self.request.store
        user = self.request.user

        # Obtener parámetros
        date = self.request.GET.get("date")
        reservation_in_progress = self.request.GET.get("reservation_in_progress") == "true"
        sale_id = self.request.GET.get("sale_id")
        first_name = self.request.GET.get("first_name")
        last_name = self.request.GET.get("last_name")
        is_repeatedd = self.request.GET.get("is_repeatedd") == "true"
        # Construir query base
        query = {"store": store}

        if reservation_in_progress:
            query["reservation_in_progress"] = True
        else:
            query["reservation_in_progress"] = False
            if date:
                query["created_at__date"] = date

        if sale_id:
            query["id__startswith"] = sale_id

        if user.get_role() == "seller":
            query["seller"] = user

        if first_name:
            query["client__first_name__icontains"] = first_name

        if last_name:
            query["client__last_name__icontains"] = last_name

        # Si hay búsqueda por cliente, ignorar el filtro por fecha
        if (first_name or last_name) and "created_at__date" in query:
            query.pop("created_at__date")

        queryset = Sale.objects.filter(**query).select_related(
            "store", "seller", "client"
        ).prefetch_related(
            "products_sale__product__brand",
            "payments"
        )
        
        # Optimizar para listado
        if self.action == 'list':
            queryset = queryset.only(
                'id', 'total', 'created_at', 'reservation_in_progress', 'is_canceled',
                'sale_type',
                'store__id', 'store__name',
                'seller__id', 'seller__username',
                'client__id', 'client__first_name', 'client__last_name'
            )
        
        return queryset.order_by("-id")

    def perform_create(self, serializer):
        store_products_data = self.request.data.get("store_products")
        payments_data = self.request.data.get("payments")

        reference_payment = self.request.data.get("reference_payment")
        sale_exchange = self.request.data.get("sale_exchange") or {}

        reservation_in_progress = self.request.data.get("reservation_in_progress")

        if not store_products_data:
            raise ValidationError({"error": "Falta la lista de productos."})

        if not reservation_in_progress and not payments_data:
            raise ValidationError({"error": "Falta el pago de la venta."})

        self._validate_payments(
            payments_data or [], serializer.validated_data["total"], bool(reservation_in_progress)
        )

        updated_store_products = []  # Lista para almacenar instancias de StoreProduct
        logs = []  # Lista para almacenar logs de StoreProductLog

        store = self.request.store
        seller = self.request.user

        # Detectar duplicados: misma cantidad total en menos de 2 segundos
        total_quantity = sum(p['quantity'] for p in store_products_data)
        
        if Sale.objects.filter(
            store=store,
            seller=seller,
            products_sale__quantity=total_quantity,
            created_at__gte=timezone.now() - timedelta(seconds=2)
        ).exists():
            raise DuplicateSale()

        # Usar una transacción para asegurar la atomicidad
        with transaction.atomic():
            for product_data in store_products_data:
                product_data["quantity"] = Decimal(str(product_data["quantity"]))
                product_store = StoreProduct.objects.select_for_update().get(id=product_data["id"])
                
                # Validar stock disponible
                available_stock = product_store.calculate_available_stock()
                if product_data["quantity"] <= 0:
                    raise ValidationError({"error": "La cantidad debe ser mayor a 0."})
                if available_stock < product_data["quantity"]:
                    raise ValidationError({
                        "error": f"Stock insuficiente para {product_store.product.name}. "
                                 f"Disponible: {available_stock}, Solicitado: {product_data['quantity']}"
                    })

                previous_stock = product_store.stock

                if reservation_in_progress:
                    # Apartado: no descontar stock, no crear log
                    pass
                else:
                    # Venta normal: descontar stock
                    updated_stock = previous_stock - product_data["quantity"]
                    product_store.stock = updated_stock
                    updated_store_products.append(product_store)

                    logs.append(
                        StoreProductLog(
                            store_product=product_store,
                            user=seller,
                            previous_stock=previous_stock,
                            updated_stock=updated_stock,
                            action="S",
                            movement="VE",
                        )
                    )

            # Actualizar los stocks de los productos en una sola operación
            if not reservation_in_progress:
                StoreProduct.objects.bulk_update(updated_store_products, ["stock"])
            # Guardar los logs en la base de datos
            StoreProductLog.objects.bulk_create(logs)

            # Guardar la venta y asociarla al usuario actual
            sale_instance = serializer.save(
                store=store,
                seller=seller,
                reservation_in_progress=reservation_in_progress,
                sale_type="A" if reservation_in_progress else "V",
            )

            # Crear las relaciones de ProductSale
            for product_data in store_products_data:
                product_store = StoreProduct.objects.get(id=product_data["id"])
                product = product_store.product

                data = {
                    "sale": sale_instance,
                    "product": product,
                    "quantity": product_data["quantity"],
                    "price": product_data["price"],
                }
                ProductSale.objects.create(**data)

            # Crear las relaciones de Payment
            for payment_data in payments_data:
                data = {
                    "sale": sale_instance,
                    "payment_method": payment_data["payment_method"],
                    "amount": payment_data["amount"],
                    "reference": (
                        reference_payment
                        if payment_data["payment_method"] != "EF"
                        else None
                    ),
                }
                Payment.objects.create(**data)

            if sale_exchange and sale_exchange.get("id"):
                self._return_exchange_sale(sale_exchange, store, seller)

        if reservation_in_progress:
            notify_store(store, store.tenant_id, {
                'event': 'reservation_created',
                'message': f'Nuevo apartado #{sale_instance.pk} en {store.name}',
            })

        if not reservation_in_progress and sale_instance.is_repeated():
            notify_store(store, store.tenant_id, {
                'event': 'duplicate_sale',
                'message': f'Posible venta duplicada #{sale_instance.pk}',
            })

        return sale_instance

    @staticmethod
    def _validate_payments(payments_data, total, is_reservation):
        """Valida los pagos al crear: venta paga exacto el total; apartado deja un abono menor."""
        paid = Decimal("0")
        for payment_data in payments_data:
            if not isinstance(payment_data, dict):
                raise ValidationError({"error": "Pago inválido."})
            try:
                amount = Decimal(str(payment_data.get("amount")))
            except InvalidOperation:
                raise ValidationError({"error": "Monto de pago inválido."})
            if amount <= 0:
                raise ValidationError({"error": "El monto de cada pago debe ser mayor a 0."})
            if payment_data.get("payment_method") not in dict(Payment.PAYMENT_METHOD_CHOICES):
                raise ValidationError({"error": "Método de pago inválido."})
            paid += amount

        if is_reservation:
            if paid <= 0:
                raise ValidationError({"error": "El apartado requiere un abono inicial."})
            if paid >= total:
                raise ValidationError({"error": "El abono cubre el total: registra una venta."})
        elif paid != total:
            raise ValidationError({"error": "Los pagos deben sumar exactamente el total de la venta."})

    def _return_exchange_sale(self, sale_exchange, store, user):
        """Cambio de mercancía: devuelve la venta original (todo o los productos indicados).

        Corre dentro de la transacción de la venta nueva: si algo falla no se guarda nada.
        """
        original = (
            Sale.objects.select_for_update()
            .filter(id=sale_exchange["id"], store=store)
            .first()
        )
        if original is None:
            raise NotFound("Venta del cambio no encontrada.")
        if original.is_canceled or original.reservation_in_progress:
            raise ValidationError(
                {"error": "La venta del cambio está cancelada o es un apartado en curso."}
            )

        raw_quantities = sale_exchange.get("products_to_return") or {
            str(ps.pk): ps.quantity for ps in original.products_sale.all()
        }
        quantities, products_to_return = validate_return_quantities(original, raw_quantities)
        return_products(
            original, quantities, products_to_return, user, "Cambio de mercancía"
        )

    def get_object(self):
        store = self.request.store
        sale_id = self.kwargs.get("pk")  # DRF usa "pk" aunque lo sobreescribas

        try:
            sale = Sale.objects.get(id=sale_id, store=store)
            return sale
        except Sale.DoesNotExist:
            raise NotFound(detail="Sale not found for this store.")

    def update(self, request, *args, **kwargs):
        """Abono o liquidación de un apartado en curso.

        El servidor decide si se liquida: solo cuando el abono cubre lo que falta.
        """
        payment_data = request.data.get("payment")
        if not payment_data:
            return Response(
                {"detail": "payment is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            amount = Decimal(str(payment_data.get("amount")))
        except InvalidOperation:
            raise ValidationError({"error": "Monto inválido."})
        payment_method = payment_data.get("payment_method")
        if amount <= 0:
            raise ValidationError({"error": "El monto debe ser mayor a 0."})
        if payment_method not in dict(Payment.PAYMENT_METHOD_CHOICES):
            raise ValidationError({"error": "Método de pago inválido."})

        settle = not request.data.get("reservation_in_progress")
        store = request.store
        user = request.user

        with transaction.atomic():
            sale = get_object_or_404(
                Sale.objects.select_for_update(), id=kwargs.get("pk"), store=store
            )
            if sale.sale_type != "A" or not sale.reservation_in_progress or sale.is_canceled:
                raise ValidationError({"error": "Solo se pueden abonar apartados en curso."})

            remaining = sale.total - sale.get_paid()
            if settle and amount < remaining:
                raise ValidationError({"error": "El pago no cubre lo que falta del apartado."})
            if not settle and amount >= remaining:
                raise ValidationError({"error": "El abono cubre el total: liquida el apartado."})
            if settle and amount > remaining:
                raise ValidationError({"error": "El monto excede lo que falta del apartado."})

            # La referencia solo aplica a pagos que no son efectivo
            Payment.objects.create(
                sale=sale,
                payment_method=payment_method,
                amount=amount,
                reference=payment_data.get("reference") if payment_method != "EF" else None,
            )

            if settle:
                logs = []
                for product_sale in sale.products_sale.all():
                    product_store = StoreProduct.objects.select_for_update().get(
                        store=store, product=product_sale.product
                    )
                    previous_stock = product_store.stock
                    if previous_stock < product_sale.quantity:
                        raise ValidationError(
                            {"error": f"Stock insuficiente para {product_sale.product.name}."}
                        )
                    product_store.stock = previous_stock - product_sale.quantity
                    product_store.save()
                    logs.append(
                        StoreProductLog(
                            store_product=product_store,
                            user=user,
                            previous_stock=previous_stock,
                            updated_stock=product_store.stock,
                            action="S",
                            movement="VE",
                        )
                    )
                StoreProductLog.objects.bulk_create(logs)
                sale.reservation_in_progress = False
                sale.save(update_fields=["reservation_in_progress"])

        return Response(SaleSerializer(sale).data)


@method_decorator(get_store(), name="dispatch")
class CashSummaryView(APIView):
    def get(self, request):
        date = request.GET.get("date") or timezone.localdate().isoformat()
        store = request.store

        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return Response(
                {"error": "Fecha inválida. Usa el formato AAAA-MM-DD."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_data = calculate_cash_summary(store, date)

        return Response(response_data)


@method_decorator(get_store(), name="dispatch")
class SaleImportValidationView(APIView):
    def post(self, request):
        file_obj = request.FILES.get("file")

        if not file_obj:
            return Response(
                {"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            validate_excel_file(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        store = self.request.store
        tenant = self.request.user.get_tenant()

        try:
            df = pd.read_excel(file_obj, nrows=MAX_ROWS)
            
            if len(df) > MAX_ROWS:
                return Response(
                    {"error": f"Demasiadas filas. Máximo: {MAX_ROWS}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            validate_store_product_columns(df)
            df = rename_store_product_columns(df)
            validate_quantities(df)

            validation_results = []
            product_quantities = (
                {}
            )  # Diccionario para rastrear existencias por código de producto

            for _, row in df.iterrows():
                row_data = row.to_dict()
                row_data["status"] = "Exitoso"

                code = row["code"]
                quantity = row["quantity"]
                try:

                    product = Product.objects.get(code=code, brand__tenant=tenant)
                except Product.DoesNotExist:
                    row_data["status"] = "Código no encontrado"
                    validation_results.append(row_data)
                    continue

                # Verificar existencias y manejar cantidades
                if code in product_quantities:
                    available_quantity = product_quantities[code]
                else:
                    store_product = StoreProduct.objects.get(
                        product=product, store=store
                    )
                    available_quantity = store_product.calculate_available_stock()
                    product_quantities[code] = available_quantity

                if available_quantity < quantity:
                    row_data["status"] = "Cantidad insuficiente"
                    product_quantities[code] = (
                        0  # Actualizar a 0 porque no hay suficiente stock
                    )
                else:
                    product_quantities[code] -= quantity

                validation_results.append(row_data)

            return Response(validation_results, status=status.HTTP_200_OK)

        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response(
                {"error": f"Unexpected error: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


@method_decorator(get_store(), name="dispatch")
class SaleImportView(APIView):
    def post(self, request):
        file_obj = request.FILES.get("file")

        if not file_obj:
            return Response(
                {"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            validate_excel_file(file_obj)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        tenant = self.request.user.get_tenant()
        store = self.request.store
        seller = self.request.user

        try:
            df = pd.read_excel(file_obj, nrows=MAX_ROWS)
            
            if len(df) > MAX_ROWS:
                return Response(
                    {"error": f"Demasiadas filas. Máximo: {MAX_ROWS}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            validate_store_product_columns(df)
            df = rename_store_product_columns(df)

            with transaction.atomic():
                logs = []  # Lista para almacenar registros de StoreProductLog

                for _, row in df.iterrows():
                    code = row["code"]
                    quantity = row["quantity"]

                    # Obtener el producto y la relación StoreProduct
                    product = Product.objects.get(code=code, brand__tenant=tenant)
                    store_product = StoreProduct.objects.select_for_update().get(product=product, store=store)

                    previous_stock = store_product.stock
                    updated_stock = previous_stock - quantity

                    # Validar que el stock no sea negativo
                    if updated_stock < 0:
                        raise ValueError(
                            f"Insufficient stock for product {product.name} (Code: {code})."
                        )

                    # Actualizar el stock del producto
                    store_product.stock = updated_stock
                    store_product.save()

                    # Crear el log correspondiente
                    logs.append(
                        StoreProductLog(
                            store_product=store_product,
                            user=seller,
                            previous_stock=previous_stock,
                            updated_stock=updated_stock,
                            action="S",  # Acción: Salida
                            movement="VE",  # Movimiento: Venta
                        )
                    )

                    # Calcular el total de la venta y registrar la venta
                    total = product.unit_price * quantity
                    sale_instance = Sale.objects.create(
                        store=store, total=total, seller=seller
                    )

                    # Crear la relación ProductSale
                    data = {
                        "sale": sale_instance,
                        "product": product,
                        "quantity": quantity,
                        "price": product.unit_price,
                    }
                    ProductSale.objects.create(**data)

                    # Crear la relación Payment
                    data = {
                        "sale": sale_instance,
                        "payment_method": "EF",  # Método de pago por defecto
                        "amount": total,
                    }
                    Payment.objects.create(**data)

                # Guardar los logs en la base de datos
                StoreProductLog.objects.bulk_create(logs)

            return Response({}, status=status.HTTP_200_OK)

        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response(
                {"error": f"Unexpected error: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


@method_decorator(get_store(), name="dispatch")
class SaleCancelView(APIView):
    def post(self, request):
        sale_id = request.data.get("id")
        is_canceled = request.data.get("is_canceled")
        products_to_return = request.data.get("products_to_return")

        if not can_manage_store(request.user, request.store):
            return Response(
                {"error": "No tienes permiso para cancelar ventas en esta sucursal."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not is_canceled and not products_to_return:
            return Response(
                {"detail": "Se requiere is_canceled o products_to_return."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Bloquea la venta para que dos cancelaciones simultáneas no dupliquen stock ni caja
            sale = (
                Sale.objects.select_for_update()
                .filter(id=sale_id, store=request.store)
                .first()
            )
            if sale is None:
                return Response(
                    {"status": "Venta no encontrada."}, status=status.HTTP_404_NOT_FOUND
                )
            if sale.is_canceled:
                return Response(
                    {"error": "La venta ya está cancelada."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if is_canceled:
                if sale.has_return:
                    return Response(
                        {"error": "No se puede cancelar una venta con devoluciones."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                return self._cancel_full(request, sale)

            if sale.reservation_in_progress:
                return Response(
                    {"error": "Un apartado en curso solo se puede cancelar completo."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return self._return_partial(request, sale)

    def _refund_previous_days(self, request, sale, concept, amount):
        """Registra la salida de caja de hoy por dinero cobrado en días anteriores.

        El corte de caja usa el concepto (`Devolución venta #N` / `Devolución
        apartado #N`) para seguir contando esos pagos en su día original.
        """
        register_cash_refund(sale, concept, amount, request.user)

    def _cancel_full(self, request, sale):
        if sale.sale_type == "A":
            return self._cancel_reservation(request, sale)

        logs = []
        today = timezone.localdate()
        with transaction.atomic():
            for ps in sale.products_sale.all():
                sp = StoreProduct.objects.select_for_update().get(
                    store=sale.store, product=ps.product
                )
                previous_stock = sp.stock
                sp.stock += ps.quantity
                sp.save()
                logs.append(StoreProductLog(
                    store_product=sp, user=request.user,
                    previous_stock=previous_stock, updated_stock=sp.stock,
                    action="E", movement="DE",
                ))

            previous_days_amount = (
                sale.payments.exclude(created_at__date=today)
                .aggregate(total=Sum("amount"))["total"] or 0
            )
            self._refund_previous_days(
                request, sale, f"Devolución venta #{sale.pk}", previous_days_amount
            )

            sale.products_sale.all().delete()
            sale.is_canceled = True
            sale.reason_cancel = request.data.get("reason_cancel", "")
            sale.save(update_fields=["is_canceled", "reason_cancel"])
            StoreProductLog.objects.bulk_create(logs)

        return Response(
            {"sale": SaleSerializer(sale).data, "cash_back": sale.total},
            status=status.HTTP_200_OK,
        )

    def _cancel_reservation(self, request, sale):
        today = timezone.localdate()

        with transaction.atomic():
            # Pagos de días anteriores que ya se reflejaron en cortes pasados
            previous_days_amount = (
                sale.payments.exclude(created_at__date=today)
                .aggregate(total=Sum("amount"))["total"] or 0
            )

            self._refund_previous_days(
                request, sale, f"Devolución apartado #{sale.pk}", previous_days_amount
            )

            # Un apartado concluido ya descontó el stock: se regresa al cancelarlo.
            # Uno en curso nunca lo descontó, así que no hay nada que regresar.
            if not sale.reservation_in_progress:
                logs = []
                for ps in sale.products_sale.all():
                    sp = StoreProduct.objects.select_for_update().get(
                        store=sale.store, product=ps.product
                    )
                    previous_stock = sp.stock
                    sp.stock += ps.quantity
                    sp.save()
                    logs.append(StoreProductLog(
                        store_product=sp, user=request.user,
                        previous_stock=previous_stock, updated_stock=sp.stock,
                        action="E", movement="DE",
                    ))
                StoreProductLog.objects.bulk_create(logs)

            sale.is_canceled = True
            sale.reason_cancel = request.data.get("reason_cancel", "")
            sale.save(update_fields=["is_canceled", "reason_cancel"])

        cash_back = sale.get_paid()

        return Response(
            {"sale": SaleSerializer(sale).data, "cash_back": cash_back},
            status=status.HTTP_200_OK,
        )

    def _return_partial(self, request, sale):
        quantities, products_to_return = validate_return_quantities(
            sale, request.data["products_to_return"]
        )
        cash_back = return_products(
            sale, quantities, products_to_return, request.user,
            request.data.get("reason_return", ""),
        )
        return Response(
            {"sale": SaleSerializer(sale).data, "cash_back": cash_back},
            status=status.HTTP_200_OK,
        )


@method_decorator(get_store(), name="dispatch")
class SaleDashboardAsyncView(APIView):
    def get(self, request):
        year = request.query_params.get('year')
        month = request.query_params.get('month')
        tenant = self.request.user.get_tenant()
        stores = Store.objects.filter(tenant=tenant, store_type="T")
        store_ids = list(stores.values_list("id", flat=True))
        
        task = get_sales_for_dashboard.delay(store_ids, year, month)
        
        return Response({"task": task.id})


class CancellationsDashboardView(APIView):
    def get(self, request):
        year = request.query_params.get('year')
        month = request.query_params.get('month', '0')
        tenant = request.user.get_tenant()
        store_ids = list(Store.objects.filter(tenant=tenant, store_type="T").values_list("id", flat=True))
        task = get_cancellations_dashboard.delay(store_ids, year, month)
        return Response({"task": task.id})


class ProductsDashboardView(APIView):
    def get(self, request):
        year = request.query_params.get('year')
        month = request.query_params.get('month', '0')
        store_id = request.query_params.get('store_id')
        tenant = request.user.get_tenant()
        
        if store_id:
            store_ids = [store_id]
        else:
            store_ids = list(Store.objects.filter(tenant=tenant, store_type="T").values_list("id", flat=True))

        task = get_products_dashboard.delay(tenant.id, store_ids, year, month)
        return Response({"task": task.id})


class DepartmentDashboardView(APIView):
    """
    GET /api/department-dashboard/?department_id=...&year=...&month=...
    Por tienda: ventas exitosas del periodo, inversión actual y unidades en existencia del departamento; además los 10 productos más vendidos del periodo.
    department_id "0" = productos sin departamento; month "0" = todo el año.
    """
    def get(self, request):
        department_id = request.query_params.get('department_id')
        year = request.query_params.get('year')
        month = request.query_params.get('month', '0')
        if department_id is None or not year:
            return Response({"detail": "Indica el departamento y el año."}, status=status.HTTP_400_BAD_REQUEST)

        tenant = request.user.get_tenant()
        store_ids = list(Store.objects.filter(tenant=tenant, store_type="T").values_list("id", flat=True))
        task = get_department_dashboard.delay(store_ids, year, month, department_id)
        return Response({"task": task.id})


class StoresCashSummaryView(APIView):
    """
    GET /api/stores-cash-summary/?start_date=...&end_date=...&store_type=T&department_id=...
    Corte de caja bulk: todas las tiendas en ~5 queries.
    Si se envía department_id, filtra por departamento (~2 queries).
    """
    def get(self, request):
        tenant = request.user.get_tenant()
        start_date = request.GET.get("start_date")
        end_date = request.GET.get("end_date")
        store_type = request.GET.get("store_type")
        department_id = request.GET.get("department_id")

        if not start_date or not end_date:
            return Response({"error": "start_date y end_date son requeridos"}, status=status.HTTP_400_BAD_REQUEST)

        if department_id == "0":
            department_id = None

        date_range = [start_date, end_date]
        stores = Store.objects.filter(tenant=tenant).select_related("tenant", "manager").prefetch_related("printer__printer__brand")
        if store_type:
            stores = stores.filter(store_type=store_type)
        store_ids = list(stores.values_list("id", flat=True))
        store_ids_set = set(store_ids)

        if department_id:
            return self._by_department(stores, store_ids, date_range, department_id)
        return self._general(stores, store_ids, store_ids_set, date_range)

    def _by_department(self, stores, store_ids, date_range, department_id):
        # ProductSale filtrado por departamento
        ps_filter = Q(
            sale__store_id__in=store_ids,
            sale__is_canceled=False,
            sale__reservation_in_progress=False,
            sale__created_at__date__range=date_range,
            product__department_id=department_id,
        )

        # 1 — Totales por tienda
        ps_totals = (
            ProductSale.objects.filter(ps_filter)
            .values("sale__store_id")
            .annotate(
                total_received=Sum(F("price") * F("quantity"), output_field=DecimalField()),
                profit=Sum((F("price") - F("product__cost")) * F("quantity"), output_field=DecimalField()),
                sale_count=Count("sale_id", distinct=True),
            )
        )
        ps_map = {r["sale__store_id"]: r for r in ps_totals}

        # 2 — Canceladas por tienda
        canceled = (
            Sale.objects.filter(
                store_id__in=store_ids,
                reservation_in_progress=False,
                is_canceled=True,
                created_at__date__range=date_range,
            )
            .values("store_id")
            .annotate(count=Count("id"))
        )
        canceled_map = {r["store_id"]: r["count"] for r in canceled}

        totals = {"total_payment": 0, "total_sales": 0, "canceled_sales": 0, "profit": 0}
        stores_data = []

        for store in stores:
            sid = store.id
            ps = ps_map.get(sid, {"total_received": 0, "profit": 0, "sale_count": 0})
            total_received = ps["total_received"] or 0
            profit = ps["profit"] or 0
            sale_count = ps["sale_count"] or 0
            canceled_count = canceled_map.get(sid, 0)

            stores_data.append({
                "id": sid,
                "name": store.name,
                "store_type": store.store_type,
                "manager": {"id": store.manager.id, "username": store.manager.username, "full_name": store.manager.get_full_name()} if store.manager else None,
                "cash_summary": {
                    "total_payment": total_received,
                    "profit": profit,
                    "total_sales": sale_count,
                    "canceled_sales": canceled_count,
                },
            })

            totals["total_payment"] += total_received
            totals["profit"] += profit
            totals["total_sales"] += sale_count
            totals["canceled_sales"] += canceled_count

        return Response({"stores": stores_data, "totals": totals})

    def _general(self, stores, store_ids, store_ids_set, date_range):

        # Total de productos del tenant
        tenant = stores.first().tenant if stores.exists() else None
        total_products = Product.objects.filter(brand__tenant=tenant).count() if tenant else 0

        # StoreProducts por tienda
        sp_counts = (
            StoreProduct.objects.filter(store_id__in=store_ids)
            .values("store_id")
            .annotate(count=Count("id"))
        )
        sp_count_map = {r["store_id"]: r["count"] for r in sp_counts}

        # 1 — Pagos de ventas normales agrupados por tienda y método
        sold_payments = (
            counted_payments(store_ids)
            .filter(
                sale__sale_type="V",
                created_at__date__range=date_range,
            )
            .values("sale__store_id", "payment_method")
            .annotate(total=Sum("amount"))
        )
        sold_map = defaultdict(lambda: {"EF": 0, "TA": 0, "TR": 0})
        for p in sold_payments:
            sold_map[p["sale__store_id"]][p["payment_method"]] = p["total"] or 0

        # 1b — Pagos de apartados agrupados por tienda y método
        reserved_payments = (
            counted_payments(store_ids)
            .filter(
                sale__sale_type="A",
                created_at__date__range=date_range,
            )
            .values("sale__store_id", "payment_method")
            .annotate(total=Sum("amount"))
        )
        reserved_map = defaultdict(lambda: {"EF": 0, "TA": 0, "TR": 0})
        for p in reserved_payments:
            reserved_map[p["sale__store_id"]][p["payment_method"]] = p["total"] or 0

        # 2 — Ganancia por tienda (suma de Sale.profit)
        profits = (
            Sale.objects.filter(
                store_id__in=store_ids,
                is_canceled=False,
                reservation_in_progress=False,
                created_at__date__range=date_range,
            )
            .values("store_id")
            .annotate(profit=Sum("profit"))
        )
        profit_map = {r["store_id"]: r["profit"] or 0 for r in profits}

        # 3 — Conteo de ventas y canceladas por tienda
        sales_counts = (
            Sale.objects.filter(
                store_id__in=store_ids,
                reservation_in_progress=False,
                created_at__date__range=date_range,
            )
            .values("store_id")
            .annotate(
                total_sales=Count("id", filter=Q(is_canceled=False)),
                canceled_sales=Count("id", filter=Q(is_canceled=True)),
            )
        )
        sales_map = {r["store_id"]: r for r in sales_counts}

        # 3b — Conteo de apartados realizados por tienda
        reservations_counts = (
            Sale.objects.filter(
                store_id__in=store_ids,
                reservation_in_progress=True,
                is_canceled=False,
                created_at__date__range=date_range,
            )
            .values("store_id")
            .annotate(count=Count("id"))
        )
        reservations_map = {r["store_id"]: r["count"] for r in reservations_counts}

        # 4 — CashFlow por tienda
        cashflows = (
            CashFlow.objects.filter(
                store_id__in=store_ids,
                created_at__date__range=date_range,
            )
            .values("store_id", "transaction_type")
            .annotate(total=Sum("amount"))
        )
        cashflow_map = defaultdict(lambda: {"E": 0, "S": 0})
        for cf in cashflows:
            cashflow_map[cf["store_id"]][cf["transaction_type"]] = cf["total"] or 0

        # --- Construir response ---
        totals = {
            "EF": 0, "TA": 0, "TR": 0,
            "total_sold": 0, "total_reserved": 0, "total_day": 0,
            "total_sales": 0, "reservations_created": 0, "canceled_sales": 0, "profit": 0, "cash": 0,
        }
        stores_data = []

        for store in stores:
            sid = store.id
            sold = sold_map[sid]
            reserved = reserved_map[sid]

            sold_ef, sold_ta, sold_tr = sold["EF"], sold["TA"], sold["TR"]
            res_ef, res_ta, res_tr = reserved["EF"], reserved["TA"], reserved["TR"]

            # Métodos de pago combinados (ventas + apartados)
            ef = sold_ef + res_ef
            ta = sold_ta + res_ta
            tr = sold_tr + res_tr

            total_sold = sold_ef + sold_ta + sold_tr
            total_reserved = res_ef + res_ta + res_tr
            total_day = total_sold + total_reserved

            sc = sales_map.get(sid, {"total_sales": 0, "canceled_sales": 0})
            reservations_created = reservations_map.get(sid, 0)
            cf = cashflow_map[sid]
            cf_income, cf_expenses = cf["E"], cf["S"]
            net_cashflow = cf_income - cf_expenses
            profit = profit_map.get(sid, 0)
            cash = ef + net_cashflow

            store_printer = store.printer.first()
            stores_data.append({
                "id": sid,
                "name": store.name,
                "full_name": store.get_full_name(),
                "store_type": store.store_type,
                "manager": {"id": store.manager.id, "username": store.manager.username, "full_name": store.manager.get_full_name()} if store.manager else None,
                "has_all_products": sp_count_map.get(sid, 0) >= total_products,
                "printer": {"brand": store_printer.printer.brand.name, "model": store_printer.printer.model, 'id': store_printer.id } if store_printer else None,
                "cash_summary": {
                    "EF": ef,
                    "TA": ta,
                    "TR": tr,
                    "total_sold": total_sold,
                    "total_reserved": total_reserved,
                    "total_day": total_day,
                    "income": cf_income,
                    "expenses": cf_expenses,
                    "net_cashflow": net_cashflow,
                    "cash": cash,
                    "profit": profit,
                    "total_sales": sc["total_sales"],
                    "reservations_created": reservations_created,
                    "canceled_sales": sc["canceled_sales"],
                },
            })

            totals["EF"] += ef
            totals["TA"] += ta
            totals["TR"] += tr
            totals["total_sold"] += total_sold
            totals["total_reserved"] += total_reserved
            totals["total_day"] += total_day
            totals["total_sales"] += sc["total_sales"]
            totals["reservations_created"] += reservations_created
            totals["canceled_sales"] += sc["canceled_sales"]
            totals["profit"] += profit
            totals["cash"] += cash

        return Response({"stores": stores_data, "totals": totals})


@method_decorator(get_store(), name="dispatch")
class DuplicateSalesView(APIView):
    def get(self, request):
        tenant = request.user.get_tenant()

        if request.store:
            stores = Store.objects.filter(tenant=tenant, id=request.store.id)
        else:
            stores = Store.objects.filter(tenant=tenant)

        today = timezone.localdate()

        sales = Sale.objects.filter(
            store__in=stores, is_canceled=False, created_at__date=today
        ).select_related("store").order_by("store", "pk")

        duplicates = [s for s in sales.iterator(chunk_size=500) if s.is_repeated()]

        grouped = {}
        for sale in duplicates:
            store_name = sale.store.get_full_name()
            grouped.setdefault(store_name, 0)
            grouped[store_name] += 1

        notifications = [
            {"title": store_name, "messages": [f"{count} venta(s) duplicada(s)"]}
            for store_name, count in grouped.items()
        ]

        return Response(notifications)
