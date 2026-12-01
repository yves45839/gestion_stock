from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .bot import ProductAssetBot
from .category_auto import _pick_best_rule, Rule, run_auto_assign_categories
from .datasheets import DatasheetSummary, fetch_hikvision_datasheets, search_datasheet_pdf
from .models import (
    Brand,
    Category,
    Customer,
    CustomerAccountEntry,
    MovementType,
    Product,
    Sale,
    SaleItem,
    SaleScan,
    Site,
    SiteAssignment,
    StockMovement,
    SubCategory,
)


class StockComputationTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Hikvision")
        self.category = Category.objects.create(name="Camera")
        self.site = Site.objects.create(name="Stock Site")
        self.product = Product.objects.create(
            sku="CAM-001",
            manufacturer_reference="HK-123",
            name="Camera IP",
            barcode="5901234123457",
            brand=self.brand,
            category=self.category,
            minimum_stock=2,
        )
        self.reception = MovementType.objects.create(
            name="Reception",
            code="RECEPTION_TEST",
            direction=MovementType.MovementDirection.ENTRY,
        )
        self.sale = MovementType.objects.create(
            name="Vente",
            code="VENTE_TEST",
            direction=MovementType.MovementDirection.EXIT,
        )

    def test_stock_quantity_updates_with_movements(self):
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.reception,
            site=self.site,
            quantity=10,
            movement_date=timezone.now(),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.sale,
            site=self.site,
            quantity=3,
            movement_date=timezone.now(),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.reception,
            site=self.site,
            quantity=2,
            movement_date=timezone.now(),
        )

        self.assertEqual(self.product.stock_quantity, 9)

    def test_signed_quantity_property(self):
        entry = StockMovement.objects.create(
            product=self.product,
            movement_type=self.reception,
            site=self.site,
            quantity=5,
            movement_date=timezone.now(),
        )
        exit_move = StockMovement.objects.create(
            product=self.product,
            movement_type=self.sale,
            site=self.site,
            quantity=4,
            movement_date=timezone.now(),
        )

        self.assertEqual(entry.signed_quantity, 5)
        self.assertEqual(exit_move.signed_quantity, -4)

    def test_below_minimum_indicator(self):
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.reception,
            site=self.site,
            quantity=1,
            movement_date=timezone.now(),
        )
        self.assertTrue(self.product.is_below_minimum)

    def test_for_scan_code_matches_barcode(self):
        matched = Product.objects.for_scan_code("5901234123457").first()
        self.assertIsNotNone(matched)
        self.assertEqual(matched, self.product)

    def test_for_scan_code_matches_manufacturer_reference(self):
        matched = Product.objects.for_scan_code(self.product.manufacturer_reference).first()
        self.assertEqual(matched, self.product)


class InventoryViewTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Ubiquiti")
        self.category = Category.objects.create(name="Antenne")
        self.product = Product.objects.create(
            sku="ANT-001",
            name="Antenne extérieure",
            manufacturer_reference="ANT-001",
            barcode="321321321000",
            brand=self.brand,
            category=self.category,
            minimum_stock=5,
        )
        self.site = Site.objects.create(name="Inventory Site")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_VIEW",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.exit_type, _ = MovementType.objects.get_or_create(
            code="VENTE_VIEW",
            defaults={
                "name": "Vente",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        self.adjust_plus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_PLUS",
            defaults={
                "name": "Ajustement +",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.adjust_minus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_MOINS",
            defaults={
                "name": "Ajustement -",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        self.user = get_user_model().objects.create_user(
            username="gestionnaire",
            password="test-secret",
            email="gestion@example.com",
        )
        SiteAssignment.objects.create(user=self.user, site=self.site)
        self.client.force_login(self.user)

    def test_analytics_ignores_dates_when_period_is_not_custom(self):
        customer = Customer.objects.create(name="Client trimestriel")
        forty_days_ago = timezone.now() - timedelta(days=40)
        Customer.objects.filter(pk=customer.pk).update(created_at=forty_days_ago)

        today = timezone.localdate().isoformat()
        response = self.client.get(
            reverse("inventory:analytics"),
            {"period": "3months", "start": today, "end": today, "site": self.site.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_period"], "3months")
        self.assertEqual(response.context["customers_count"], 1)

    def test_dashboard_renders(self):
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("total_products", response.context)

    def test_record_movement_view_creates_entry(self):
        self.client.force_login(self.user)
        payload = {
            "product": self.product.pk,
            "movement_type": self.entry_type.pk,
            "quantity": 7,
            "movement_date": timezone.now().strftime("%Y-%m-%dT%H:%M"),
            "document_number": "REC-001",
            "comment": "Test réception",
            "site": self.site.pk,
        }
        response = self.client.post(reverse("inventory:record_movement"), data=payload)
        self.assertEqual(response.status_code, 200)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.performed_by, self.user)
        self.assertEqual(movement.quantity, 7)

    def test_inventory_adjustment_creates_movement(self):
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
            movement_date=timezone.now(),
        )
        payload = {
            "product": self.product.pk,
            "counted_quantity": 8,
            "comment": "Inventaire",
            "site": self.site.pk,
        }
        response = self.client.post(reverse("inventory:inventory_overview"), data=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockMovement.objects.count(), 2)
        adjustment = StockMovement.objects.order_by("-id").first()
        self.assertEqual(adjustment.movement_type, self.adjust_minus)
        self.assertEqual(adjustment.quantity, 2)

    def test_lookup_product_endpoint(self):
        response = self.client.get(reverse("inventory:lookup_product"), {"code": self.product.barcode})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["found"])
        self.assertEqual(data["product"]["id"], self.product.id)

    def test_products_feed_returns_extended_product_attributes(self):
        subcategory = SubCategory.objects.create(category=self.category, name="Directionnelle")
        self.product.description = "Description complète"
        self.product.short_description = "Description courte"
        self.product.long_description = "Description longue"
        self.product.subcategory = subcategory
        self.product.tech_specs_json = {"resolution": "4MP"}
        self.product.video_links = ["https://example.com/video"]
        self.product.purchase_price = Decimal("10.50")
        self.product.sale_price = Decimal("25.90")
        self.product.image = SimpleUploadedFile("camera.jpg", b"fake-image", content_type="image/jpeg")
        self.product.pending_image = SimpleUploadedFile("camera-pending.jpg", b"fake-image", content_type="image/jpeg")
        self.product.datasheet_pdf = SimpleUploadedFile("camera.pdf", b"fake-pdf", content_type="application/pdf")
        self.product.save()

        response = self.client.get(reverse("inventory:products_feed"))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 1)
        product_payload = data["results"][0]

        self.assertEqual(product_payload["id"], self.product.id)
        self.assertEqual(product_payload["manufacturer_reference"], self.product.manufacturer_reference)
        self.assertEqual(product_payload["short_description"], "Description courte")
        self.assertEqual(product_payload["long_description"], "Description longue")
        self.assertEqual(product_payload["tech_specs_json"], {"resolution": "4MP"})
        self.assertEqual(product_payload["video_links"], ["https://example.com/video"])
        self.assertEqual(product_payload["brand_id"], self.brand.id)
        self.assertEqual(product_payload["category_id"], self.category.id)
        self.assertEqual(product_payload["subcategory"], "Directionnelle")
        self.assertEqual(product_payload["subcategory_id"], self.product.subcategory_id)
        self.assertEqual(product_payload["minimum_stock"], self.product.minimum_stock)
        self.assertEqual(product_payload["purchase_price"], "10.50")
        self.assertEqual(product_payload["sale_price"], "25.90")
        self.assertTrue(product_payload["image_url"].startswith("http://testserver/media/"))
        self.assertTrue(product_payload["pending_image_url"].startswith("http://testserver/media/"))
        self.assertTrue(product_payload["datasheet_pdf_url"].startswith("http://testserver/media/"))
        self.assertIn("created_at", product_payload)
        self.assertIn("updated_at", product_payload)


    def test_analytics_exposes_confirmed_sales_pdf_export_url(self):
        response = self.client.get(reverse("inventory:analytics"), {"period": "custom", "start": "2026-01-01", "end": "2026-01-31"})
        self.assertEqual(response.status_code, 200)
        export_url = response.context["export_sales_pdf_url"]
        self.assertIn(reverse("inventory:analytics_sales_pdf"), export_url)
        self.assertIn("period=custom", export_url)
        self.assertIn("start=2026-01-01", export_url)
        self.assertIn("end=2026-01-31", export_url)
        self.assertIn(f"site={self.site.pk}", export_url)


    def test_analytics_group_by_brand_breakdown(self):
        sale = Sale.objects.create(
            reference="FAC-ANALYTICS-001",
            customer=None,
            sale_date=timezone.now(),
            status=Sale.Status.CONFIRMED,
            site=self.site,
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            description=self.product.name,
            quantity=3,
            unit_price=Decimal("1000.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )

        response = self.client.get(reverse("inventory:analytics"), {"period": "month", "group_by": "brand"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_dimension"], "brand")
        self.assertTrue(response.context["sales_breakdown"])
        first_row = response.context["sales_breakdown"][0]
        self.assertEqual(first_row["product__brand__name"], self.brand.name)
        self.assertEqual(first_row["distinct_products"], 1)

    def test_analytics_can_filter_products_by_brand(self):
        other_brand = Brand.objects.create(name="Autre marque")
        other_product = Product.objects.create(
            name="Produit autre marque",
            sku="SKU-OTHER",
            brand=other_brand,
            category=self.category,
            cost_price=Decimal("5.00"),
            sale_price=Decimal("10.00"),
            quantity_in_stock=0,
        )
        sale = Sale.objects.create(
            reference="FAC-ANALYTICS-002",
            customer=None,
            sale_date=timezone.now(),
            status=Sale.Status.CONFIRMED,
            site=self.site,
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            description=self.product.name,
            quantity=2,
            unit_price=Decimal("1000.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )
        SaleItem.objects.create(
            sale=sale,
            product=other_product,
            description=other_product.name,
            quantity=4,
            unit_price=Decimal("1000.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )

        response = self.client.get(
            reverse("inventory:analytics"),
            {"period": "month", "group_by": "product", "brand": str(self.brand.pk)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_brand"], self.brand)
        products = response.context["sales_breakdown"]
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["product_id"], self.product.id)

    def test_analytics_filters_by_active_site(self):
        other_site = Site.objects.create(name="Second site")
        active_sale = Sale.objects.create(
            reference="FAC-ANALYTICS-SITE-1",
            customer=None,
            sale_date=timezone.now(),
            status=Sale.Status.CONFIRMED,
            site=self.site,
        )
        other_sale = Sale.objects.create(
            reference="FAC-ANALYTICS-SITE-2",
            customer=None,
            sale_date=timezone.now(),
            status=Sale.Status.CONFIRMED,
            site=other_site,
        )
        SaleItem.objects.create(
            sale=active_sale,
            product=self.product,
            description=self.product.name,
            quantity=2,
            unit_price=Decimal("800.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )
        SaleItem.objects.create(
            sale=other_sale,
            product=self.product,
            description=self.product.name,
            quantity=5,
            unit_price=Decimal("900.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )

        response = self.client.get(reverse("inventory:analytics"), {"period": "month"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["confirmed_sales_count"], 1)
        self.assertEqual(response.context["sales_totals"]["total_quantity"], 2)
        self.assertEqual(response.context["selected_site"], str(self.site.pk))

    def test_analytics_uses_custom_dates_even_when_period_is_not_custom(self):
        march_sale = Sale.objects.create(
            reference="FAC-ANALYTICS-MARCH",
            customer=None,
            sale_date=timezone.make_aware(timezone.datetime(2026, 3, 5, 10, 0)),
            status=Sale.Status.CONFIRMED,
            site=self.site,
        )
        january_sale = Sale.objects.create(
            reference="FAC-ANALYTICS-JAN",
            customer=None,
            sale_date=timezone.make_aware(timezone.datetime(2026, 1, 12, 10, 0)),
            status=Sale.Status.CONFIRMED,
            site=self.site,
        )
        SaleItem.objects.create(
            sale=march_sale,
            product=self.product,
            description=self.product.name,
            quantity=2,
            unit_price=Decimal("1000.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )
        SaleItem.objects.create(
            sale=january_sale,
            product=self.product,
            description=self.product.name,
            quantity=7,
            unit_price=Decimal("1000.00"),
            line_type=SaleItem.LineType.PRODUCT,
        )

        response = self.client.get(
            reverse("inventory:analytics"),
            {
                "period": "month",
                "start": "2026-01-01",
                "end": "2026-01-31",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_period"], "custom")
        self.assertEqual(response.context["confirmed_sales_count"], 1)
        self.assertEqual(response.context["sales_totals"]["total_quantity"], 7)

    @patch("inventory.views.HTML")
    def test_analytics_confirmed_sales_pdf_returns_pdf_file(self, mocked_html):
        html_instance = mocked_html.return_value
        response = self.client.get(
            reverse("inventory:analytics_sales_pdf"),
            {"period": "custom", "start": "2026-01-01", "end": "2026-01-31"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn('attachment; filename="ventes-confirmees.pdf"', response["Content-Disposition"])
        html_instance.write_pdf.assert_called_once_with(response)

    @patch("inventory.views.run_auto_assign_categories")
    def test_product_bot_can_auto_assign_category_for_one_product(self, mocked_auto_assign):
        mocked_auto_assign.return_value = {
            "evaluated": 1,
            "updated": 1,
            "skipped": 0,
            "unmatched": 0,
            "evaluations": [
                {
                    "suggested_category": "Antenne",
                    "source": "mistral",
                }
            ],
        }

        response = self.client.post(
            reverse("inventory:product_bot"),
            data={
                "bot_action": "auto_category_one",
                "product_id": self.product.id,
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        mocked_auto_assign.assert_called_once()
        self.assertContains(response, "Categorie mise a jour")

    def test_lookup_product_endpoint_returns_not_found_for_missing_product(self):
        response = self.client.get(reverse("inventory:lookup_product"), {"code": "000000"})
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertFalse(data["found"])
        self.assertFalse(data["created"])
        self.assertFalse(Product.objects.filter(barcode="000000").exists())

    def test_inventory_overview_scan_filter(self):
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=5,
            movement_date=timezone.now(),
        )
        response = self.client.get(reverse("inventory:inventory_overview"), {"scan": self.product.sku})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["products"]), 1)

    def test_inventory_overview_scan_does_not_create_product_when_missing(self):
        response = self.client.get(reverse("inventory:inventory_overview"), {"scan": "NEWCODE123"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(barcode="NEWCODE123").exists())
        self.assertIn("Produit introuvable", response.context["scan_message"])

    def test_inventory_overview_search_ignores_generic_words_for_brand_queries(self):
        dahua = Brand.objects.create(name="Dahua")
        other_brand = Brand.objects.create(name="TP-Link")
        category = Category.objects.create(name="Camera")
        Product.objects.create(
            sku="DAH-001",
            name="Caméra dôme",
            manufacturer_reference="DH-IPC",
            brand=dahua,
            category=category,
        )
        Product.objects.create(
            sku="TPL-001",
            name="Routeur",
            manufacturer_reference="TL-WR",
            brand=other_brand,
            category=category,
        )

        response = self.client.get(
            reverse("inventory:inventory_overview"),
            {"q": "appareil dahua"},
        )

        self.assertEqual(response.status_code, 200)
        products = list(response.context["products"].object_list)
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0].brand.name, "Dahua")


class ImportViewTests(TestCase):
    def setUp(self):
        self.entry_type = MovementType.objects.create(
            name="Réception",
            code="RECEPTION_IMPORT",
            direction=MovementType.MovementDirection.ENTRY,
        )
        self.user = get_user_model().objects.create_user(
            username="importer",
            password="pass-import",
            email="import@example.com",
        )
        self.client.force_login(self.user)

    def test_import_creates_products_and_stock(self):
        csv_content = (
            "SKU,Ref,Désignation,Description,Marque,Catégorie,Code-barres,Stock minimal,Prix achat,Prix vente,Qté\n"
            "CAM-NEW-01,REF-100,Produit test,Camera PoE,Dahua,Caméra,1234567890123,4,120.5,199.9,5\n"
        )
        upload = SimpleUploadedFile("stock.csv", csv_content.encode("utf-8"), content_type="text/csv")
        response = self.client.post(
            reverse("inventory:import_products"),
            {
                "encoding": "utf-8",
                "apply_quantity": "on",
                "movement_type": self.entry_type.pk,
                "file": upload,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        product = Product.objects.get(sku="CAM-NEW-01")
        self.assertEqual(product.manufacturer_reference, "REF-100")
        self.assertEqual(product.description, "Camera PoE")
        self.assertEqual(product.brand.name, "Dahua")
        self.assertEqual(product.category.name, "Caméra")
        self.assertEqual(product.barcode, "1234567890123")
        self.assertEqual(product.minimum_stock, 4)
        self.assertEqual(float(product.purchase_price), 120.5)
        self.assertEqual(float(product.sale_price), 199.9)
        self.assertEqual(StockMovement.objects.filter(product=product).count(), 1)

    def test_import_handles_missing_quantity(self):
        csv_content = "Ref;Désignation\nREF-200;Produit sans qty\n"
        upload = SimpleUploadedFile("stock.csv", csv_content.encode("latin-1"), content_type="text/csv")
        response = self.client.post(
            reverse("inventory:import_products"),
            {
                "encoding": "latin-1",
                "apply_quantity": "",
                "file": upload,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Product.objects.filter(sku="REF-200").exists())
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_import_updates_existing_product_fields(self):
        product = Product.objects.create(
            sku="UPD-001",
            name="Ancien nom",
            brand=Brand.objects.create(name="OldBrand"),
            category=Category.objects.create(name="OldCategory"),
        )
        csv_content = (
            "SKU,Désignation,Marque,Catégorie,Stock minimal,Prix achat,Prix vente\n"
            "UPD-001,Nouveau nom,Nouvelle Marque,Nouvelle Catégorie,7,10.5,20.5\n"
        )
        upload = SimpleUploadedFile("stock.csv", csv_content.encode("utf-8"), content_type="text/csv")
        response = self.client.post(
            reverse("inventory:import_products"),
            {
                "encoding": "utf-8",
                "apply_quantity": "",
                "file": upload,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.name, "Nouveau nom")
        self.assertEqual(product.brand.name, "Nouvelle Marque")
        self.assertEqual(product.category.name, "Nouvelle Catégorie")
        self.assertEqual(product.minimum_stock, 7)
        self.assertEqual(float(product.purchase_price), 10.5)
        self.assertEqual(float(product.sale_price), 20.5)

    def test_export_template_returns_expected_csv(self):
        response = self.client.get(reverse("inventory:export_import_template"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        content = response.content.decode("utf-8")
        self.assertIn("SKU;Ref;Désignation;Description;Marque;Catégorie;Code-barres;Stock minimal;Prix achat;Prix vente;Qté;Unité", content.splitlines()[0])



class SalesWorkflowTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="SalesBrand")
        self.category = Category.objects.create(name="Switch")
        self.product = Product.objects.create(
            sku="SW-001",
            name="Switch manageable",
            barcode="QR-SW-001",
            brand=self.brand,
            category=self.category,
            sale_price=Decimal("120.00"),
        )
        self.site = Site.objects.create(name="Sales Site")
        self.entry_type = MovementType.objects.create(
            name="Reception",
            code="SALE_RECEPTION",
            direction=MovementType.MovementDirection.ENTRY,
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=20,
            movement_date=timezone.now(),
        )
        self.user = get_user_model().objects.create_user(
            username="salesman",
            password="strong-pass",
            email="sales@example.com",
        )
        self.client.force_login(self.user)

    def test_sale_confirmation_creates_exit_movements(self):
        sale = Sale.objects.create(
            reference="VENTE-100",
            sale_date=timezone.now(),
            customer_name="ACME",
        )
        item = SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=5,
            unit_price=Decimal("150.00"),
        )
        SaleItem.objects.create(
            sale=sale,
            line_type=SaleItem.LineType.NOTE,
            description="Vente speciale",
        )
        sale.confirm(site=self.site)
        item.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.CONFIRMED)
        self.assertIsNotNone(item.stock_movement)
        self.assertEqual(
            item.stock_movement.movement_type.direction,
            MovementType.MovementDirection.EXIT,
        )
        self.assertEqual(self.product.stock_quantity, 15)

    def test_sale_create_view_records_sale_and_stock(self):
        user = self.user
        self.client.force_login(user)
        sale_date = timezone.now()
        payload = {
            "reference": "VENTE-200",
            "sale_date": sale_date.strftime("%Y-%m-%dT%H:%M"),
            "customer_name": "Client Test",
            "amount_paid": "200",
            "notes": "Livraison express",
            "items-TOTAL_FORMS": "2",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-line_type": "product",
            "items-0-product": "",
            "items-0-quantity": "3",
            "items-0-unit_price": "",
            "items-0-scan_code": self.product.barcode,
            "items-0-description": "",
            "items-0-DELETE": "",
            "items-1-line_type": "note",
            "items-1-product": "",
            "items-1-quantity": "0",
            "items-1-unit_price": "0",
            "items-1-scan_code": "",
            "items-1-description": "Note de service",
            "items-1-DELETE": "",
        }
        payload["submission_token"] = self.client.get(reverse("inventory:sale_create")).context["sale_form"]["submission_token"].value()
        response = self.client.post(reverse("inventory:sale_create"), data=payload)
        error_info = None
        if response.context:
            formset = response.context.get("formset")
            if formset is not None:
                error_info = formset.errors
        self.assertEqual(response.status_code, 302, error_info)
        sale = Sale.objects.get(customer_name="Client Test")
        self.assertTrue(sale.reference.startswith("VTE-"))
        self.assertIsNotNone(sale.customer)
        self.assertEqual(sale.customer.name, "Client Test")
        self.assertEqual(sale.amount_paid, Decimal("200"))
        self.assertEqual(sale.items.count(), 2)
        sale_item = sale.items.filter(line_type=SaleItem.LineType.PRODUCT).first()
        sale_item.refresh_from_db()
        self.assertEqual(sale.status, Sale.Status.CONFIRMED)
        self.assertIsNotNone(sale_item.stock_movement)
        self.assertEqual(sale_item.scan_code, self.product.barcode)
        self.assertIsNotNone(sale_item.scanned_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 17)
        self.assertEqual(
            StockMovement.objects.filter(
                product=self.product,
                movement_type__direction=MovementType.MovementDirection.EXIT,
            ).count(),
            1,
        )
        self.assertTrue(
            SaleScan.objects.filter(sale=sale, raw_code=self.product.barcode).exists()
        )
        self.assertTrue(sale.items.filter(line_type=SaleItem.LineType.NOTE).exists())

    def test_quote_create_and_confirm_flow(self):
        sale_date = timezone.now()
        payload = {
            "reference": "DEVIS-001",
            "sale_date": sale_date.strftime("%Y-%m-%dT%H:%M"),
            "customer_name": "Prospect",
            "amount_paid": "0",
            "notes": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-line_type": "product",
            "items-0-product": "",
            "items-0-quantity": "2",
            "items-0-unit_price": "",
            "items-0-scan_code": self.product.barcode,
            "items-0-description": "",
            "items-0-DELETE": "",
        }
        payload["submission_token"] = self.client.get(reverse("inventory:quote_create")).context["sale_form"]["submission_token"].value()
        response = self.client.post(reverse("inventory:quote_create"), data=payload)
        self.assertEqual(response.status_code, 302)
        quote = Sale.objects.get(customer_name="Prospect")
        self.assertTrue(quote.reference.startswith("DEV-"))
        original_reference = quote.reference
        self.assertEqual(quote.status, Sale.Status.DRAFT)
        self.assertEqual(quote.items.count(), 1)
        confirm_response = self.client.post(reverse("inventory:quote_confirm", args=[quote.pk]))
        self.assertEqual(confirm_response.status_code, 302)
        quote.refresh_from_db()
        self.assertEqual(quote.status, Sale.Status.CONFIRMED)
        self.assertTrue(quote.reference.startswith("VTE-"))
        self.assertEqual(quote.source_quote_reference, original_reference)
        self.assertEqual(quote.items.first().stock_movement.quantity, 2)

    def test_quote_edit_saves_changes(self):
        quote = Sale.objects.create(
            reference="DEV-EDIT-1",
            sale_date=timezone.now(),
            customer_name="Prospect modifiable",
            status=Sale.Status.DRAFT,
            site=self.site,
        )
        SaleItem.objects.create(sale=quote, product=self.product, quantity=1, unit_price=Decimal("120.00"))
        url = reverse("inventory:quote_edit", args=[quote.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        # Le navigateur vide un champ datetime-local dont la valeur n'est pas au format ISO,
        # ce qui bloquait l'enregistrement de toute modification.
        self.assertRegex(
            page.context["sale_form"]["sale_date"].as_widget(),
            r'value="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"',
        )
        payload = {
            "sale_date": timezone.now().strftime("%Y-%m-%dT%H:%M"),
            "customer_name": "Prospect modifiable",
            "amount_paid": "0",
            "notes": "Mise à jour",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-line_type": "product",
            "items-0-product": str(self.product.pk),
            "items-0-quantity": "5",
            "items-0-unit_price": "100.00",
            "items-0-scan_code": "",
            "items-0-description": "",
            "items-0-DELETE": "",
        }
        response = self.client.post(url, data=payload)
        if response.status_code != 302:
            self.fail(
                f"Devis non enregistré : {response.context['sale_form'].errors} "
                f"{response.context['formset'].errors} {response.context['formset'].non_form_errors()}"
            )
        quote.refresh_from_db()
        self.assertEqual(quote.notes, "Mise à jour")
        self.assertEqual(quote.items.get().quantity, 5)

    def test_document_preview_invoice(self):
        sale = Sale.objects.create(
            reference="VENTE-300",
            sale_date=timezone.now(),
            customer_name="Client Doc",
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=1,
            unit_price=Decimal("120.00"),
        )
        sale.confirm(site=self.site)
        response = self.client.get(reverse("inventory:sale_document_preview", args=[sale.pk, "invoice"]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("FACTURE", response.content.decode())

    def test_sale_create_rejects_payment_higher_than_total(self):
        user = get_user_model().objects.create_user(
            username="salesman2",
            password="strong-pass",
            email="sales2@example.com",
        )
        self.client.force_login(user)
        sale_date = timezone.now()
        payload = {
            "reference": "VENTE-OVER",
            "sale_date": sale_date.strftime("%Y-%m-%dT%H:%M"),
            "customer_name": "Client Test",
            "amount_paid": "9999",
            "notes": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "1",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-line_type": "product",
            "items-0-product": "",
            "items-0-quantity": "1",
            "items-0-unit_price": "",
            "items-0-scan_code": self.product.barcode,
            "items-0-description": "",
            "items-0-DELETE": "",
        }
        payload["submission_token"] = self.client.get(reverse("inventory:sale_create")).context["sale_form"]["submission_token"].value()
        response = self.client.post(reverse("inventory:sale_create"), data=payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("amount_paid", response.context["sale_form"].errors)
        self.assertFalse(Sale.objects.exists())

    def test_sales_list_context_shows_totals(self):
        sale = Sale.objects.create(
            reference="VENTE-CTX",
            sale_date=timezone.now(),
            customer_name="Client X",
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=2,
            unit_price=Decimal("150.00"),
            scan_code="CTX-CODE",
        )
        SaleItem.objects.create(
            sale=sale,
            line_type=SaleItem.LineType.SECTION,
            description="Materiel",
        )
        sale.confirm(site=self.site)
        response = self.client.get(reverse("inventory:sales_list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_sales"], 1)
        self.assertEqual(response.context["total_quantity"], 2)
        self.assertContains(response, "VENTE-CTX")
        self.assertEqual(response.context["sales"][0].scan_total, 1)

    def test_scan_sale_product_endpoint(self):
        response = self.client.get(
            reverse("inventory:scan_sale_product"),
            {"code": self.product.barcode},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["found"])
        self.assertEqual(data["product"]["id"], self.product.id)
        self.assertTrue(
            SaleScan.objects.filter(raw_code=self.product.barcode).exists()
        )


class CustomerAccountTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            reference="CLI-001",
            name="Jean Client",
            company_name="ACME",
            email="client@example.com",
            phone="0600000000",
        )
        self.brand = Brand.objects.create(name="Tplink")
        self.category = Category.objects.create(name="Routeur")
        self.product = Product.objects.create(
            sku="RT-01",
            name="Routeur",
            brand=self.brand,
            category=self.category,
        )
        self.site = Site.objects.create(name="Accounts Site")

    def test_balance_updates_with_entries(self):
        CustomerAccountEntry.objects.create(
            customer=self.customer,
            entry_type=CustomerAccountEntry.EntryType.DEBIT,
            label="Facture",
            amount=Decimal("150.00"),
        )
        CustomerAccountEntry.objects.create(
            customer=self.customer,
            entry_type=CustomerAccountEntry.EntryType.CREDIT,
            label="Paiement",
            amount=Decimal("50.00"),
        )
        refreshed = Customer.objects.with_balance().get(pk=self.customer.pk)
        self.assertEqual(refreshed.balance, Decimal("100.00"))

    def test_sale_confirmation_creates_customer_entry(self):
        sale = Sale.objects.create(
            reference="VTE-CLI",
            sale_date=timezone.now(),
            customer=self.customer,
            customer_name="Jean Client",
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=2,
            unit_price=Decimal("30.00"),
        )
        sale.confirm(site=self.site)
        debit_entry = sale.account_entries.get(entry_type=CustomerAccountEntry.EntryType.DEBIT)
        self.assertEqual(debit_entry.amount, Decimal("60.00"))
        self.assertEqual(debit_entry.customer, self.customer)
        self.assertFalse(
            sale.account_entries.filter(entry_type=CustomerAccountEntry.EntryType.CREDIT).exists()
        )

    def test_sale_confirmation_records_payment_entry(self):
        sale = Sale.objects.create(
            reference="VTE-CLI-PAY",
            sale_date=timezone.now(),
            customer=self.customer,
            customer_name="Jean Client",
            amount_paid=Decimal("40.00"),
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=2,
            unit_price=Decimal("30.00"),
        )
        sale.confirm(site=self.site)
        credit_entry = sale.account_entries.get(entry_type=CustomerAccountEntry.EntryType.CREDIT)
        self.assertEqual(credit_entry.amount, Decimal("40.00"))
        debit_entry = sale.account_entries.get(entry_type=CustomerAccountEntry.EntryType.DEBIT)
        self.assertEqual(debit_entry.amount, Decimal("60.00"))
        refreshed = Customer.objects.with_balance().get(pk=self.customer.pk)
        self.assertEqual(refreshed.balance, Decimal("20.00"))


class CustomerViewTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            reference="CLI-990",
            name="Client Vue",
            company_name="VueCorp",
            email="vue@example.com",
        )
        self.user = get_user_model().objects.create_user(
            username="customer-user",
            password="password123",
            email="customer@example.com",
        )
        self.client.force_login(self.user)

    def test_customer_list_view(self):
        response = self.client.get(reverse("inventory:customer_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Client Vue")

    def test_add_entry_from_detail_view(self):
        url = reverse("inventory:customer_detail", args=[self.customer.pk])
        payload = {
            "entry_type": CustomerAccountEntry.EntryType.CREDIT,
            "label": "Règlement",
            "amount": "50",
            "occurred_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
            "notes": "Paiement carte",
        }
        response = self.client.post(url, data=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            CustomerAccountEntry.objects.filter(customer=self.customer).count(),
            1,
        )


class ProductBotViewTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="TP-Link")
        self.category = Category.objects.create(name="Switch")
        self.product = Product.objects.create(
            sku="IA-001",
            name="Switch manageable PoE",
            description="Switch rackable avec fonctionnalités de base.",
            brand=self.brand,
            category=self.category,
        )
        self.user = get_user_model().objects.create_user(
            username="ia-user",
            password="password123",
            email="ia@example.com",
            is_staff=True,
        )
        self.site = Site.objects.create(name="IA Site")
        SiteAssignment.objects.create(user=self.user, site=self.site)
        self.client.force_login(self.user)

    def test_product_bot_view_exposes_quality_score_on_catalog_rows(self):
        response = self.client.get(reverse("inventory:product_bot"))

        self.assertEqual(response.status_code, 200)
        products = list(response.context["catalog_products"])
        self.assertEqual(len(products), 1)
        self.assertTrue(hasattr(products[0], "quality_report"))
        self.assertGreaterEqual(products[0].quality_report.score, 0)
        self.assertContains(response, "Score IA")

    @override_settings(SERPER_API_KEY="serper-key")
    @patch("inventory.views.fetch_hikvision_datasheets")
    def test_product_bot_can_fetch_single_datasheet_from_table(self, fetch_mock):
        fetch_mock.return_value = DatasheetSummary(
            products=1,
            models=1,
            updated=1,
            skipped=0,
            failed=0,
            errors=[],
        )

        response = self.client.post(
            reverse("inventory:product_bot"),
            data={"bot_action": "datasheet_fetch_one", "product_id": self.product.id},
        )

        self.assertEqual(response.status_code, 200)
        fetch_mock.assert_called_once()
        kwargs = fetch_mock.call_args.kwargs
        self.assertEqual(kwargs["queryset"], [self.product])


class DatasheetSearchTests(TestCase):
    @override_settings(SERPER_API_KEY="serper-key")
    @patch("inventory.datasheets.google_cse_search")
    @patch("inventory.datasheets.serper_search")
    def test_search_datasheet_pdf_prefers_serper(self, serper_mock, google_mock):
        serper_mock.return_value = {
            "organic": [
                {
                    "link": "https://www.hikvision.com/fr/datasheet-DS-2CD.pdf",
                    "title": "DS-2CD datasheet",
                    "snippet": "fiche technique",
                }
            ]
        }

        best, source = search_datasheet_pdf(
            session=MagicMock(),
            query='site:hikvision.com "DS-2CD" filetype:pdf',
            model="DS-2CD",
            prefer_lang="fr",
        )

        self.assertEqual(source, "serper")
        self.assertIn("datasheet-DS-2CD.pdf", best)
        google_mock.assert_not_called()

    @patch("inventory.datasheets.google_cse_search")
    @patch("inventory.datasheets.serper_search")
    def test_search_datasheet_pdf_falls_back_to_google(self, serper_mock, google_mock):
        serper_mock.side_effect = RuntimeError("quota")
        google_mock.return_value = {
            "items": [
                {
                    "link": "https://www.hikvision.com/en/DS-2CD.pdf",
                    "title": "DS-2CD Datasheet",
                    "snippet": "datasheet",
                    "mime": "application/pdf",
                }
            ]
        }

        best, source = search_datasheet_pdf(
            session=MagicMock(),
            query='site:hikvision.com "DS-2CD" filetype:pdf',
            model="DS-2CD",
            prefer_lang="en",
        )

        self.assertEqual(source, "google_cse")
        self.assertIn("DS-2CD.pdf", best)


class DatasheetBatchFallbackTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Hikvision")
        self.category = Category.objects.create(name="Camera")

    @patch("inventory.datasheets.download_pdf_streaming")
    @patch("inventory.datasheets.search_datasheet_pdf")
    def test_batch_fallback_retries_per_product_when_model_group_fails(self, search_mock, download_mock):
        first = Product.objects.create(
            sku="DS-PWA96-KIT-WE868",
            manufacturer_reference="DS-PWA96-KIT-WE868",
            name="Kit alarme 868",
            brand=self.brand,
            category=self.category,
        )
        second = Product.objects.create(
            sku="DS-1310HP-EI",
            manufacturer_reference="DS-1310HP-EI",
            name="Switch PoE",
            brand=self.brand,
            category=self.category,
        )

        search_mock.side_effect = [
            RuntimeError("Serper: no PDF result found; Google CSE: no PDF result found"),
            ("https://example.com/datasheet-1.pdf", "google_cse"),
            ("https://example.com/datasheet-2.pdf", "google_cse"),
        ]
        download_mock.side_effect = [
            ("https://example.com/datasheet-1.pdf", b"%PDF-1", "h1"),
            ("https://example.com/datasheet-2.pdf", b"%PDF-2", "h2"),
        ]

        result = fetch_hikvision_datasheets(
            queryset=[first, second],
            brand_name="HIKVISION",
            force=False,
            domain="hikvision.com",
        )

        self.assertEqual(result.updated, 2)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.errors, [])
        self.assertEqual(search_mock.call_count, 3)
        self.assertEqual(download_mock.call_count, 2)




class ProductQualityAgentTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Mikrotik")
        self.category = Category.objects.create(name="Routeur")

    def test_evaluate_returns_low_score_for_sparse_product(self):
        from .quality_agent import ProductQualityAgent

        product = Product.objects.create(
            sku="Q-LOW-1",
            name="Routeur",
            brand=self.brand,
            category=self.category,
        )

        report = ProductQualityAgent(threshold=70, bot=object()).evaluate(product)

        self.assertLess(report.score, 70)
        self.assertIn("Description principale absente.", report.issues)

    def test_improve_if_needed_updates_product_when_bot_returns_changes(self):
        from .quality_agent import ProductQualityAgent

        class FakeBot:
            def ensure_assets(self, product, **kwargs):
                product.short_description = "Performance élevée et installation rapide."
                product.long_description = "x" * 500
                product.description = "x" * 500
                product.tech_specs_json = {"ports": "8", "poe": "oui", "uplink": "2", "débit": "1Gbps"}
                product.video_links = ["https://example.com/video"]
                return {
                    "short_description_changed": True,
                    "long_description_changed": True,
                    "description_changed": True,
                    "tech_specs_changed": True,
                    "videos_changed": True,
                }

        product = Product.objects.create(
            sku="Q-LOW-2",
            name="Switch manageable",
            brand=self.brand,
            category=self.category,
        )

        result = ProductQualityAgent(threshold=80, bot=FakeBot()).improve_if_needed(product)
        product.refresh_from_db()

        self.assertTrue(result["changed"])
        self.assertIn("score_after", result)
        self.assertGreater(result["score_after"], result["score"])
        self.assertTrue(product.short_description)
        self.assertTrue(product.long_description)

    def test_evaluate_detects_placeholder_flag_as_fake_image(self):
        from .quality_agent import ProductQualityAgent

        product = Product.objects.create(
            sku="Q-IMG-1",
            name="Caméra dôme",
            brand=self.brand,
            category=self.category,
            image=SimpleUploadedFile("camera.png", b"fake", content_type="image/png"),
            image_is_placeholder=True,
        )

        report = ProductQualityAgent(threshold=70, bot=object()).evaluate(product)

        self.assertEqual(report.details["image"], 1)
        self.assertTrue(any("Image non exploitable détectée" in issue for issue in report.issues))

    def test_evaluate_detects_low_quality_image_as_fake(self):
        from io import BytesIO

        from .quality_agent import ProductQualityAgent

        image = Image.new("RGB", (100, 100), color=(180, 180, 180))
        payload = BytesIO()
        image.save(payload, format="PNG")

        product = Product.objects.create(
            sku="Q-IMG-2",
            name="Caméra tourelle",
            brand=self.brand,
            category=self.category,
            image=SimpleUploadedFile("tiny_uniform.png", payload.getvalue(), content_type="image/png"),
            image_is_placeholder=False,
        )

        report = ProductQualityAgent(threshold=70, bot=object()).evaluate(product)

        self.assertEqual(report.details["image"], 1)
        self.assertTrue(any("Image non exploitable détectée" in issue for issue in report.issues))


    def test_evaluate_marks_mid_quality_image_as_suspect(self):
        from io import BytesIO

        from .quality_agent import ProductQualityAgent

        image = Image.new("RGB", (350, 350))
        palette = [int(i * (255 / 19)) for i in range(20)]
        for x in range(350):
            shade = palette[x % len(palette)]
            for y in range(350):
                image.putpixel((x, y), (shade, shade, shade))
        payload = BytesIO()
        image.save(payload, format="PNG")

        product = Product.objects.create(
            sku="Q-IMG-3",
            name="Caméra intermédiaire",
            brand=self.brand,
            category=self.category,
            image=SimpleUploadedFile("mid_quality.png", payload.getvalue(), content_type="image/png"),
            image_is_placeholder=False,
        )

        report = ProductQualityAgent(threshold=70, bot=object()).evaluate(product)

        self.assertEqual(report.details["image"], 6)
        self.assertTrue(any("potentiellement peu exploitable" in issue for issue in report.issues))


class ProductImageSearchPriorityTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="SerperBrand")
        self.category = Category.objects.create(name="NVR")
        self.product = Product.objects.create(
            sku="SP-001",
            manufacturer_reference="SP-REF-001",
            name="NVR 8 canaux",
            brand=self.brand,
            category=self.category,
        )


    @override_settings(
        PRODUCT_BOT_LOCAL_IMAGE_SEARCH_ENABLED=False,
        PRODUCT_BOT_GENERATE_FALLBACK_IMAGE=False,
    )
    def test_local_image_lookup_is_disabled_by_default(self):
        bot = ProductAssetBot()
        bot._find_local_image = MagicMock(return_value=Path("/tmp/local-image.jpg"))
        bot._find_search_image = MagicMock(return_value=(None, None))

        changed = bot.ensure_image(self.product, image_field="pending_image")

        self.assertFalse(changed)
        bot._find_local_image.assert_not_called()
        bot._find_search_image.assert_called_once_with(self.product)

    def test_serper_is_used_before_google(self):
        bot = ProductAssetBot()
        bot.serper_search = MagicMock()
        bot.google_search = MagicMock()
        bot.serper_search.search_image.return_value = "https://serper.dev/image.jpg"
        bot.serper_search.last_status = "ok"

        image_url, source = bot._find_search_image(self.product)

        self.assertEqual(source, "serper")
        self.assertEqual(image_url, "https://serper.dev/image.jpg")
        bot.serper_search.search_image.assert_called_once()
        bot.google_search.search_image.assert_not_called()

    @override_settings(PRODUCT_BOT_SERPER_IMAGE_MAX_CREDITS=4)
    def test_no_result_stops_after_four_credits(self):
        bot = ProductAssetBot()
        bot.serper_search = MagicMock()
        bot.google_search = MagicMock()
        bot.serper_search.search_image.return_value = None
        bot.serper_search.last_status = "no_results"

        image_url, source = bot._find_search_image(self.product)

        self.assertIsNone(source)
        self.assertIsNone(image_url)
        self.assertEqual(bot.serper_search.search_image.call_count, 4)
        bot.google_search.search_image.assert_not_called()

    @override_settings(
        PRODUCT_BOT_LOCAL_IMAGE_SEARCH_ENABLED=False,
        PRODUCT_BOT_IMAGE_URL_TEMPLATE="https://cdn.example.com/{reference}.jpg",
    )
    def test_template_url_is_not_used_when_serper_has_no_result(self):
        bot = ProductAssetBot()
        bot.serper_search = MagicMock()
        bot.serper_search.search_image.return_value = None
        bot.serper_search.last_status = "no_results"

        changed = bot.ensure_image(self.product, image_field="pending_image")

        self.assertFalse(changed)

    @override_settings(
        PRODUCT_BOT_LOCAL_IMAGE_SEARCH_ENABLED=False,
        PRODUCT_BOT_IMAGE_URL_TEMPLATE="",
        PRODUCT_BOT_GENERATE_FALLBACK_IMAGE=True,
    )
    def test_no_generated_preview_when_no_image_source(self):
        bot = ProductAssetBot()
        bot.serper_search = None
        bot.serper_search_status = "disabled"

        changed = bot.ensure_image(self.product, image_field="pending_image")

        self.assertFalse(changed)
        self.assertFalse(bool(self.product.pending_image))

    @override_settings(
        PRODUCT_BOT_LOCAL_IMAGE_SEARCH_ENABLED=False,
        PRODUCT_BOT_ALLOW_PLACEHOLDERS=False,
    )
    def test_second_serper_candidate_is_used_when_first_is_placeholder(self):
        bot = ProductAssetBot()
        bot.serper_search = MagicMock()
        bot.serper_search.search_image.return_value = "https://placehold.co/1200x1200.png"
        bot.serper_search.last_status = "ok"
        bot.serper_search.last_candidates = [
            "https://placehold.co/1200x1200.png",
            "https://cdn.example.com/image-real.jpg",
        ]

        image_url, source = bot._find_search_image(self.product)

        self.assertEqual(source, "serper")
        self.assertEqual(image_url, "https://cdn.example.com/image-real.jpg")


class GoogleImageSearchClientTests(TestCase):
    @override_settings(
        PRODUCT_BOT_GOOGLE_IMAGE_SEARCH_ENABLED=True,
        GOOGLE_CUSTOM_SEARCH_API_KEY="dummy-key",
        GOOGLE_CUSTOM_SEARCH_ENGINE_ID="dummy-engine",
        PRODUCT_BOT_GOOGLE_IMAGE_DAILY_LIMIT=10,
        PRODUCT_BOT_GOOGLE_IMAGE_NUM_MAX=10,
    )
    def test_google_num_is_capped_at_four(self):
        bot = ProductAssetBot()
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"items": [{"link": "https://img.local/google.jpg"}]}
        bot.google_search.session.get = MagicMock(return_value=mock_response)

        result = bot.google_search.search_image("cam test")

        self.assertEqual(result, "https://img.local/google.jpg")
        _, kwargs = bot.google_search.session.get.call_args
        self.assertEqual(kwargs["params"]["num"], 4)

class SerperImageSearchClientTests(TestCase):
    @override_settings(
        PRODUCT_BOT_SERPER_IMAGE_SEARCH_ENABLED=True,
        SERPER_API_KEY="dummy-key",
        PRODUCT_BOT_SERPER_IMAGE_NUM_MAX=10,
    )
    def test_serper_num_is_capped_at_four(self):
        bot = ProductAssetBot()
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"images": [{"imageUrl": "https://img.local/a.jpg"}]}
        bot.serper_search.session.post = MagicMock(return_value=mock_response)

        result = bot.serper_search.search_image("cam test")

        self.assertEqual(result, "https://img.local/a.jpg")
        _, kwargs = bot.serper_search.session.post.call_args
        self.assertEqual(kwargs["json"]["num"], 4)



class ProductImageQualityTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Reolink")
        self.category = Category.objects.create(name="Caméra")
        self.product = Product.objects.create(
            sku="IMG-001",
            manufacturer_reference="RLK-100",
            name="Caméra extérieure RLK",
            brand=self.brand,
            category=self.category,
        )
        self.bot = ProductAssetBot()
        self.bot.enable_ocr = False
        self.bot.min_image_bytes = 100

    @staticmethod
    def _build_image_bytes(size=(800, 600), color=(120, 120, 120)) -> bytes:
        image = Image.new("RGB", size, color=color)
        from io import BytesIO

        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def test_rejects_too_small_images(self):
        payload = self._build_image_bytes(size=(120, 120))
        report = self.bot._evaluate_downloaded_image(self.product, payload)

        self.assertFalse(report["valid"])
        self.assertIn("resolution insuffisante", report["reason"])

    def test_rejects_uniform_images(self):
        payload = self._build_image_bytes(size=(900, 900), color=(128, 128, 128))
        report = self.bot._evaluate_downloaded_image(self.product, payload)

        self.assertFalse(report["valid"])
        self.assertIn("uniforme", report["reason"])

    def test_accepts_detailed_images(self):
        image = Image.effect_noise((900, 900), 90).convert("RGB")
        from io import BytesIO

        buffer = BytesIO()
        image.save(buffer, format="PNG")
        report = self.bot._evaluate_downloaded_image(self.product, buffer.getvalue())

        self.assertTrue(report["valid"])
        self.assertEqual(report["reason"], "ok")


class ProductDescriptionPromptStyleTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Ubiquiti")
        self.category = Category.objects.create(name="Réseau")
        self.product = Product.objects.create(
            sku="DESC-001",
            manufacturer_reference="UBT-001",
            name="Routeur Wi-Fi Pro",
            brand=self.brand,
            category=self.category,
        )
        self.bot = ProductAssetBot()

    def test_short_description_prompt_mentions_premium_ecommerce_style(self):
        prompt = self.bot._build_short_description_prompt(self.product)

        self.assertIn("style e-commerce premium", prompt)
        self.assertIn("3 bullets maximum", prompt)
        self.assertIn("Ne cite pas de concurrents", prompt)

    def test_long_description_prompt_enforces_structured_sections(self):
        prompt = self.bot._build_long_description_prompt(self.product)

        self.assertIn("Une accroche", prompt)
        self.assertIn("Presentation", prompt)
        self.assertIn("Usages recommandes", prompt)
        self.assertIn("Points forts", prompt)
        self.assertIn("Caracteristiques techniques detaillees", prompt)
        self.assertIn("Contenu du pack", prompt)
        self.assertIn("mini FAQ", prompt)


class CategoryAutoAssignSingleProductTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Hikvision")
        self.uncategorized = Category.objects.create(name="Non classe")
        self.camera = Category.objects.create(name="Camera")
        self.switch = Category.objects.create(name="Switch")
        self.camera_product = Product.objects.create(
            sku="CAM-AI-001",
            name="Camera IP 4MP",
            manufacturer_reference="DS-2CD1000",
            brand=self.brand,
            category=self.uncategorized,
        )
        self.switch_product = Product.objects.create(
            sku="SW-AI-001",
            name="Switch PoE 8 ports",
            manufacturer_reference="SWP-8",
            brand=self.brand,
            category=self.uncategorized,
        )

    def test_run_auto_assign_categories_can_target_one_product(self):
        result = run_auto_assign_categories(
            rules_path=Path("category_rules.json"),
            apply_all=True,
            dry_run=False,
            product_ids=[self.camera_product.id],
        )

        self.assertEqual(result["evaluated"], 1)
        self.assertEqual(result["updated"], 1)

        self.camera_product.refresh_from_db()
        self.switch_product.refresh_from_db()
        self.assertEqual(self.camera_product.category, self.camera)
        self.assertEqual(self.switch_product.category, self.uncategorized)


class CategoryAutoAssignmentRuleTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Hikvision")
        self.default_category = Category.objects.create(name="Camera")

    def test_pick_best_rule_prefers_most_relevant_category(self):
        camera_rule = Rule(
            category=self.default_category,
            keywords=["camera", "camera ip", "dome"],
        )
        poe_rule = Rule(
            category=Category.objects.create(name="Switch PoE"),
            keywords=["switch", "poe", "ethernet"],
        )
        intercom_rule = Rule(
            category=Category.objects.create(name="Interphone"),
            keywords=["interphone", "visiophonie", "platine rue"],
        )

        best = _pick_best_rule(
            [camera_rule, poe_rule, intercom_rule],
            "SW-24-POE Switch ethernet manageable 24 ports",
        )

        self.assertIsNotNone(best)
        self.assertEqual(best.category.name, "Switch PoE")

    def test_pick_best_rule_uses_longer_and_multiple_matches(self):
        camera_rule = Rule(
            category=self.default_category,
            keywords=["camera", "camera ip", "dome"],
        )
        recorder_rule = Rule(
            category=Category.objects.create(name="Enregistreur"),
            keywords=["nvr", "enregistreur"],
        )

        best = _pick_best_rule(
            [camera_rule, recorder_rule],
            "NVR 8 canaux enregistreur camera ip dome",
        )

        self.assertIsNotNone(best)
        self.assertEqual(best.category.name, "Camera")


class InventoryPhysicalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="compteur", password="compteur-pass"
        )
        self.manager = get_user_model().objects.create_user(
            username="chef", password="chef-pass", is_staff=True
        )
        self.site = Site.objects.create(name="Depot Principal")
        SiteAssignment.objects.create(user=self.user, site=self.site)
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        self.brand = Brand.objects.create(name="Hikvision")
        self.category = Category.objects.create(name="Camera")
        self.other_category = Category.objects.create(name="Cablage")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_INV",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.exit_type, _ = MovementType.objects.get_or_create(
            code="VENTE_INV",
            defaults={
                "name": "Vente",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        self.adjust_plus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_PLUS",
            defaults={
                "name": "Ajustement +",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.adjust_minus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_MOINS",
            defaults={
                "name": "Ajustement -",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        self.product = Product.objects.create(
            sku="CAM-INV-1",
            name="Camera inventaire",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("1000.00"),
        )
        self.other_product = Product.objects.create(
            sku="CAB-INV-2",
            name="Cable inventaire",
            brand=self.brand,
            category=self.other_category,
            purchase_price=Decimal("500.00"),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
        )
        StockMovement.objects.create(
            product=self.other_product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=4,
        )
        self.client.force_login(self.user)

    def _start_session(self, category=None, brand=None):
        """Démarre une session (responsable), matérialise les lignes, puis
        redonne la main au compteur."""
        from .models import InventoryCountSession

        self.client.force_login(self.manager)
        data = {"action": "start"}
        if category is not None:
            data["category"] = category.pk
        if brand is not None:
            data["brand"] = brand.pk
        self.client.post(reverse("inventory:inventory_physical"), data)
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        lines = {line.product_id: line for line in session.lines.all()}
        self.client.force_login(self.user)
        return session, lines

    def test_start_requires_manager(self):
        from .models import InventoryCountSession

        response = self.client.post(
            reverse("inventory:inventory_physical"), {"action": "start"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(InventoryCountSession.objects.exists())

    def test_new_session_lines_start_uncounted(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        self.assertIsNone(line.counted_qty)
        self.assertFalse(line.is_counted)
        self.assertEqual(line.expected_qty, 10)
        self.assertEqual(line.difference, 0)

    def test_scoped_session_limits_lines_to_category(self):
        session, lines = self._start_session(category=self.category)
        self.assertIn(self.product.pk, lines)
        self.assertNotIn(self.other_product.pk, lines)
        self.assertEqual(session.category, self.category)

    def test_counter_view_is_blind(self):
        self._start_session()
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertNotContains(response, "Attendu")
        # Les pastilles écarts/démarque ne sont pas rendues pour un compteur
        # (le sélecteur reste présent dans le JS, mais pas l'élément).
        self.assertNotContains(response, "data-pill-loss>")
        self.assertNotContains(response, "data-pill-diff>")
        self.client.force_login(self.manager)
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertContains(response, "Attendu")
        self.assertContains(response, "data-pill-loss>")

    def test_ajax_save_is_blind_for_counter(self):
        session, lines = self._start_session()
        response = self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": lines[self.product.pk].pk, "counted_qty": "7"},
        )
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertNotIn("difference", payload)
        self.assertNotIn("value_loss", payload)
        self.assertEqual(payload["counted_qty"], 7)

    def test_ajax_save_updates_only_target_line(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        other = lines[self.other_product.pk]
        self.client.force_login(self.manager)
        response = self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "7"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counted_qty"], 7)
        self.assertEqual(payload["difference"], -3)
        self.assertEqual(payload["counted_count"], 1)
        line.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(line.counted_qty, 7)
        self.assertEqual(line.value_loss, Decimal("3000.00"))
        self.assertIsNone(other.counted_qty)

    def test_ajax_save_rejects_closed_session(self):
        from .models import InventoryCountSession

        session, lines = self._start_session()
        session.status = InventoryCountSession.Status.CLOSED
        session.save(update_fields=["status"])
        response = self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": lines[self.product.pk].pk, "counted_qty": "7"},
        )
        self.assertEqual(response.status_code, 409)

    def test_bulk_save_does_not_clobber_other_users_count(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        # L'utilisateur B enregistre 7 via AJAX pendant que la page de
        # l'utilisateur A affiche encore une ligne non comptée.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "7"},
        )
        # L'utilisateur A renvoie le formulaire complet : son champ est
        # inchangé (vide, témoin vide) -> la saisie de B doit survivre.
        self.client.post(
            reverse("inventory:inventory_physical"),
            {
                "action": "save",
                f"counted_{line.pk}": "",
                f"orig_{line.pk}": "",
            },
        )
        line.refresh_from_db()
        self.assertEqual(line.counted_qty, 7)

    def test_close_requires_manager(self):
        from .models import InventoryCountSession

        session, lines = self._start_session()
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.OPEN)

    def test_close_adjusts_against_live_stock(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        # Comptage : 5 pièces en rayon (écart -5 vs cliché, mais sous les
        # seuils de recomptage après recalcul sur stock réel).
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "5"},
        )
        # Une vente de 2 pièces a lieu pendant l'inventaire : stock réel 8.
        # NB : créée directement (sans passer par Sale.confirm) pour tester
        # le recalcul de clôture indépendamment de l'invalidation.
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.exit_type,
            site=self.site,
            quantity=2,
        )
        self.client.force_login(self.manager)
        response = self.client.post(
            reverse("inventory:inventory_physical"),
            {"action": "close"},
        )
        self.assertEqual(response.status_code, 302)
        line.refresh_from_db()
        # L'attendu est refigé sur le stock réel à la clôture (8), pas sur
        # le cliché d'ouverture (10) : écart -3, pas -5.
        self.assertEqual(line.expected_qty, 8)
        self.assertEqual(line.difference, -3)
        adjustment = StockMovement.objects.filter(
            product=self.product, movement_type=self.adjust_minus
        ).get()
        self.assertEqual(adjustment.quantity, 3)
        final_stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.product.pk)
            .current_stock
        )
        self.assertEqual(final_stock, 5)

    def test_close_skips_uncounted_lines(self):
        from .models import InventoryCountSession

        session, lines = self._start_session()
        counted_line = lines[self.product.pk]
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": counted_line.pk, "counted_qty": "9"},
        )
        # other_product n'est pas compté : aucun ajustement ne doit être créé.
        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)
        self.assertEqual(
            StockMovement.objects.filter(product=self.product, movement_type=self.adjust_minus).count(),
            1,
        )
        self.assertFalse(
            StockMovement.objects.filter(
                product=self.other_product,
                movement_type__code__startswith="AJUSTEMENT",
            ).exists()
        )
        other_stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.other_product.pk)
            .current_stock
        )
        self.assertEqual(other_stock, 4)

    def test_large_variance_requires_concordant_recount(self):
        from .models import InventoryCountSession

        session, lines = self._start_session()
        line = lines[self.product.pk]
        # Écart de 10 unités (stock 10, compté 0) : au-dessus du seuil.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "0"},
        )
        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        # Clôture refusée tant que la ligne n'est pas recomptée.
        self.assertEqual(session.status, InventoryCountSession.Status.OPEN)
        # Second comptage concordant : ressaisie de la même quantité.
        self.client.force_login(self.user)
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "0"},
        )
        line.refresh_from_db()
        self.assertTrue(line.verified)
        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)
        adjustment = StockMovement.objects.filter(
            product=self.product, movement_type=self.adjust_minus
        ).get()
        self.assertEqual(adjustment.quantity, 10)

    def test_changed_count_resets_verification(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "0"},
        )
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "0"},
        )
        line.refresh_from_db()
        self.assertTrue(line.verified)
        # Une nouvelle valeur annule la vérification.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "2"},
        )
        line.refresh_from_db()
        self.assertFalse(line.verified)

    def test_manual_movement_blocked_during_count(self):
        self._start_session()
        payload = {
            "product": self.product.pk,
            "movement_type": self.entry_type.pk,
            "quantity": 3,
            "movement_date": timezone.now().strftime("%Y-%m-%dT%H:%M"),
            "document_number": "REC-BLOQUE",
            "comment": "Devrait être refusé",
            "site": self.site.pk,
        }
        before = StockMovement.objects.count()
        self.client.post(reverse("inventory:record_movement"), data=payload)
        self.assertEqual(StockMovement.objects.count(), before)

    def test_sale_confirmation_invalidates_count(self):
        session, lines = self._start_session()
        line = lines[self.product.pk]
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "10"},
        )
        line.refresh_from_db()
        self.assertEqual(line.counted_qty, 10)
        customer = Customer.objects.create(name="Client Inventaire")
        sale = Sale.objects.create(
            customer=customer,
            site=self.site,
            reference="V-INV-1",
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=2,
            unit_price=Decimal("2000.00"),
        )
        invalidated = sale.confirm(site=self.site)
        self.assertIn(self.product.name, invalidated)
        line.refresh_from_db()
        # Le comptage est caduc : la ligne repasse à « non compté ».
        self.assertIsNone(line.counted_qty)
        self.assertFalse(line.verified)


class TopbarNavigationTests(TestCase):
    def setUp(self):
        self.superuser = get_user_model().objects.create_superuser(
            username="vincent", password="vincent-pass", email="v@example.com"
        )
        self.employee = get_user_model().objects.create_user(
            username="employe", password="employe-pass"
        )
        self.site, _ = Site.objects.get_or_create(name="Riviera 2")
        self.other_site, _ = Site.objects.get_or_create(name="Treichville")
        SiteAssignment.objects.create(user=self.employee, site=self.site)

    def test_superuser_sees_site_switcher(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertContains(response, 'id="nav-site-select"')
        self.assertContains(response, ">Riviera 2</option>")

    def test_assigned_superuser_defaults_to_global_view_and_sees_siteless_documents(self):
        SiteAssignment.objects.create(user=self.superuser, site=self.site)
        Sale.objects.create(reference="DEV-SANS-SITE", sale_date=timezone.now(),
                            customer_name="Client sans site", status=Sale.Status.DRAFT)
        Sale.objects.create(reference="DEV-AUTRE-SITE", sale_date=timezone.now(),
                            customer_name="Client autre site", status=Sale.Status.DRAFT,
                            site=self.other_site)
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("inventory:quotes_list"))
        self.assertIsNone(response.context["active_site"])
        self.assertContains(response, "DEV-SANS-SITE")
        self.assertContains(response, "DEV-AUTRE-SITE")
        # Un site choisi explicitement filtre toujours la liste.
        self.client.post(reverse("inventory:set_active_site"), {"site": self.site.pk})
        response = self.client.get(reverse("inventory:quotes_list"))
        self.assertEqual(response.context["active_site"], self.site)
        self.assertNotContains(response, "DEV-SANS-SITE")
        # Le retour à la vue globale montre de nouveau tout.
        self.client.post(reverse("inventory:set_active_site"), {"site": ""})
        response = self.client.get(reverse("inventory:quotes_list"))
        self.assertContains(response, "DEV-SANS-SITE")

    def _quote(self, reference, user, site=None):
        sale = Sale(reference=reference, sale_date=timezone.now(), site=site,
                    customer_name="Client", status=Sale.Status.DRAFT)
        sale._history_user = user
        sale.save()
        return sale

    def test_seller_is_the_site_or_else_the_author(self):
        self.employee.first_name, self.employee.last_name = "Alice", "Koné"
        self.employee.save(update_fields=["first_name", "last_name"])
        with_site = self._quote("DEV-AVEC-SITE", self.employee, site=self.other_site)
        by_employee = self._quote("DEV-EMPLOYE", self.employee)
        by_superuser = self._quote("DEV-SUPER", self.superuser)
        anonymous = self._quote("DEV-ANONYME", None)
        self.assertEqual(Sale.objects.get(pk=with_site.pk).seller_name, "Treichville")
        self.assertEqual(Sale.objects.get(pk=by_employee.pk).seller_name, "Alice Koné")
        self.assertEqual(Sale.objects.get(pk=by_superuser.pk).seller_name, "vincent")
        self.assertEqual(Sale.objects.get(pk=anonymous.pk).seller_name, "Label Retail")
        # Une modification par quelqu'un d'autre ne change pas le vendeur.
        by_employee._history_user = self.superuser
        by_employee.save()
        self.assertEqual(Sale.objects.get(pk=by_employee.pk).seller_name, "Alice Koné")
        self.assertIsNone(Sale.objects.get(pk=by_employee.pk).site)

        self.client.force_login(self.superuser)
        listing = self.client.get(reverse("inventory:quotes_list"))
        self.assertContains(listing, "<th>Vendeur</th>", html=True)
        self.assertContains(listing, "<td>Alice Koné</td>", html=True)
        self.assertContains(listing, "<td>Treichville</td>", html=True)
        detail = self.client.get(reverse("inventory:quote_detail", args=[by_employee.pk]))
        self.assertContains(detail, "Vendeur : Alice Koné")
        document = self.client.get(
            reverse("inventory:sale_document_preview", args=[by_employee.pk, "quote"])
        )
        self.assertContains(document, "Alice Koné")

    def test_employee_sees_own_siteless_documents_but_not_those_of_others(self):
        self._quote("DEV-A-MOI", self.employee)
        self._quote("DEV-PAS-A-MOI", self.superuser)
        self._quote("DEV-AUTRE-SITE", self.employee, site=self.other_site)
        self.client.force_login(self.employee)
        for name in ("inventory:quotes_list", "inventory:sales_list"):
            response = self.client.get(reverse(name))
            self.assertContains(response, "DEV-A-MOI")
            self.assertNotContains(response, "DEV-PAS-A-MOI")
            self.assertNotContains(response, "DEV-AUTRE-SITE")

    def test_assigned_employee_stays_on_assigned_site(self):
        Sale.objects.create(reference="DEV-SANS-SITE", sale_date=timezone.now(),
                            customer_name="Client sans site", status=Sale.Status.DRAFT)
        self.client.force_login(self.employee)
        response = self.client.get(reverse("inventory:quotes_list"))
        self.assertEqual(response.context["active_site"], self.site)
        self.assertNotContains(response, "DEV-SANS-SITE")

    def test_employee_sees_chip_not_switcher(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertNotContains(response, 'id="nav-site-select"')
        self.assertContains(response, "<span>Riviera 2</span>", html=True)

    def test_header_shows_current_user_and_personal_review_link(self):
        self.employee.first_name = "Alice"
        self.employee.last_name = "Koné"
        self.employee.save(update_fields=["first_name", "last_name"])
        Customer.objects.create(name="Client à vérifier", needs_review=True,
                                review_requested_by=self.employee)
        self.client.force_login(self.employee)
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertContains(response, '<span class="profile-name">employe</span>', html=True)
        self.assertNotContains(response, "Alice Koné")
        self.assertContains(response, reverse("inventory:customer_list") + "?review=1")
        self.assertContains(response, "1 fiche client à compléter et vérifier")
        self.assertNotContains(response, reverse("inventory:product_bot"))
        # The bell points to the existing personal filter, without clearing reminders.
        response = self.client.get(reverse("inventory:customer_list"), {"review": "1"})
        self.assertEqual([customer.name for customer in response.context["customers"]],
                         ["Client à vérifier"])

    def test_switch_site_persists_in_session(self):
        self.client.force_login(self.superuser)
        response = self.client.post(
            reverse("inventory:set_active_site"),
            {"site": self.site.pk, "next": reverse("inventory:dashboard")},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["active_site_id"], self.site.pk)
        # Le site choisi s'applique partout : l'inventaire physique ne
        # redirige plus vers la liste produits faute de site.
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Riviera 2")

    def test_switch_back_to_global_clears_session(self):
        self.client.force_login(self.superuser)
        self.client.post(reverse("inventory:set_active_site"), {"site": self.site.pk})
        self.client.post(reverse("inventory:set_active_site"), {"site": ""})
        self.assertNotIn("active_site_id", self.client.session)

    def test_switch_site_forbidden_for_non_superuser(self):
        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("inventory:set_active_site"), {"site": self.other_site.pk}
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("active_site_id", self.client.session)

    def test_switch_site_rejects_external_redirect(self):
        self.client.force_login(self.superuser)
        response = self.client.post(
            reverse("inventory:set_active_site"),
            {"site": self.site.pk, "next": "https://evil.example.com/"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("inventory:dashboard"))

    def test_logout_button_present_and_works(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertContains(response, "Déconnexion")
        response = self.client.post(reverse("logout"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("login"))
        response = self.client.get(reverse("inventory:dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)


class InventoryZeroUncountedTests(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user(
            username="chef-zero", password="chef-pass", is_staff=True
        )
        self.site = Site.objects.create(name="Depot Zero")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        self.brand = Brand.objects.create(name="Marque Zero")
        self.category = Category.objects.create(name="Categorie Zero")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_ZERO",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.adjust_minus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_MOINS",
            defaults={
                "name": "Ajustement -",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        MovementType.objects.get_or_create(
            code="AJUSTEMENT_PLUS",
            defaults={
                "name": "Ajustement +",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.counted_product = Product.objects.create(
            sku="ZERO-1",
            name="Produit compte",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("1000.00"),
        )
        self.uncounted_product = Product.objects.create(
            sku="ZERO-2",
            name="Produit oublie",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("2000.00"),
        )
        StockMovement.objects.create(
            product=self.counted_product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
        )
        StockMovement.objects.create(
            product=self.uncounted_product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=8,
        )
        self.client.force_login(self.manager)

    def _start_and_get_lines(self):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        return session, {line.product_id: line for line in session.lines.all()}

    def test_close_with_zero_uncounted_zeroes_and_adjusts(self):
        from .models import InventoryCountSession

        session, lines = self._start_and_get_lines()
        # Le premier produit est compté (10, conforme) ; le second est oublié.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": lines[self.counted_product.pk].pk, "counted_qty": "10"},
        )
        self.client.post(
            reverse("inventory:inventory_physical"),
            {"action": "close", "zero_uncounted": "1"},
        )
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)
        forgotten = lines[self.uncounted_product.pk]
        forgotten.refresh_from_db()
        # La ligne oubliée est comptée à zéro, vérifiée (décision explicite
        # du responsable, pas de blocage recomptage), écart -8.
        self.assertEqual(forgotten.counted_qty, 0)
        self.assertTrue(forgotten.verified)
        self.assertEqual(forgotten.difference, -8)
        adjustment = StockMovement.objects.filter(
            product=self.uncounted_product, movement_type=self.adjust_minus
        ).get()
        self.assertEqual(adjustment.quantity, 8)
        stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.uncounted_product.pk)
            .current_stock
        )
        self.assertEqual(stock, 0)
        # Le produit compté conforme n'est pas touché.
        counted_stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.counted_product.pk)
            .current_stock
        )
        self.assertEqual(counted_stock, 10)

    def test_close_without_option_keeps_uncounted_stock(self):
        from .models import InventoryCountSession

        session, lines = self._start_and_get_lines()
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": lines[self.counted_product.pk].pk, "counted_qty": "10"},
        )
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)
        forgotten = lines[self.uncounted_product.pk]
        forgotten.refresh_from_db()
        self.assertIsNone(forgotten.counted_qty)
        stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.uncounted_product.pk)
            .current_stock
        )
        self.assertEqual(stock, 8)

    def test_zero_uncounted_does_not_override_counted_lines(self):
        from .models import InventoryCountSession

        session, lines = self._start_and_get_lines()
        # Compté à 6 (écart -4, sous les seuils de recomptage).
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": lines[self.counted_product.pk].pk, "counted_qty": "6"},
        )
        self.client.post(
            reverse("inventory:inventory_physical"),
            {"action": "close", "zero_uncounted": "1"},
        )
        counted = lines[self.counted_product.pk]
        counted.refresh_from_db()
        self.assertEqual(counted.counted_qty, 6)
        stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.counted_product.pk)
            .current_stock
        )
        self.assertEqual(stock, 6)


class InventorySessionLifecycleTests(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user(
            username="chef-cycle", password="chef-pass", is_staff=True
        )
        self.counter = get_user_model().objects.create_user(
            username="compteur-cycle", password="compteur-pass"
        )
        self.site = Site.objects.create(name="Depot Cycle")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        SiteAssignment.objects.create(user=self.counter, site=self.site)
        self.brand = Brand.objects.create(name="Marque Cycle")
        self.category = Category.objects.create(name="Categorie Cycle")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_CYCLE",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.product = Product.objects.create(
            sku="CYCLE-1",
            name="Produit cycle",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("1000.00"),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
        )
        self.client.force_login(self.manager)

    def _start(self):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        return InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )

    def test_cancel_discards_session_without_adjustments(self):
        from .models import InventoryCountSession

        session = self._start()
        line = session.lines.get(product=self.product)
        # Un comptage avec écart est saisi, puis la session est annulée.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "2"},
        )
        response = self.client.post(
            reverse("inventory:inventory_physical"), {"action": "cancel"}
        )
        self.assertEqual(response.status_code, 302)
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CANCELLED)
        self.assertIsNotNone(session.closed_at)
        # Aucun ajustement : le stock reste à 10.
        self.assertFalse(
            StockMovement.objects.filter(
                product=self.product, movement_type__code__startswith="AJUSTEMENT"
            ).exists()
        )
        stock = (
            Product.objects.with_stock_quantity(site=self.site)
            .get(pk=self.product.pk)
            .current_stock
        )
        self.assertEqual(stock, 10)
        # La page repropose le démarrage d'une session fraîche.
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertContains(response, "Démarrer un inventaire")

    def test_cancel_requires_manager(self):
        from .models import InventoryCountSession

        session = self._start()
        self.client.force_login(self.counter)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "cancel"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.OPEN)

    def test_cancel_releases_movement_freeze(self):
        session = self._start()
        self.client.post(reverse("inventory:inventory_physical"), {"action": "cancel"})
        payload = {
            "product": self.product.pk,
            "movement_type": self.entry_type.pk,
            "quantity": 3,
            "movement_date": timezone.now().strftime("%Y-%m-%dT%H:%M"),
            "document_number": "REC-APRES-ANNULATION",
            "comment": "Doit passer",
            "site": self.site.pk,
        }
        before = StockMovement.objects.count()
        self.client.post(reverse("inventory:record_movement"), data=payload)
        self.assertEqual(StockMovement.objects.count(), before + 1)

    def test_ajax_rejects_cancelled_session(self):
        from .models import InventoryCountSession

        session = self._start()
        line = session.lines.get(product=self.product)
        session.status = InventoryCountSession.Status.CANCELLED
        session.save(update_fields=["status"])
        response = self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "5"},
        )
        self.assertEqual(response.status_code, 409)

    def test_stale_session_shows_warning(self):
        session = self._start()
        session.started_at = timezone.now() - timedelta(days=10)
        session.save(update_fields=["started_at"])
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertContains(response, "ouvert depuis 10 jours")
        self.assertContains(response, "Annuler l'inventaire")

    def test_fresh_session_has_no_warning(self):
        self._start()
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertNotContains(response, "ouvert depuis")


