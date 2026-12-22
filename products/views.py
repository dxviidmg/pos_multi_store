import time
from datetime import datetime, timedelta

import pandas as pd
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, DecimalField, F, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.constants import LogAction, LogMovement, Unit
from logs.models import ProductPriceLog, StoreProductLog
from notifications.utils import notify_store
from .decorators import get_store
from .eleventa_import import (
    MAX_BRAND_LENGTH,
    MAX_NAME_LENGTH,
    apply_edits,
    apply_wholesale_options,
    parse_edits,
    parse_eleventa_file,
    parse_wholesale_options,
    validate_eleventa_rows,
)
from .import_corrections import SUCCESS_STATUS, parse_excluded_codes, parse_removed_rows, serialize_rows, to_decimal
from .import_utils import (
    validate_store_product_columns,
    rename_store_product_columns,
    validate_quantities,
    parse_unit,
)
from .models import (
    Brand,
    CashFlow,
    Department,
    Distribution,
    Product,
    Store,
    StockUpdateRequest,
    StoreProduct,
    ProductConversion,
    StoreWorker,
    Transfer,
)
from .product_import import (
    apply_template_edits,
    parse_template_edits,
    read_template_rows,
    validate_product_rows,
)
from .serializers import (
    BrandSerializer,
    CashFlowCreateSerializer,
    CashFlowSerializer,
    DepartmentSerializer,
    DistributionSerializer,
    ProductConversionSerializer,
    ProductSerializer,
    StockUpdateRequestSerializer,
    StoreBaseSerializer,
    StoreCashSummarySerializer,
    StoreProductBaseSerializer,
    StoreProductCodeSerializer,
    StoreProductForStockSerializer,
    StoreProductSerializer,
    StoreWorkerSerializer,
    TransferSerializer,
)

# Configuración de límites para archivos Excel
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
MAX_ROWS = 10000  # Máximo 10,000 filas
ALLOWED_EXTENSIONS = ['.xlsx', '.xls']
ALLOWED_MIME_TYPES = [
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/vnd.ms-excel'
]


