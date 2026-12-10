from datetime import datetime, timezone as dt_tz
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from products.models import Brand, Product, Store, StoreProduct
from tenants.models import Tenant
from .models import Payment, ProductSale, Sale
from products.models import CashFlow

User = get_user_model()


class BaseSaleTests(TestCase):
    def setUp(self):
        mgr = User.objects.create_user("m1", password="x")
        self.t = Tenant.objects.create(name="t", short_name="t", owner=mgr)
        self.u = self.t.owner
        self.s = Store.objects.create(tenant=self.t, name="s", store_type="T", manager=mgr)
        b = Brand.objects.create(tenant=self.t, name="b")
        self.p = Product.objects.create(brand=b, code="1", name="p", cost=5, unit_price=10)
        StoreProduct.objects.filter(store=self.s, product=self.p).update(stock=10); self.sp = StoreProduct.objects.get(store=self.s, product=self.p)
        self.c = APIClient()
        self.c.force_authenticate(self.u)
        self.h = {"HTTP_STORE_ID": str(self.s.id)}

    def mk(self, **kw):
        sale = Sale.objects.create(store=self.s, seller=self.u, total=20, **kw)
        ps = ProductSale.objects.create(sale=sale, product=self.p, quantity=2, price=10)
        Payment.objects.create(sale=sale, payment_method="EF", amount=20)
        return sale, ps

    def post(self, d):
        return self.c.post("/api/sales/cancel/", d, format="json", **self.h)


class SaleCancelTests(BaseSaleTests):
    def test_all(self):
        sale, ps = self.mk()
        r = self.post({"id": sale.id, "is_canceled": True})
        self.assertEqual(r.status_code, 200)
        self.sp.refresh_from_db(); self.assertEqual(self.sp.stock, 12)
        r = self.post({"id": sale.id, "is_canceled": True}); self.assertEqual(r.status_code, 400)
        self.sp.refresh_from_db(); self.assertEqual(self.sp.stock, 12)
        self.assertEqual(CashFlow.objects.count(), 0)

    def test_partial_guards(self):
        sale, ps = self.mk()
        self.assertEqual(self.post({"id": sale.id, "products_to_return": {str(ps.id): 5}}).status_code, 400)
        other, ops = self.mk()
        self.assertEqual(self.post({"id": sale.id, "products_to_return": {str(ops.id): 1}}).status_code, 404)
        self.assertEqual(self.post({"id": sale.id, "products_to_return": {str(ps.id): 1}}).status_code, 200)
        self.assertEqual(self.post({"id": sale.id, "is_canceled": True}).status_code, 400)
        self.assertEqual(CashFlow.objects.get().amount, 10)

    def test_other_store(self):
        sale, _ = self.mk()
        u2 = User.objects.create_user("o2", password="x")
        s2 = Store.objects.create(tenant=self.t, name="s2", store_type="T", manager=u2)
        r = self.c.post("/api/sales/cancel/", {"id": sale.id, "is_canceled": True}, format="json", HTTP_STORE_ID=str(s2.id))
        self.assertEqual(r.status_code, 404)

    def test_reservation_frees_stock(self):
        sale, _ = self.mk(reservation_in_progress=True, sale_type="A")
        self.assertEqual(self.sp.calculate_available_stock(), 8)
        self.assertEqual(self.post({"id": sale.id, "products_to_return": {"1": 1}}).status_code, 400)
        self.assertEqual(self.post({"id": sale.id, "is_canceled": True}).status_code, 200)
        self.assertEqual(self.sp.calculate_available_stock(), 10)

    def test_tz(self):
        sale, _ = self.mk()
        # 20:00 hora México = 02:00 UTC del día siguiente
        with mock.patch("django.utils.timezone.now", return_value=datetime(2026, 12, 10, 2, 0, tzinfo=dt_tz.utc)):
            Payment.objects.filter(sale=sale).update(created_at=datetime(2026, 12, 9, 22, 0, tzinfo=dt_tz.utc))
            self.post({"id": sale.id, "is_canceled": True})
        self.assertEqual(CashFlow.objects.count(), 0)


class ExchangeTests(BaseSaleTests):
    def new_sale(self, exchange):
        return self.c.post("/api/sale/", {
            "total": 30,
            "store_products": [{"id": self.sp.id, "quantity": 1, "price": 30}],
            "payments": [{"payment_method": "EF", "amount": 30}],
            "sale_exchange": exchange,
            "reservation_in_progress": False,
        }, format="json", **self.h)

    def summary(self):
        r = self.c.get("/api/cash/summary/", {"date": timezone.localdate().isoformat()}, **self.h)
        return {row["name"]: row["amount"] for row in r.data}

    def test_exchange_returns_original(self):
        sale, ps = self.mk()
        self.sp.stock = 8
        self.sp.save()
        r = self.new_sale({"id": sale.id})
        self.assertEqual(r.status_code, 201, r.data)
        sale.refresh_from_db()
        self.assertTrue(sale.has_return)
        self.assertEqual(sale.total, 0)
        self.sp.refresh_from_db()
        self.assertEqual(self.sp.stock, 8 + 2 - 1)
        self.assertEqual(CashFlow.objects.get().amount, 20)
        summary = self.summary()
        self.assertEqual(summary["Devoluciones incluidas en Salidas (1)"], 20)

    def test_exchange_partial_products(self):
        sale, ps = self.mk()
        r = self.new_sale({"id": sale.id, "products_to_return": {str(ps.id): 1}})
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(CashFlow.objects.get().amount, 10)

    def test_exchange_invalid_rolls_back(self):
        sale, ps = self.mk(is_canceled=True)
        r = self.new_sale({"id": sale.id})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Sale.objects.count(), 1)
        self.sp.refresh_from_db()
        self.assertEqual(self.sp.stock, 10)

    def test_no_exchange(self):
        self.assertEqual(self.new_sale({"refunded": 0, "payment": 0}).status_code, 201)
        self.assertEqual(CashFlow.objects.count(), 0)