class InventoryLargeCatalogTests(TestCase):
    """Le formulaire d'inventaire porte 2 champs par produit : sur un gros
    catalogue, les actions de session ne doivent pas soumettre le grand
    formulaire (TooManyFieldsSent en production avec 909 produits)."""

    def setUp(self):
        self.manager = get_user_model().objects.create_user(
            username="chef-gros", password="chef-pass", is_staff=True
        )
        self.site = Site.objects.create(name="Depot Gros Catalogue")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        self.brand = Brand.objects.create(name="Marque Gros")
        self.category = Category.objects.create(name="Categorie Gros")
        Product.objects.bulk_create(
            [
                Product(
                    sku=f"GROS-{index:04d}",
                    name=f"Produit gros catalogue {index}",
                    brand=self.brand,
                    category=self.category,
                )
                for index in range(60)
            ]
        )
        self.client.force_login(self.manager)

    def test_session_action_buttons_use_light_form(self):
        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        response = self.client.get(reverse("inventory:inventory_physical"))
        content = response.content.decode()
        # Le mini-formulaire d'actions existe et les contrôles de session le
        # ciblent (2 cases + 2 boutons) : leur POST ne transporte pas les
        # champs des lignes.
        self.assertIn('id="inventory-actions-form"', content)
        self.assertEqual(content.count('form="inventory-actions-form"'), 4)

    def test_close_succeeds_with_strict_field_limit(self):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        self.assertEqual(session.lines.count(), 60)
        # Avec 60 produits, l'ancien POST global aurait porté 120+ champs.
        # Le POST de clôture n'en porte qu'une poignée : il doit passer même
        # sous une limite stricte.
        with override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=20):
            response = self.client.post(
                reverse("inventory:inventory_physical"), {"action": "close"}
            )
        self.assertEqual(response.status_code, 302)
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)