def validate_excel_file(file_obj):
    """Valida tamaño, tipo y formato de archivo Excel"""
    # Validar tamaño
    if file_obj.size > MAX_FILE_SIZE:
        raise ValueError(f"Archivo muy grande. Máximo: {MAX_FILE_SIZE / 1024 / 1024}MB")
    
    # Validar extensión
    import os
    ext = os.path.splitext(file_obj.name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Extensión no permitida. Use: {', '.join(ALLOWED_EXTENSIONS)}")
    
    # Validar MIME type
    if hasattr(file_obj, 'content_type') and file_obj.content_type not in ALLOWED_MIME_TYPES:
        raise ValueError("Tipo de archivo no válido")
    
    return True


from typing import Optional
from django.db.models import QuerySet


def annotate_stock_info(queryset: QuerySet) -> QuerySet:
    """Agrega anotaciones de stock reservado y disponible al queryset
    
    Args:
        queryset: QuerySet de StoreProduct
        
    Returns:
        QuerySet con anotaciones 'reserved_stock' y 'available_stock'
    """
    from sales.models import ProductSale
    
    # Subquery para stock reservado en transferencias
    reserved_transfers = Transfer.objects.filter(
        product=OuterRef('product'),
        origin_store=OuterRef('store'),
        transfer_datetime__isnull=True,
        distribution__isnull=True
    ).values('product', 'origin_store').annotate(
        total=Sum('quantity')
    ).values('total')
    
    # Subquery para stock reservado en ventas
    reserved_sales = ProductSale.objects.filter(
        product=OuterRef('product'),
        sale__store=OuterRef('store'),
        sale__reservation_in_progress=True,
        sale__is_canceled=False
    ).values('product', 'sale__store').annotate(
        total=Sum('quantity')
    ).values('total')
    
    return queryset.annotate(
        reserved_stock=Coalesce(
            Subquery(reserved_transfers, output_field=DecimalField()), 0,
            output_field=DecimalField()
        ) + Coalesce(
            Subquery(reserved_sales, output_field=DecimalField()), 0,
            output_field=DecimalField()
        ),
        available_stock=F('stock') - F('reserved_stock')
    )

@method_decorator(get_store(), name="dispatch")
class StoreProductViewSet(viewsets.ModelViewSet):
    def get_serializer_class(self):
        q = self.request.GET.get("q", "")
        code = self.request.GET.get("code", "")
        only_stock = self.request.GET.get("only_stock", "") == "true"

        if only_stock:
            return StoreProductForStockSerializer
        if code:
            return StoreProductCodeSerializer
        if not q:
            return StoreProductBaseSerializer
        return StoreProductSerializer

    def get_queryset(self):
        request = self.request
        query_params = request.query_params

        q = query_params.get("q")
        code = query_params.get("code")
        brand_id = query_params.get("brand_id")
        department_id = query_params.get("department_id")
        all_stores = query_params.get("all_stores", "N")
        max_stock = query_params.get("max_stock")

        store = request.store
        tenant = request.user.get_tenant()
        requires_stock_verification = query_params.get("requires_stock_verification") == "true"

        # --- Búsqueda directa por código ---
        if code:
            filters = {"product__code": code, "product__brand__tenant": tenant}
            if all_stores == "N":
                filters["store"] = store
            if requires_stock_verification:
                filters["requires_stock_verification"] = True

            queryset = StoreProduct.objects.filter(**filters).select_related(
                "product", "product__brand", "product__department", "store"
            )
            
            # Agregar anotaciones de stock si es necesario
            if self.get_serializer_class() in (StoreProductSerializer, StoreProductCodeSerializer):
                queryset = annotate_stock_info(queryset)

            return queryset.order_by("product__brand__name", "product__name")

        # --- Búsqueda general ---
        storeproduct_filters = Q(product__brand__tenant=tenant)

        if q:
            storeproduct_filters &= (
                Q(product__name__icontains=q) | Q(product__brand__name__icontains=q)
            )
        if brand_id:
            storeproduct_filters &= Q(product__brand_id=brand_id)
        if department_id:
            storeproduct_filters &= Q(product__department_id=department_id)
        if all_stores != "Y":
            storeproduct_filters &= Q(store=store)
        if max_stock:
            storeproduct_filters &= Q(stock__lte=max_stock)
        if requires_stock_verification:
            storeproduct_filters &= Q(requires_stock_verification=True)

        queryset = StoreProduct.objects.filter(storeproduct_filters).select_related(
            "product", "product__brand", "product__department", "store", "store__tenant", "store__manager"
        ).order_by("product__brand__name", "product__name")

        if q:
            try:
                limit = int(query_params.get("limit", 200))
                if limit < 0:
                    limit = 200
            except (TypeError, ValueError):
                limit = 200
            queryset = queryset[:limit]
        
        # Agregar anotaciones de stock si es necesario
        if self.get_serializer_class() in (StoreProductSerializer, StoreProductCodeSerializer):
            queryset = annotate_stock_info(queryset)
        
        return queryset

    def perform_update(self, serializer):
        instance = (
            serializer.instance
        )  # Instancia del StoreProduct que se está actualizando
        original_stock = (
            instance.stock
        )  # Guardar el stock original antes de la actualización

        serializer.save()  # Guardar los cambios en el objeto

        updated_stock = instance.stock  # Obtener el stock actualizado

        if instance.requires_stock_verification:
            instance.requires_stock_verification = False
            instance.save(update_fields=['requires_stock_verification'])

        # Registrar un log si el stock cambia y no es igual al último registro
        if original_stock != updated_stock:
            last_log = StoreProductLog.objects.filter(store_product=instance).order_by("-created_at").first()
            if last_log is None or last_log.updated_stock != updated_stock:
                StoreProductLog.objects.create(
                    store_product=instance,
                    user=self.request.user,
                    previous_stock=original_stock,
                    updated_stock=updated_stock,
                    action=LogAction.AJUSTE,
                )


@method_decorator(get_store(), name="dispatch")
class TransferViewSet(viewsets.ModelViewSet):
    serializer_class = TransferSerializer

    def get_queryset(self):
        store = self.request.store
        queryset = Transfer.objects.select_related(
            "origin_store", "destination_store", "product", "product__brand", "distribution"
        ).order_by("-id")

        # Si NO es un GET a detalle (es decir, es listado)
        if self.action == "list":
            queryset = queryset.filter(
                Q(origin_store=store) | Q(destination_store=store),
                distribution=None,
            )
            
            status = self.request.query_params.get('status')
            if status == 'pending':
                queryset = queryset.filter(transfer_datetime__isnull=True)
            elif status == 'applied':
                today = datetime.now().date()
                queryset = queryset.filter(
                    transfer_datetime__date=today,
                    transfer_datetime__isnull=False
                )

        return queryset

    def perform_create(self, serializer):
        transfer = serializer.save()
        dest = transfer.destination_store
        notify_store(dest, dest.tenant_id, {
            'event': 'transfer_created',
            'message': f'Nuevo traspaso de {transfer.quantity}x {transfer.product.name} desde {transfer.origin_store.name}',
        })

@method_decorator(get_store(), name="dispatch")
class ProductViewSet(viewsets.ModelViewSet):
    serializer_class = ProductSerializer

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        brand_id = self.request.GET.get("brand_id")
        department_id = self.request.GET.get("department_id")
        max_stock = self.request.GET.get("max_stock")
        code = self.request.GET.get("code")
        q = self.request.GET.get("q")

        filters = Q(brand__tenant=tenant)

        if q:
            filters &= Q(name__icontains=q)

        if brand_id:
            filters &= Q(brand__id=brand_id)

        if department_id:
            filters &= Q(department__id=department_id)

        if code:
            filters &= Q(code__icontains=code)

        queryset = (
            Product.objects
            .filter(filters)
            .select_related("brand", "department")
            .annotate(total_stock=Coalesce(Sum("product_stores__stock"), 0, output_field=DecimalField()))
        )

        if max_stock:
            queryset = queryset.filter(total_stock__lte=max_stock)

        return queryset.order_by("brand__name", "name")

    def perform_create(self, serializer):
        # Validar initial_stock (opcional, entero > 0) antes de crear nada
        raw_initial_stock = self.request.data.get("initial_stock")
        initial_stock = None
        if raw_initial_stock not in (None, ""):
            try:
                initial_stock = int(raw_initial_stock)
            except (TypeError, ValueError):
                raise ValidationError({"initial_stock": "El stock inicial debe ser un número entero."})
            if initial_stock <= 0:
                raise ValidationError({"initial_stock": "El stock inicial debe ser mayor a cero."})

        with transaction.atomic():
            # Al crear el producto, el signal post_save genera un StoreProduct
            # (stock 0) en cada sucursal del tenant.
            product = serializer.save()

            if initial_stock is not None:
                store = getattr(self.request, "store", None)
                if store is None:
                    raise ValidationError({"error": "Sucursal no especificada para el stock inicial."})

                try:
                    store_product = (
                        StoreProduct.objects
                        .select_for_update()
                        .get(store=store, product=product)
                    )
                except StoreProduct.DoesNotExist:
                    raise ValidationError({"error": "La sucursal no pertenece al negocio del producto."})

                previous_stock = store_product.stock
                store_product.stock = previous_stock + initial_stock
                store_product.save()

                StoreProductLog.objects.create(
                    store_product=store_product,
                    user=self.request.user,
                    previous_stock=previous_stock,
                    updated_stock=store_product.stock,
                    action=LogAction.ENTRADA,
                    movement=LogMovement.MANUAL,
                )

    def perform_update(self, serializer):
        instance = serializer.instance
        tracked_fields = ['cost', 'unit_price', 'wholesale_price', 'min_wholesale_quantity']
        old_values = {f: str(getattr(instance, f)) if getattr(instance, f) is not None else None for f in tracked_fields}
        product = serializer.save()
        logs = []
        for f in tracked_fields:
            new_val = str(getattr(product, f)) if getattr(product, f) is not None else None
            if new_val != old_values[f]:
                logs.append(ProductPriceLog(
                    product=product, user=self.request.user,
                    field=f, previous_value=old_values[f], new_value=new_val,
                ))
        if logs:
            ProductPriceLog.objects.bulk_create(logs)


class UpdatePricesView(APIView):
    def post(self, request):
        tenant = request.user.get_tenant()
        product_ids = request.data.get("product_ids", [])
        if not product_ids:
            return Response({"error": "product_ids is required"}, status=status.HTTP_400_BAD_REQUEST)

        products = Product.objects.filter(id__in=product_ids, brand__tenant=tenant)
        if not products.exists():
            return Response({"error": "No products found"}, status=status.HTTP_404_NOT_FOUND)

        tracked_fields = ['cost', 'unit_price', 'wholesale_price', 'min_wholesale_quantity']
        update_data = {f: request.data.get(f) for f in tracked_fields if request.data.get(f) is not None}

        if not update_data:
            return Response({"error": "No fields to update"}, status=status.HTTP_400_BAD_REQUEST)

        def format_log_value(field, value):
            if value is None:
                return None
            if field == 'min_wholesale_quantity':
                return str(int(value))
            return f"{float(value):.2f}"

        logs = []
        with transaction.atomic():
            for product in products:
                for field, new_value in update_data.items():
                    old_value = getattr(product, field)
                    old_log = format_log_value(field, old_value)
                    new_log = format_log_value(field, new_value)
                    if old_log != new_log:
                        logs.append(ProductPriceLog(
                            product=product, user=request.user,
                            field=field, previous_value=old_log, new_value=new_log,
                        ))
                    setattr(product, field, new_value)
                product.save()
            if logs:
                ProductPriceLog.objects.bulk_create(logs)

        return Response({"updated": products.count()}, status=status.HTTP_200_OK)


@method_decorator(get_store(), name="dispatch")
class StoreViewSet(viewsets.ModelViewSet):

    def get_serializer_class(self):
        return StoreBaseSerializer

    def get_serializer(self, *args, **kwargs):
        return super().get_serializer(*args, **kwargs)

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        store = self.request.store
        store_type = self.request.GET.get("store_type", None)
        queryset = Store.objects.filter(tenant=tenant).select_related("tenant", "manager").annotate(
            workers_count=Count("workers")
        )

        if store_type:
            queryset = queryset.filter(store_type=store_type)

        if store:
            queryset = queryset.exclude(id=store.id)

        return queryset

    def perform_create(self, serializer):
        tenant = self.request.user.get_tenant()
        serializer.save(tenant=tenant)


@method_decorator(get_store(), name="dispatch")
class TransferConfirmView(APIView):
    @transaction.atomic  # Decorador para asegurar la atomicidad de todo el método
    def post(self, request):
        transfer_list = request.data.get("transfers")
        destination_store_id = request.data.get("destination_store")
        origin_store = self.request.store

        if not transfer_list or not destination_store_id:
            return Response(
                {"status": "Transfers and destination store are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        transfers_to_process = []
        logs = []  # Lista para almacenar los logs de StoreProductLog

        for transfer_item in transfer_list:
            product_id = transfer_item["product"]["id"]
            quantity = transfer_item["quantity"]

            transfer_filter = {
                "product": product_id,
                "quantity": quantity,
                "destination_store": destination_store_id,
                "origin_store": origin_store.id,
                "transfer_datetime": None,
            }

            transfer_record = Transfer.objects.filter(**transfer_filter).first()

            if not transfer_record:
                return Response(
                    {"status": "Transfer not found"}, status=status.HTTP_404_NOT_FOUND
                )

            transfers_to_process.append(
                {"transfer": transfer_record, "quantity": quantity}
            )

        for transfer_info in transfers_to_process:
            transfer = transfer_info["transfer"]

            # Update the transfer timestamp
            transfer.transfer_datetime = datetime.now()
            transfer.save()

            # Update the stock in the destination store
            destination_store = transfer.destination_store

            destination_stock_filter = {
                "product": transfer.product,
                "store": destination_store,
            }
            origin_stock_filter = {
                "product": transfer.product,
                "store": transfer.origin_store,
            }

            try:
                # Actualizar el stock en la tienda destino
                destination_store_product = StoreProduct.objects.select_for_update().get(
                    **destination_stock_filter
                )
                previous_dest_stock = destination_store_product.stock
                destination_store_product.stock += transfer_info["quantity"]
                destination_store_product.save()

                # Log para la tienda destino
                logs.append(
                    StoreProductLog(
                        store_product=destination_store_product,
                        user=request.user,
                        previous_stock=previous_dest_stock,
                        updated_stock=destination_store_product.stock,
                        action="E",  # Acción: Entrada
                        movement="TR",  # Movimiento: Transferencia recibida
                        store_related=origin_store,
                    )
                )

                # Actualizar el stock en la tienda origen
                origin_store_product = StoreProduct.objects.select_for_update().get(**origin_stock_filter)
                previous_origin_stock = origin_store_product.stock
                
                # Validar stock suficiente
                if previous_origin_stock < transfer_info["quantity"]:
                    return Response(
                        {
                            "status": f"Stock insuficiente en tienda origen para {transfer.product.name}. "
                                     f"Disponible: {previous_origin_stock}, Solicitado: {transfer_info['quantity']}"
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                
                origin_store_product.stock -= transfer_info["quantity"]
                origin_store_product.save()

                # Log para la tienda origen
                logs.append(
                    StoreProductLog(
                        store_product=origin_store_product,
                        user=request.user,
                        previous_stock=previous_origin_stock,
                        updated_stock=origin_store_product.stock,
                        action="S",  # Acción: Salida
                        movement="TR",  # Movimiento: Transferencia enviada
                        store_related=destination_store,
                    )
                )

            except StoreProduct.DoesNotExist:
                return Response(
                    {"status": "Product stock not found in one of the stores"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        # Guardar todos los logs en una sola operación
        StoreProductLog.objects.bulk_create(logs)

        notify_store(origin_store, origin_store.tenant_id, {
            'event': 'transfer_confirmed',
            'message': f'Traspaso confirmado hacia tienda destino',
        })

        return Response({"status": "Transfer confirmed"}, status=status.HTTP_200_OK)


#
@method_decorator(get_store(), name="dispatch")
class ConfirmDistributionView(APIView):
    @transaction.atomic
    def post(self, request):
        distribution_id = request.data.get("id")
        distribution = Distribution.objects.get(id=distribution_id)
        
        # Verificar si ya fue procesada
        if distribution.transfer_datetime:
            return Response(
                {"detail": "Esta distribución ya fue procesada anteriormente."},
                status=status.HTTP_409_CONFLICT
            )
        
        # Verificar duplicados recientes (misma distribución en menos de 2 segundos)
        recent = Distribution.objects.filter(
            id=distribution_id,
            created_at__gte=timezone.now() - timedelta(seconds=2)
        ).exists()
        
        if recent:
            return Response(
                {"detail": "Distribución duplicada detectada. Por favor espera un momento."},
                status=status.HTTP_409_CONFLICT
            )
        
        transfers = distribution.transfers.all()
        logs = []

        for transfer in transfers:
            destination_store_product = StoreProduct.objects.select_for_update().get(
                product=transfer.product, store=transfer.destination_store
            )
            previous_dest_stock = destination_store_product.stock
            destination_store_product.stock += transfer.quantity
            destination_store_product.save()

            # Log para la tienda destino
            logs.append(
                StoreProductLog(
                    store_product=destination_store_product,
                    user=request.user,
                    previous_stock=previous_dest_stock,
                    updated_stock=destination_store_product.stock,
                    action="E",  # Acción: Entrada
                    movement="DI",  # Movimiento: Distribución recibida
                    store_related=transfer.origin_store,
                )
            )

            # Obtener y actualizar el stock en la tienda origen
            origin_store_product = StoreProduct.objects.select_for_update().get(
                product=transfer.product, store=transfer.origin_store
            )
            previous_origin_stock = origin_store_product.stock
            
            # Validar y ajustar stock si es necesario
            if previous_origin_stock < transfer.quantity:
                origin_store_product.stock = transfer.quantity
                StoreProductLog.objects.create(
                    store_product=origin_store_product,
                    user=request.user,
                    previous_stock=previous_origin_stock,
                    updated_stock=transfer.quantity,
                    action="A",
                    movement="MA"
                )
                origin_store_product.save()
                previous_origin_stock = transfer.quantity

            origin_store_product.stock -= transfer.quantity
            origin_store_product.save()

            # Log para la tienda origen
            logs.append(
                StoreProductLog(
                    store_product=origin_store_product,
                    user=request.user,
                    previous_stock=previous_origin_stock,
                    updated_stock=origin_store_product.stock,
                    action="S",  # Acción: Salida
                    movement="DI",  # Movimiento: Distribución enviada
                    store_related=destination_store_product.store,
                )
            )
            transfer.transfer_datetime = datetime.now()
            transfer.save()

        distribution.transfer_datetime = datetime.now()
        distribution.save()

        # Guardar todos los logs en una sola operación
        StoreProductLog.objects.bulk_create(logs)

        notify_store(distribution.destination_store, distribution.origin_store.tenant_id, {
            'event': 'distribution_confirmed',
            'message': f'Distribución desde {distribution.origin_store.name} confirmada',
        })

        return Response({"status": "Distribution confirmed"}, status=status.HTTP_200_OK)


@method_decorator(get_store(), name="dispatch")
class BrandViewSet(viewsets.ModelViewSet):
    serializer_class = BrandSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['store'] = self.request.store
        context['audit'] = self.request.query_params.get("audit") == "true"
        return context

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        store = self.request.store
        audit = self.request.query_params.get("audit") == "true"
        
        if audit:
            filters = {
                "tenant": tenant,
                "products__product_stores__requires_stock_verification": True
            }
            if store:
                filters["products__product_stores__store"] = store
            queryset = Brand.objects.filter(**filters).distinct().order_by('name')
        else:
            queryset = Brand.objects.filter(tenant=tenant).order_by('name')
        
        if self.action == 'list':
            queryset = queryset.only('id', 'name', 'tenant_id')
        
        return queryset

    def perform_create(self, serializer):
        tenant = self.request.user.get_tenant()
        sale_instance = serializer.save(tenant=tenant)
        return sale_instance


@method_decorator(get_store(), name="dispatch")
class DepartmentViewSet(viewsets.ModelViewSet):
    serializer_class = DepartmentSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['store'] = self.request.store
        return context

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        store = self.request.store
        audit = self.request.query_params.get("audit", "") == "true"
        
        if audit:
            filters = {
                "tenant": tenant,
                "products__product_stores__requires_stock_verification": True
            }
            if store:
                filters["products__product_stores__store"] = store
            queryset = Department.objects.filter(**filters).distinct().order_by('name')
        else:
            queryset = Department.objects.filter(tenant=tenant).order_by('name')
        
        if self.action == 'list':
            queryset = queryset.only('id', 'name', 'tenant_id')
        
        return queryset

    def perform_create(self, serializer):
        tenant = self.request.user.get_tenant()
        sale_instance = serializer.save(tenant=tenant)
        return sale_instance


@method_decorator(get_store(), name="dispatch")
class ProductAddView(APIView):
    @transaction.atomic
    def post(self, request):
        store_products_data = request.data.get("store_products", [])
        user = request.user

        for store_product_data in store_products_data:
            store_product = StoreProduct.objects.select_for_update().get(id=store_product_data["id"])
            previous_stock = store_product.stock
            updated_stock = store_product.stock + store_product_data["quantity"]
            store_product.stock = updated_stock
            store_product.save()  # Guardamos el producto actualizado

            # Guardamos el log individualmente
            log = StoreProductLog(
                store_product=store_product,
                user=user,
                previous_stock=previous_stock,
                updated_stock=updated_stock,
                action="E",  # Acción: Entrada
            )
            log.save()

        return Response(
            {"status": "success", "message": "Productos agregados correctamente"}
        )


# @method_decorator(get_store(), name="dispatch")
class StoreInvestmentView(APIView):
    def get(self, request, pk):
        from django.shortcuts import get_object_or_404
        
        user = request.user
        tenant = user.get_tenant()
        store = get_object_or_404(Store, id=pk, tenant=tenant)
        
        return Response(
            store.get_investment(),
            status=status.HTTP_200_OK,
        )


class ResetStoreStockView(APIView):
    def post(self, request, pk):
        from django.shortcuts import get_object_or_404
        
        user = request.user
        tenant = user.get_tenant()
        store = get_object_or_404(Store, id=pk, tenant=tenant)
        
        with transaction.atomic():
            store_products = list(store.store_products.exclude(stock=0).select_for_update())
            logs = [
                StoreProductLog(
                    store_product=sp,
                    user=user,
                    previous_stock=sp.stock,
                    updated_stock=0,
                    action=LogAction.AJUSTE,
                    movement=LogMovement.MANUAL,
                )
                for sp in store_products
            ]
            store.store_products.filter(id__in=[sp.id for sp in store_products]).update(stock=0)
            StoreProductLog.objects.bulk_create(logs)

        return Response(status=status.HTTP_200_OK)


def _load_product_rows(request, tenant):
    """
    Lee la plantilla subida en `request`, aplica las correcciones del usuario y la valida.

    Returns:
        (rows, import_stock): filas con `status` y si se importa el inventario
    Raises:
        ValueError: Con el motivo en español si el archivo o las correcciones no son válidos
    """
    file_obj = request.FILES.get("file")
    if not file_obj:
        raise ValueError("No se envió el archivo")
    validate_excel_file(file_obj)

    # El inventario solo se carga con una sola sucursal (igual que can-include-quantity)
    import_stock = (
        "Y"
        if request.data.get("import_stock") == "Y" and Store.objects.filter(tenant=tenant).count() == 1
        else "N"
    )
    rows = apply_template_edits(
        read_template_rows(file_obj, import_stock),
        parse_template_edits(request.data.get("edits")),
        parse_removed_rows(request.data.get("removed_rows")),
    )
    lookups = {
        "existing_codes": _existing_product_codes(tenant, [row["code"] for row in rows if row["code"]]),
        "brands": set(Brand.objects.filter(tenant=tenant).values_list("name", flat=True)),
        "departments": set(Department.objects.filter(tenant=tenant).values_list("name", flat=True)),
    }
    options = {
        "create_brands": request.data.get("create_brands"),
        "create_departments": request.data.get("create_departments"),
        "departments_mandatory": request.data.get("departments_mandatory"),
        "import_stock": import_stock,
    }
    return validate_product_rows(rows, lookups, options), import_stock


@method_decorator(get_store(), name="dispatch")
class ProductImportValidationView(APIView):
    """Valida la plantilla de productos fila por fila (con las correcciones del usuario)"""

    def post(self, request):
        tenant = request.user.get_tenant()
        try:
            rows, _ = _load_product_rows(request, tenant)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serialize_rows(rows), status=status.HTTP_200_OK)


class ProductImport(APIView):
    """Importa la plantilla de productos, aplicando las correcciones y omitiendo `excluded_codes`"""

    def post(self, request):
        tenant = request.user.get_tenant()
        try:
            rows, import_stock = _load_product_rows(request, tenant)
            excluded_codes = parse_excluded_codes(request.data.get("excluded_codes"))
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        if any(row["status"] != SUCCESS_STATUS for row in rows):
            return Response(
                {"error": "El archivo tiene errores"}, status=status.HTTP_400_BAD_REQUEST
            )
        rows = [row for row in rows if row["code"] not in excluded_codes]
        if not rows:
            return Response(
                {"error": "No hay productos para importar"}, status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            brands = {}
            departments = {}
            store = Store.objects.get(tenant=tenant) if import_stock == "Y" else None

            logs = []
            for row in rows:
                if row["brand"] not in brands:
                    brands[row["brand"]], _ = Brand.objects.get_or_create(name=row["brand"], tenant=tenant)
                if row["department"] and row["department"] not in departments:
                    departments[row["department"]], _ = Department.objects.get_or_create(
                        name=row["department"], tenant=tenant
                    )

                product = Product.objects.create(
                    brand=brands[row["brand"]],
                    department=departments.get(row["department"]),
                    code=row["code"],
                    name=row["name"][:MAX_NAME_LENGTH],
                    cost=to_decimal(row["cost"]),
                    unit_price=to_decimal(row["unit_price"]),
                    wholesale_price=to_decimal(row["wholesale_price"]) if row["wholesale_price"] is not None else None,
                    min_wholesale_quantity=int(row["min_wholesale_quantity"]) if row["min_wholesale_quantity"] is not None else None,
                    wholesale_price_on_client_discount=row["wholesale_price_on_client_discount"],
                    unit=parse_unit(row["unit"]),
                )

                # Una cantidad en 0 o vacía deja el stock como está
                if store and row["quantity"]:
                    store_product = StoreProduct.objects.get(store=store, product=product)
                    store_product.stock = to_decimal(row["quantity"])
                    store_product.save()
                    logs.append(
                        StoreProductLog(
                            store_product=store_product,
                            user=request.user,
                            previous_stock=0,
                            updated_stock=store_product.stock,
                            action=LogAction.AJUSTE,
                            movement=LogMovement.IMPORTACION,
                        )
                    )
            StoreProductLog.objects.bulk_create(logs)

        return Response({}, status=status.HTTP_200_OK)


EXISTING_CODES_CHUNK = 500


def _existing_product_codes(tenant, codes):
    """Códigos que ya existen en el catálogo del tenant (por bloques, por el límite de variables de SQL)"""
    existing = set()
    for start in range(0, len(codes), EXISTING_CODES_CHUNK):
        chunk = codes[start:start + EXISTING_CODES_CHUNK]
        existing.update(
            Product.objects.filter(brand__tenant=tenant, code__in=chunk).values_list("code", flat=True)
        )
    return existing


def _load_eleventa_rows(request, tenant):
    """
    Lee y valida el reporte subido en `request`.

    Returns:
        (rows, brand, import_stock): filas con `status`, marca y si se importa el inventario
    Raises:
        ValueError: Con el motivo en español si el archivo o la marca no son válidos
    """
    file_obj = request.FILES.get("file")
    if not file_obj:
        raise ValueError("No se envió el archivo")
    validate_excel_file(file_obj)

    brand = (request.data.get("brand") or "").strip()
    if not brand:
        raise ValueError("La marca es obligatoria")
    if len(brand) > MAX_BRAND_LENGTH:
        raise ValueError(f"La marca no puede pasar de {MAX_BRAND_LENGTH} caracteres")

    _, min_wholesale_quantity = parse_wholesale_options(
        request.data.get("wholesale_mode"), request.data.get("min_wholesale_quantity")
    )

    edited_rows = apply_edits(
        parse_eleventa_file(file_obj),
        parse_edits(request.data.get("edits")),
        parse_removed_rows(request.data.get("removed_rows")),
    )
    rows = validate_eleventa_rows(apply_wholesale_options(edited_rows, min_wholesale_quantity))
    valid_codes = [row["code"] for row in rows if row["status"] == SUCCESS_STATUS]
    existing = _existing_product_codes(tenant, valid_codes)
    rows = [
        {**row, "status": "Código existente en el sistema"} if row["code"] in existing else row
        for row in rows
    ]

    # El inventario solo se carga con una sola sucursal (igual que can-include-quantity)
    import_stock = (
        request.data.get("import_stock") == "Y" and Store.objects.filter(tenant=tenant).count() == 1
    )
    return rows, brand, import_stock


class EleventaImportValidationView(APIView):
    """Valida un reporte de inventario de otro sistema (Eleventa) fila por fila"""

    def post(self, request):
        tenant = request.user.get_tenant()
        try:
            rows, _, _ = _load_eleventa_rows(request, tenant)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serialize_rows(rows), status=status.HTTP_200_OK)


class EleventaImportView(APIView):
    """Importa un reporte de inventario de otro sistema (Eleventa), omitiendo `excluded_codes`"""

    def post(self, request):
        tenant = request.user.get_tenant()
        try:
            rows, brand_name, import_stock = _load_eleventa_rows(request, tenant)
            excluded_codes = parse_excluded_codes(request.data.get("excluded_codes"))
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        if any(row["status"] != SUCCESS_STATUS for row in rows):
            return Response(
                {"error": "El archivo tiene errores"}, status=status.HTTP_400_BAD_REQUEST
            )
        rows = [row for row in rows if row["code"] not in excluded_codes]
        if not rows:
            return Response(
                {"error": "No hay productos para importar"}, status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            brand, _ = Brand.objects.get_or_create(name=brand_name, tenant=tenant)
            departments = {
                name: Department.objects.get_or_create(name=name, tenant=tenant)[0]
                for name in sorted({row["department"] for row in rows if row["department"]})
            }
            store = Store.objects.get(tenant=tenant) if import_stock else None

            logs = []
            for row in rows:
                product = Product.objects.create(
                    brand=brand,
                    department=departments.get(row["department"]),
                    code=row["code"],
                    name=row["name"][:MAX_NAME_LENGTH],
                    cost=to_decimal(row["cost"]),
                    unit_price=to_decimal(row["unit_price"]),
                    wholesale_price=to_decimal(row["wholesale_price"]) if row["wholesale_price"] else None,
                    min_wholesale_quantity=row["min_wholesale_quantity"],
                    unit=Unit.PIEZA,
                )
                if store and row["quantity"]:
                    store_product = StoreProduct.objects.get(store=store, product=product)
                    store_product.stock = to_decimal(row["quantity"])
                    store_product.save()
                    logs.append(
                        StoreProductLog(
                            store_product=store_product,
                            user=request.user,
                            previous_stock=0,
                            updated_stock=store_product.stock,
                            action=LogAction.AJUSTE,
                            movement=LogMovement.IMPORTACION,
                        )
                    )
            StoreProductLog.objects.bulk_create(logs)

        return Response({}, status=status.HTTP_200_OK)


class ProductReassignView(APIView):
    def post(self, request):
        reassign_type = request.data.get("reassign_type")
        origin_id = request.data.get("origin_id")
        destination_id = request.data.get("destination_id")
        delete_origin = request.data.get("delete_origin") == "true"

        filter = {reassign_type: origin_id}
        update_data = {reassign_type: destination_id}
        Product.objects.filter(**filter).update(**update_data)

        if delete_origin:
            if reassign_type == "brand":
                origin = Brand.objects.get(id=origin_id)
            else:
                origin = Department.objects.get(id=origin_id)
            origin.delete()

        return Response({}, status=status.HTTP_200_OK)


class ProductUpperCodeView(APIView):
    def post(self, request):
        tenant = self.request.user.get_tenant()
        products = Product.objects.filter(brand__tenant=tenant).filter(
            Q(code__regex=r"[a-z]") | Q(code__contains="'")
        )
        products_to_update = []
        for product in products:
            product.code = product.code.upper().replace("'", "-")
            products_to_update.append(product)

        Product.objects.bulk_update(products_to_update, ["code"])

        return Response({"productos": len(products)}, status=status.HTTP_200_OK)


@method_decorator(get_store(), name="dispatch")
class CashFlowViewSet(viewsets.ModelViewSet):
    def get_serializer_class(self):
        if self.request.method in ("POST", "PATCH", "PUT"):
            return CashFlowCreateSerializer
        return CashFlowSerializer

    def get_queryset(self):
        store = self.request.store
        queryset = CashFlow.objects.filter(store=store)

        if self.action == "list":
            start_date = self.request.GET.get("start_date")
            end_date = self.request.GET.get("end_date")
            if start_date and end_date:
                queryset = queryset.filter(created_at__date__range=(start_date, end_date))

        return queryset.order_by("id")

    @action(detail=False, methods=["get"])
    def choices(self, request):
        choices = [
            {"value": key, "label": label}
            for key, label in CashFlow.TRANSACTION_TYPES_CHOICES
        ]
        return Response(choices)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Solo el sistema crea devoluciones: el corte de caja las identifica por su concepto
        if serializer.validated_data.get("concept", "").startswith("Devolución"):
            raise ValidationError(
                {"error": "Los movimientos de devolución los crea el sistema."}
            )
        instance = serializer.save(store=request.store, user=request.user)
        response_serializer = CashFlowSerializer(instance)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    def _reject_if_refund(self):
        # El corte de caja identifica las devoluciones por su concepto
        if self.get_object().concept.startswith("Devolución"):
            raise ValidationError(
                {"detail": "Los movimientos de devolución no se pueden modificar."}
            )

    def update(self, request, *args, **kwargs):
        self._reject_if_refund()
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._reject_if_refund()
        return super().destroy(request, *args, **kwargs)


class ProductDeleteView(APIView):
    @transaction.atomic
    def post(self, request):
        ids = request.data
        Product.objects.filter(id__in=ids).delete()
        return Response(
            {"status": "success", "message": "Productos borrados correctamente"}
        )


class BrandDeleteView(APIView):
    @transaction.atomic
    def post(self, request):
        ids = request.data
        Brand.objects.filter(id__in=ids).delete()
        return Response(
            {"status": "success", "message": "Marcas borrados correctamente"}
        )


class DepartmentDeleteView(APIView):
    @transaction.atomic
    def post(self, request):
        ids = request.data
        Department.objects.filter(id__in=ids).delete()
        return Response(
            {"status": "success", "message": "Marcas borrados correctamente"}
        )


class WorkerExistsView(APIView):
    """
    Verifica si un username ya está en uso por cualquier usuario del sistema.

    El username es único global, por lo que la búsqueda NO se limita al negocio
    del usuario logueado: validar solo contra los vendedores del tenant daría
    falsos "disponible" cuando el username ya existe en otro negocio.

    Comparación sin distinguir mayúsculas (el frontend genera el usuario en
    minúsculas). Solo accesible para propietarios y administradores; los
    vendedores quedan bloqueados para evitar enumeración de usuarios.
    """

    def get(self, request):
        if request.user.get_role() not in ("owner", "manager"):
            return Response(
                {"error": "No tienes permisos para acceder a este recurso."},
                status=403,
            )
        username = request.query_params.get("username", "").strip()
        if not username:
            return Response({"error": "username is required"}, status=400)
        exists = User.objects.filter(username__iexact=username).exists()
        return Response({"exists": exists})


@method_decorator(get_store(), name="dispatch")
class StoreWorkerViewSet(viewsets.ModelViewSet):
    def get_serializer_class(self):
        return StoreWorkerSerializer

    def get_serializer(self, *args, **kwargs):
        kwargs.setdefault("context", {}).update(
            {"start_date": self.request.GET.get("start_date", None)}
        )
        kwargs.setdefault("context", {}).update(
            {"end_date": self.request.GET.get("end_date", None)}
        )
        return super().get_serializer(*args, **kwargs)

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        return StoreWorker.objects.filter(store__tenant=tenant)

    def create(self, request, *args, **kwargs):
        worker_data = request.data.get("worker", {})
        worker = User.objects.create(**worker_data)
        worker.set_password(worker_data.get("username", ""))
        worker.save()

        store = Store.objects.get(id=request.data["store_id"])
        store_worker = StoreWorker.objects.create(
            worker=worker,
            store=store,
            role=request.data.get("role", "V"),
        )

        serializer = self.get_serializer(store_worker)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        """Actualizar datos del trabajador (nombre, email, etc)."""
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        
        # Actualizar datos del usuario (worker) si vienen en la request
        worker_data = request.data.get("worker", {})
        if worker_data:
            for attr, value in worker_data.items():
                if attr != "password":  # No permitir cambiar contraseña por aquí
                    setattr(instance.worker, attr, value)
            instance.worker.save()
        
        # Actualizar otros campos de StoreWorker (rol, etc)
        data = request.data.copy()
        data.pop("worker", None)  # Quitar worker del payload para evitar conflictos
        
        serializer = self.get_serializer(instance, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        
        return Response(serializer.data)


@method_decorator(get_store(), name="dispatch")
class StoreProductImportValidationView(APIView):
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

            codes = []

            for _, row in df.iterrows():
                row_data = row.to_dict()
                row_data["status"] = "Exitoso"

                code = row["code"]
                try:

                    product = Product.objects.get(code=code, brand__tenant=tenant)
                    StoreProduct.objects.get(product=product, store=store)
                except Product.DoesNotExist:
                    row_data["status"] = "Código no encontrado"
                    validation_results.append(row_data)
                    continue
                except StoreProduct.DoesNotExist:
                    row_data["status"] = "Producto encontrado pero no existe en la tienda"
                    validation_results.append(row_data)
                    continue

                if code in codes:
                    row_data["status"] = "Codigo repetido en el archivo"
                else:
                    codes.append(code)

                validation_results.append(row_data)

            return Response(validation_results, status=status.HTTP_200_OK)

        except ValueError as e:
            print(e)
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            print(e)
            return Response(
                {"error": f"Unexpected error: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


@method_decorator(get_store(), name="dispatch")
class ImportStoreProductView(APIView):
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
        action = request.data.get("action")

        if action not in ["A", "E"]:
            raise ValueError("ERROR EN ACTION")

        try:
            df = pd.read_excel(file_obj, nrows=MAX_ROWS)
            
            if len(df) > MAX_ROWS:
                return Response(
                    {"error": f"Demasiadas filas. Máximo: {MAX_ROWS}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            validate_store_product_columns(df)
            df = rename_store_product_columns(df)

            logs = []  # Lista para almacenar registros de StoreProductLog

            for _, row in df.iterrows():
                code = row["code"]
                quantity = row["quantity"]

                # Obtener el producto y la relación StoreProduct
                product = Product.objects.get(code=code, brand__tenant=tenant)
                store_product = StoreProduct.objects.select_for_update().get(product=product, store=store)

                previous_stock = store_product.stock
                updated_stock = previous_stock + quantity if action == "E" else quantity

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
                        action=action,
                        movement="IM",  # Movimiento: Venta
                    )
                )

            # Guardar los logs en la base de datos
            StoreProductLog.objects.bulk_create(logs)

            return Response({}, status=status.HTTP_200_OK)

        except ValueError as e:
            print(e)
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            print(e)
            return Response(
                {"error": f"Unexpected error: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class StoreProductCanIncludeQuantityView(APIView):
    def get(self, request):
        tenant = self.request.user.get_tenant()
        store_count = Store.objects.filter(tenant=tenant).count()
        if store_count == 1:
            return Response(True, status=status.HTTP_200_OK)
        return Response(False, status=status.HTTP_200_OK)


@method_decorator(get_store(), name="dispatch")
class StockInOtherStores(APIView):
    def get(self, request):
        user = request.user
        tenant = user.get_tenant()
        store_product_id = request.GET.get("store-product", "")

        store_product = StoreProduct.objects.select_related("store", "product").get(
            id=store_product_id, store__tenant=tenant
        )
        product = store_product.product

        store_type_filter = (
            {} if tenant.displays_stock_in_storages else {"store__store_type": "T"}
        )

        sps = (
            StoreProduct.objects.filter(product=product, **store_type_filter)
            .exclude(id=store_product.id)
            .select_related("store")
            .order_by("-store__store_type", "store__name")
        )
        
        # Agregar anotaciones de stock
        sps = annotate_stock_info(sps)

        stock_data = [
            {
                "store_id": sp.store.id,
                "store_name": sp.store.get_full_name(),
                "available_stock": sp.available_stock,
            }
            for sp in sps
        ]

        return Response(stock_data, status=status.HTTP_200_OK)


def ping(request):
    return JsonResponse({"status": "alive"})


@method_decorator(get_store(), name="dispatch")
class PendingMovementsView(APIView):
    def get(self, request):
        tenant = request.user.get_tenant()

        if request.store:
            stores = Store.objects.filter(tenant=tenant, id=request.store.id)
        else:
            stores = Store.objects.filter(tenant=tenant)

        pending_transfers = Transfer.objects.filter(
            Q(origin_store__in=stores) | Q(destination_store__in=stores),
            transfer_datetime__isnull=True, distribution__isnull=True
        ).select_related('origin_store', 'destination_store')

        pending_distributions = Distribution.objects.filter(
            Q(origin_store__in=stores) | Q(destination_store__in=stores),
            transfer_datetime__isnull=True
        ).select_related('origin_store', 'destination_store')

        grouped = {}

        for t in pending_transfers:
            key = (t.origin_store.name, t.destination_store.name)
            grouped.setdefault(key, {"transfers": 0, "distributions": 0})
            grouped[key]["transfers"] += 1

        for d in pending_distributions:
            key = (d.origin_store.name, d.destination_store.name)
            grouped.setdefault(key, {"transfers": 0, "distributions": 0})
            grouped[key]["distributions"] += 1

        notifications = []
        for (origin, dest), counts in grouped.items():
            messages = []
            if counts["distributions"]:
                messages.append(f"{counts['distributions']} distribución(es)")
            if counts["transfers"]:
                messages.append(f"{counts['transfers']} traspaso(s)")
            notifications.append({"title": f"{origin} → {dest}", "messages": messages})

        # Solicitudes de ajuste de stock en el último minuto
        one_minute_ago = timezone.now() - timedelta(minutes=1)
        recent_requests = StockUpdateRequest.objects.filter(
            store_product__store__in=stores, applied=False,
            created_at__gte=one_minute_ago,
        ).select_related('store_product__store', 'store_product__product', 'requested_by')

        for req in recent_requests:
            notifications.append({
                "title": req.store_product.store.name,
                "messages": [f"Solicitud de ajuste: {req.store_product.product.name} ({req.requested_by.first_name})"],
            })

        return Response(notifications)


@method_decorator(get_store(), name="dispatch")
class DistributionViewSet(viewsets.ModelViewSet):
    serializer_class = DistributionSerializer

    def get_queryset(self):
        store = self.request.store

        return Distribution.objects.filter(
            Q(origin_store=store) | Q(destination_store=store), transfer_datetime=None
        ).select_related("origin_store", "destination_store").prefetch_related(
            "transfers__product__brand"
        ).order_by("-id")

    def perform_create(self, serializer):
        origin_store = self.request.store
        distribution_instance = serializer.save(origin_store=origin_store)

        products = self.request.data.get("products")
        destination_store_id = self.request.data.get("destination_store")

        if not products or not destination_store_id:
            return Response(
                {"status": "Missing required data"}, status=status.HTTP_400_BAD_REQUEST
            )

        #        destination_store = Store.objects.get(id=destination_store_id)
        for product_data in products:
            product_id = product_data["product"]["id"]
            quantity = product_data.get("quantity")
            if not product_id or quantity is None or quantity <= 0:
                return Response(
                    {"status": "Id o cantidad invalida"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                data_transfer = {
                    "distribution": distribution_instance,
                    "origin_store": origin_store,
                    "destination_store_id": destination_store_id,
                    "product_id": product_id,
                    "quantity": quantity,
                }
                Transfer.objects.create(**data_transfer)

            except StoreProduct.DoesNotExist:
                return Response(
                    {"status": "Product stock not found in one of the stores"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        dest = distribution_instance.destination_store
        notify_store(dest, dest.tenant_id, {
            'event': 'distribution_created',
            'message': f'Nueva distribución desde {origin_store.name}',
        })

        return distribution_instance


class StockUpdateRequestViewSet(viewsets.ModelViewSet):
    serializer_class = StockUpdateRequestSerializer
    http_method_names = ['get', 'post', 'delete']

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        return (
            StockUpdateRequest.objects
            .filter(store_product__store__tenant=tenant, applied=False)
            .select_related('requested_by', 'store_product__product__brand', 'store_product__store')
            .order_by('-created_at')
        )

    def perform_create(self, serializer):
        sp = serializer.validated_data['store_product']
        if StockUpdateRequest.objects.filter(store_product=sp, applied=False).exists():
            raise ValidationError({"error": "Ya hay una solicitud en proceso para este producto-tienda"})
        instance = serializer.save(requested_by=self.request.user)
        store = sp.store
        notify_store(store, store.tenant_id, {
            'event': 'stock_request_created',
            'message': f'Solicitud de ajuste de stock para {sp.product.name} en {store.name}',
        })

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        adj = self.get_object()
        if adj.applied:
            return Response({"error": "Ya fue aplicada"}, status=status.HTTP_400_BAD_REQUEST)

        sp = adj.store_product
        previous_stock = sp.stock
        sp.requires_stock_verification = False
        if previous_stock != adj.requested_stock:
            sp.stock = adj.requested_stock
            sp.save()
            StoreProductLog.objects.create(
                store_product=sp, user=request.user,
                previous_stock=previous_stock, updated_stock=adj.requested_stock,
                action=LogAction.AJUSTE, movement=LogMovement.MANUAL,
            )
        else:
            sp.save()
        adj.applied = True
        adj.save()
        store = sp.store
        notify_store(store, store.tenant_id, {
            'event': 'stock_request_approved',
            'message': f'Ajuste de stock aprobado para {sp.product.name} en {store.name}',
        })
        return Response(StockUpdateRequestSerializer(adj).data)


class StockVerificationDashboardView(APIView):
    def get(self, request):
        from .tasks import get_stock_verification_dashboard
        tenant = request.user.get_tenant()
        store_ids = list(Store.objects.filter(tenant=tenant).values_list("id", flat=True))
        task = get_stock_verification_dashboard.delay(store_ids)
        return Response({"task": task.id})


class PendingTransfersDashboardView(APIView):
    def get(self, request):
        from .tasks import get_pending_transfers_dashboard
        tenant = request.user.get_tenant()
        store_ids = list(Store.objects.filter(tenant=tenant, store_type='T').values_list("id", flat=True))
        task = get_pending_transfers_dashboard.delay(store_ids)
        return Response({"task": task.id})


@method_decorator(get_store(), name="dispatch")
class ProductConversionViewSet(viewsets.ModelViewSet):
    serializer_class = ProductConversionSerializer

    def get_queryset(self):
        tenant = self.request.user.get_tenant()
        return ProductConversion.objects.filter(
            source_product__brand__tenant=tenant
        )

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def apply(self, request, pk=None):
        conversion = self.get_object()
        store = request.store

        if not store:
            raise ValidationError("Se requiere el header store-id.")

        source_sp = StoreProduct.objects.select_for_update().get(
            product=conversion.source_product, store=store
        )
        target_sp = StoreProduct.objects.select_for_update().get(
            product=conversion.target_product, store=store
        )

        total_to_add = int(conversion.factor)

        if source_sp.stock < 1:
            raise ValidationError(
                f"Stock insuficiente. Disponible: {source_sp.stock}, solicitado: 1"
            )

        previous_source_stock = source_sp.stock
        previous_target_stock = target_sp.stock

        source_sp.stock -= 1
        source_sp.save()

        target_sp.stock += total_to_add
        target_sp.save()

        StoreProductLog.objects.bulk_create([
            StoreProductLog(
                store_product=source_sp,
                user=request.user,
                previous_stock=previous_source_stock,
                updated_stock=source_sp.stock,
                action="S",
                movement="CO",
            ),
            StoreProductLog(
                store_product=target_sp,
                user=request.user,
                previous_stock=previous_target_stock,
                updated_stock=target_sp.stock,
                action="E",
                movement="CO",
            ),
        ])

        return Response({
            "status": "Conversión aplicada",
        })

    def perform_create(self, serializer):
        tenant = self.request.user.get_tenant()
        source = serializer.validated_data['source_product']
        target = serializer.validated_data['target_product']

        if source.brand.tenant != tenant or target.brand.tenant != tenant:
            raise ValidationError("Los productos deben pertenecer a tu negocio.")

        serializer.save()



class UnitListView(APIView):
    def get(self, request):
        from core.constants import Unit
        choices = [{"value": value, "label": label} for value, label in Unit.choices]
        return Response(choices)