class ReservationPaymentTests(BaseSaleTests):
    def reservation(self):
        sale = Sale.objects.create(
            store=self.s, seller=self.u, total=100, reservation_in_progress=True, sale_type="A"
        )
        ProductSale.objects.create(sale=sale, product=self.p, quantity=2, price=50)
        Payment.objects.create(sale=sale, payment_method="EF", amount=20)
        return sale

    def pay(self, sale, amount, in_progress, method="EF", sale_id=None):
        return self.c.patch(f"/api/sale/{sale.id}/", {
            "id": sale.id,
            "payment": {"payment_method": method, "sale_id": sale_id or sale.id, "amount": amount},
            "reservation_in_progress": in_progress,
        }, format="json", **self.h)

    def test_partial_payment(self):
        sale = self.reservation()
        self.assertEqual(self.pay(sale, 30, True).status_code, 200)
        self.assertEqual(sale.get_paid(), 50)
        self.sp.refresh_from_db()
        self.assertEqual(self.sp.stock, 10)

    def test_settle_deducts_stock_once(self):
        sale = self.reservation()
        self.assertEqual(self.pay(sale, 80, False).status_code, 200)
        self.sp.refresh_from_db()
        self.assertEqual(self.sp.stock, 8)
        self.assertEqual(self.pay(sale, 80, False).status_code, 400)
        self.sp.refresh_from_db()
        self.assertEqual(self.sp.stock, 8)

    def test_rejects_invalid(self):
        sale = self.reservation()
        self.assertEqual(self.pay(sale, 50, False).status_code, 400)  # liquidar sin cubrir
        self.assertEqual(self.pay(sale, 80, True).status_code, 400)  # abono que cubre el total
        self.assertEqual(self.pay(sale, 100, False).status_code, 400)  # excede lo que falta
        self.assertEqual(self.pay(sale, 0, True).status_code, 400)
        self.assertEqual(self.pay(sale, -5, True).status_code, 400)
        self.assertEqual(self.pay(sale, 10, True, method="XX").status_code, 400)
        self.assertEqual(sale.get_paid(), 20)

    def test_ignores_client_sale_id(self):
        sale = self.reservation()
        other, _ = self.mk()
        self.assertEqual(self.pay(sale, 30, True, sale_id=other.id).status_code, 200)
        self.assertEqual(other.get_paid(), 20)
        self.assertEqual(sale.get_paid(), 50)

    def test_canceled_reservation(self):
        sale = self.reservation()
        Sale.objects.filter(pk=sale.pk).update(is_canceled=True)
        self.assertEqual(self.pay(sale, 30, True).status_code, 400)


class CashSummaryTests(BaseSaleTests):

    def test_bulk_counts_refunded_payment_on_original_day(self):
        sale, _ = self.mk()
        yesterday = timezone.now() - timezone.timedelta(days=1)
        Sale.objects.filter(pk=sale.pk).update(created_at=yesterday)
        Payment.objects.filter(sale=sale).update(created_at=yesterday)
        self.assertEqual(self.post({"id": sale.id, "is_canceled": True}).status_code, 200)

        day = yesterday.astimezone(timezone.get_current_timezone()).date().isoformat()
        r = self.c.get("/api/stores-cash-summary/", {"start_date": day, "end_date": day})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["totals"]["EF"], 20)
        today = timezone.localdate().isoformat()
        r = self.c.get("/api/stores-cash-summary/", {"start_date": today, "end_date": today})
        self.assertEqual(r.data["totals"]["EF"], 0)
        self.assertEqual(r.data["totals"]["cash"], -20)

    def test_summary_date_defaults_and_validates(self):
        self.assertEqual(self.c.get("/api/cash/summary/", **self.h).status_code, 200)
        self.assertEqual(self.c.get("/api/cash/summary/", {"date": "x"}, **self.h).status_code, 400)

    def test_cannot_create_refund_cashflow(self):
        r = self.c.post("/api/cash-flow/", {"concept": "Devolución venta #1", "transaction_type": "S", "amount": 5}, format="json", **self.h)
        self.assertEqual(r.status_code, 400, r.data)