class InventoryHistoryTests(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user(
            username="chef-histo", password="chef-pass", is_staff=True
        )
        self.counter = get_user_model().objects.create_user(
            username="compteur-histo", password="compteur-pass"
        )
        self.site = Site.objects.create(name="Depot Histo")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        SiteAssignment.objects.create(user=self.counter, site=self.site)
        self.brand = Brand.objects.create(name="Marque Histo")
        self.category = Category.objects.create(name="Categorie Histo")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_HISTO",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        MovementType.objects.get_or_create(
            code="AJUSTEMENT_MOINS",
            defaults={
                "name": "Ajustement -",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        MovementType.objects.get_or_create(
            code="AJUSTEMENT_PLUS",
            defaults={
                "name": "Ajustement +",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.product = Product.objects.create(
            sku="HISTO-1",
            name="Produit histo",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("1000.00"),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
        )
        self.client.force_login(self.manager)

    def _start_count_close(self, counted="8"):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "start", "category": self.category.pk})
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        line = session.lines.get(product=self.product)
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": counted},
        )
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        return session

    def test_history_requires_manager(self):
        self.client.force_login(self.counter)
        response = self.client.get(reverse("inventory:inventory_sessions"))
        self.assertEqual(response.status_code, 302)

    def test_history_lists_closed_sessions(self):
        session = self._start_count_close()
        response = self.client.get(reverse("inventory:inventory_sessions"))
        self.assertContains(response, session.name)
        self.assertContains(response, "Clôturé")
        self.assertContains(response, "1 / 1")

    def test_detail_shows_lines_and_adjustments(self):
        session = self._start_count_close(counted="8")
        response = self.client.get(
            reverse("inventory:inventory_session_detail", args=[session.pk])
        )
        self.assertContains(response, "Produit histo")
        self.assertContains(response, "Ajustements de stock générés")
        self.assertContains(response, "Sortie -2")
        self.assertContains(response, "Recompter ce périmètre")

    def test_recount_creates_new_session_with_same_scope(self):
        from .models import InventoryCountSession

        session = self._start_count_close()
        response = self.client.post(
            reverse("inventory:inventory_session_detail", args=[session.pk]),
            {"action": "recount"},
        )
        self.assertEqual(response.status_code, 302)
        new_session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        self.assertEqual(new_session.category, self.category)
        self.assertIn("Recomptage correctif", new_session.notes)

    def test_recount_blocked_when_session_already_open(self):
        from .models import InventoryCountSession

        closed_session = self._start_count_close()
        # une nouvelle session est déjà ouverte
        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        open_count = InventoryCountSession.objects.filter(
            status=InventoryCountSession.Status.OPEN
        ).count()
        self.client.post(
            reverse("inventory:inventory_session_detail", args=[closed_session.pk]),
            {"action": "recount"},
        )
        self.assertEqual(
            InventoryCountSession.objects.filter(
                status=InventoryCountSession.Status.OPEN
            ).count(),
            open_count,
        )

    def test_multi_day_session_remains_editable_and_closable(self):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        # L'inventaire a été commencé il y a 5 jours : on peut le terminer.
        session.started_at = timezone.now() - timedelta(days=5)
        session.save(update_fields=["started_at"])
        line = session.lines.get(product=self.product)
        self.client.force_login(self.counter)
        response = self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": line.pk, "counted_qty": "10"},
        )
        self.assertEqual(response.status_code, 200)
        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        session.refresh_from_db()
        self.assertEqual(session.status, InventoryCountSession.Status.CLOSED)


