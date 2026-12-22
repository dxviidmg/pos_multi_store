from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Sum

from tenants.models import CreatedAtModel, Tenant
from core.constants import FRACTION_UNITS, Unit

class Base(models.Model):
    name = models.CharField(max_length=30)

    class Meta:
        abstract = True
        ordering = ["name"]

    def __str__(self):
        return str(self.name)


class Brand(Base):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "name"]),
        ]

    def count_products(self):
        return self.products.count()

class Department(Base):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "name"]),
        ]

    def count_products(self):
        return self.products.count()
    
class Store(Base):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    STORE_TYPE_CHOICES = (("A", "Almacen"), ("T", "Tienda"))
    store_type = models.CharField(max_length=1, choices=STORE_TYPE_CHOICES)
    manager = models.OneToOneField(User, on_delete=models.CASCADE)
    address = models.CharField(max_length=30, null=True, blank=True)
    phone_number = models.CharField(max_length=10, null=True, blank=True)

    def get_full_name(self):
        return "{} ({})".format(self.name, self.get_store_type_display(), )

    def __str__(self):
        return self.get_full_name()

    def save(self, *args, **kwargs):
        if not self.pk:  # Solo para nuevos objetos
            username = f"{self.tenant.short_name}.{self.get_store_type_display().lower()}.{self.name.replace(' ', '_').lower()}"
            first_name = username.replace(".", " ").title()

            # Crear o recuperar al usuario propietario
            self.manager, _ = User.objects.get_or_create(
                username=username,
                defaults={
                    "first_name": first_name,
                    "password": make_password(username),
                },
            )

        super().save(*args, **kwargs)

    def get_store_printer(self):
        store_printer = self.printer.filter(store=self).first()

        if store_printer:
            return store_printer.id
        return False

    def get_investment(self):
        from django.db.models import F, DecimalField
        from django.db.models.functions import Coalesce
        
        result = self.store_products.filter(stock__gt=0).aggregate(
            total=Coalesce(
                Sum(F('stock') * F('product__cost'), output_field=DecimalField()),
                0,
                output_field=DecimalField()
            )
        )
        return result['total']

    def count_products(self):
        return self.store_products.all().count()

    def count_workers(self):
        return self.workers.all().count()

    def count_pending_distributions(self):
        return Distribution.objects.filter(
            Q(origin_store=self) | Q(destination_store=self), transfer_datetime=None
        ).count()
    
    def count_pending_transfers(self):
        return Transfer.objects.filter(
            Q(origin_store=self) | Q(destination_store=self), transfer_datetime=None, distribution=None
        ).count()

class Product(Base):
    def path(self, filename):
        return "{0}/products/{1}".format(
            self.brand.tenant.short_name,
            filename,
        )

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="products", db_index=True)
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="products", null=True, blank=True, db_index=True)
    code = models.CharField(max_length=50, db_index=True)
    name = models.CharField(max_length=100, db_index=True)
    cost = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    wholesale_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    min_wholesale_quantity = models.IntegerField(null=True, blank=True)
    wholesale_price_on_client_discount = models.BooleanField(default=False)
    image = models.ImageField(upload_to=path, null=True, blank=True)
    unit = models.CharField(max_length=2, choices=Unit.choices, default=Unit.PIEZA)

    @property
    def sells_by_fraction(self):
        return self.unit in FRACTION_UNITS

    def clean(self):
        if (
            Product.objects.filter(code=self.code, brand__tenant=self.brand.tenant)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError({"code": "product with this code already exists."})

    def get_description(self):
        return "{} {}".format(self.brand.name, self.name).strip()

    def apply_wholesale(self):
        return (
            self.wholesale_price is not None and self.min_wholesale_quantity is not None
        )

    def get_stock(self):
        return (
            self.product_stores.aggregate(total_stock=Sum("stock"))["total_stock"] or 0
        )

    class Meta:
        indexes = [
            models.Index(fields=["code", "brand"]),
            models.Index(fields=["brand", "name"]),
            models.Index(fields=["brand", "department"]),
        ]

class StoreProduct(models.Model):
    store = models.ForeignKey(
        Store, on_delete=models.CASCADE, related_name="store_products"
    )
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="product_stores"
    )
    stock = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    requires_stock_verification = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["store", "product"]),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(stock__gte=0),
                name='stock_non_negative'
            )
        ]
        
    def __str__(self):
        return self.product.__str__() + " " + self.store.__str__()
    
    def clean(self):
        if self.stock < 0:
            raise ValidationError({'stock': 'El stock no puede ser negativo'})
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def calculate_reserved_stock(self):
        transfers = self.store.transfers_from.filter(
            product=self.product, transfer_datetime=None
        )
        stock_reserved_in_transfers = sum(transfer.quantity for transfer in transfers)
        stock_reserved_in_reservations = (
            self.store.sales
            .filter(reservation_in_progress=True, is_canceled=False, products_sale__product=self.product)
            .aggregate(total_quantity=Sum('products_sale__quantity'))['total_quantity'] or 0
        )

        return stock_reserved_in_transfers + stock_reserved_in_reservations

    def calculate_available_stock(self):
        return self.stock - self.calculate_reserved_stock()

class Distribution(CreatedAtModel):
    origin_store = models.ForeignKey(
        Store, related_name="distributions_from", on_delete=models.CASCADE
    )
    destination_store = models.ForeignKey(
        Store, related_name="distributions_to", on_delete=models.CASCADE
    )
    transfer_datetime = models.DateTimeField(null=True, blank=True)


    def __str__(self):
        return f"Distribución de {self.origin_store.get_full_name()} a {self.destination_store.get_full_name()}"

class Transfer(CreatedAtModel):
    distribution = models.ForeignKey(
        Distribution, related_name="transfers", on_delete=models.CASCADE, null=True, blank=True
    )
    origin_store = models.ForeignKey(
        Store, related_name="transfers_from", on_delete=models.CASCADE
    )
    destination_store = models.ForeignKey(
        Store, related_name="transfers_to", on_delete=models.CASCADE
    )
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    transfer_datetime = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['origin_store', 'transfer_datetime']),
            models.Index(fields=['destination_store', 'transfer_datetime']),
            models.Index(fields=['product', 'origin_store', 'transfer_datetime']),
        ]

    def __str__(self):
        return f"Transferencia de {self.quantity}x{self.product.name} de {self.origin_store.name} a {self.destination_store.name}"



class CashFlow(CreatedAtModel):
    TRANSACTION_TYPES_CHOICES = [
        ("E", "Entrada"),  # Entrada de dinero
        ("S", "Salida"),  # Salida de dinero
    ]

    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    concept = models.CharField(max_length=50)
    transaction_type = models.CharField(max_length=1, choices=TRANSACTION_TYPES_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    def __str__(self):
        return ("{} {}").format(self.concept, self.store)

class StoreWorker(models.Model):
    ROLE_CHOICES = [
        ('A', 'Administrador'),
        ('V', 'Vendedor'),
    ]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name='workers')
    worker = models.OneToOneField(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=1, choices=ROLE_CHOICES)

    def role_display(self):
        return self.get_role_display()


class StockUpdateRequest(CreatedAtModel):
    store_product = models.ForeignKey(StoreProduct, on_delete=models.CASCADE, related_name='update_requests')
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='stock_requests')
    requested_stock = models.DecimalField(max_digits=10, decimal_places=3)
    applied = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=['applied', 'created_at']),
        ]

    def __str__(self):
        return f"{self.store_product} -> {self.requested_stock} ({'Aplicada' if self.applied else 'Pendiente'})"


class ProductConversion(models.Model):
    source_product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name='conversions_from'
    )
    target_product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name='conversions_to'
    )
    factor = models.PositiveIntegerField(default=10)  # 1 source → N target

    def __str__(self):
        return f"1 {self.source_product.get_unit_display()} → {self.factor} {self.target_product.get_unit_display()} ({self.source_product.name})"