class InventoryStatePersistenceTests(TestCase):
    """Le site choisi et les filtres de la page d'inventaire ne doivent plus
    revenir à l'état initial en changeant de page ou en enregistrant."""

    def setUp(self):
        self.superuser = get_user_model().objects.create_superuser(
            username="vincent-persist", password="pass", email="vp@example.com"
        )
        self.manager = get_user_model().objects.create_user(
            username="chef-persist", password="pass", is_staff=True
        )
        self.site = Site.objects.create(name="Depot Persist")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        self.brand = Brand.objects.create(name="Marque Persist")
        self.category = Category.objects.create(name="Categorie Persist")
        self.other_category = Category.objects.create(name="Autre Persist")
        self.product = Product.objects.create(
            sku="PERSIST-1",
            name="Produit persist",
            brand=self.brand,
            category=self.category,
        )

    def test_site_from_local_filter_persists_for_superuser(self):
        self.client.force_login(self.superuser)
        # Le site est choisi via un ?site= de filtre local...
        self.client.get(reverse("inventory:dashboard"), {"site": self.site.pk})
        self.assertEqual(self.client.session["active_site_id"], self.site.pk)
        # ...et l'inventaire physique s'ouvre sur ce site sans paramètre.
        response = self.client.get(reverse("inventory:inventory_physical"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Depot Persist")

    def test_explicit_global_choice_clears_persisted_site(self):
        self.client.force_login(self.superuser)
        self.client.get(reverse("inventory:dashboard"), {"site": self.site.pk})
        self.client.get(reverse("inventory:dashboard"), {"site": ""})
        self.assertNotIn("active_site_id", self.client.session)

    def test_save_redirect_preserves_filters_and_site(self):
        from .models import InventoryCountSession

        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        line = session.lines.get(product=self.product)
        url = reverse("inventory:inventory_physical") + "?uncounted_only=1&q=persist"
        response = self.client.post(
            url,
            {"action": "save", f"counted_{line.pk}": "4", f"orig_{line.pk}": ""},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("uncounted_only=1", response.url)
        self.assertIn("q=persist", response.url)

    def test_start_panel_preselects_last_scope(self):
        from .models import InventoryCountSession

        self.client.force_login(self.manager)
        # Une session sur la catégorie est démarrée puis annulée.
        self.client.post(
            reverse("inventory:inventory_physical"),
            {"action": "start", "category": self.category.pk},
        )
        self.client.post(reverse("inventory:inventory_physical"), {"action": "cancel"})
        response = self.client.get(reverse("inventory:inventory_physical"))
        content = response.content.decode()
        self.assertIn(
            f'<option value="{self.category.pk}" selected>Categorie Persist</option>',
            content,
        )
        self.assertNotIn(
            f'<option value="{self.other_category.pk}" selected>',
            content,
        )


class InventoryForceCloseTests(TestCase):
    """Dérogation responsable : clôturer malgré des lignes à recompter."""

    def setUp(self):
        self.manager = get_user_model().objects.create_user(
            username="chef-force", password="chef-pass", is_staff=True
        )
        self.site = Site.objects.create(name="Depot Force")
        SiteAssignment.objects.create(user=self.manager, site=self.site)
        self.brand = Brand.objects.create(name="Marque Force")
        self.category = Category.objects.create(name="Categorie Force")
        self.entry_type, _ = MovementType.objects.get_or_create(
            code="RECEPTION_FORCE",
            defaults={
                "name": "Réception",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.adjust_minus, _ = MovementType.objects.get_or_create(
            code="AJUSTEMENT_MOINS",
            defaults={
                "name": "Ajustement -",
                "direction": MovementType.MovementDirection.EXIT,
            },
        )
        MovementType.objects.get_or_create(
            code="AJUSTEMENT_PLUS",
            defaults={
                "name": "Ajustement +",
                "direction": MovementType.MovementDirection.ENTRY,
            },
        )
        self.product = Product.objects.create(
            sku="FORCE-1",
            name="Produit force",
            brand=self.brand,
            category=self.category,
            purchase_price=Decimal("200000.00"),
        )
        StockMovement.objects.create(
            product=self.product,
            movement_type=self.entry_type,
            site=self.site,
            quantity=10,
        )
        self.client.force_login(self.manager)
        self.client.post(reverse("inventory:inventory_physical"), {"action": "start"})
        self.client.get(reverse("inventory:inventory_physical"))
        from .models import InventoryCountSession

        self.session = InventoryCountSession.objects.get(
            site=self.site, status=InventoryCountSession.Status.OPEN
        )
        self.line = self.session.lines.get(product=self.product)
        # Écart d'1 unité mais 200 000 FCFA au prix d'achat : au-dessus du
        # seuil valeur, la ligne exige normalement un second comptage.
        self.client.post(
            reverse("inventory:inventory_physical_line"),
            {"line_id": self.line.pk, "counted_qty": "9"},
        )

    def test_close_still_blocked_without_derogation(self):
        from .models import InventoryCountSession

        self.client.post(reverse("inventory:inventory_physical"), {"action": "close"})
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, InventoryCountSession.Status.OPEN)

    def test_derogation_closes_and_applies_adjustments(self):
        from .models import InventoryCountSession

        response = self.client.post(
            reverse("inventory:inventory_physical"),
            {"action": "close", "force_recounts": "1"},
            follow=True,
        )
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, InventoryCountSession.Status.CLOSED)
        adjustment = StockMovement.objects.filter(
            product=self.product, movement_type=self.adjust_minus
        ).get()
        self.assertEqual(adjustment.quantity, 1)
        self.assertContains(response, "dérogation responsable")
