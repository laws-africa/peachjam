from django.contrib.auth.models import User
from django.test import TestCase
from guardian.shortcuts import assign_perm, remove_perm

from peachjam_subs.models import ProductOffering, Subscription
from peachjam_subs.organisations.services import organisation_service


class RetiredOfferingTests(TestCase):
    fixtures = ["tests/users", "tests/countries", "tests/products"]

    def setUp(self):
        self.user = User.objects.create_user(username="retirement-example")
        self.offering = ProductOffering.objects.get(pk=1)
        self.alternative = ProductOffering.objects.create(
            product=self.offering.product,
            pricing_plan=ProductOffering.objects.get(pk=2).pricing_plan,
        )
        self.offering.product.selectable_offerings.set(
            [self.offering, self.alternative]
        )
        assign_perm("peachjam_subs.can_subscribe", self.user, self.offering)
        assign_perm("peachjam_subs.can_subscribe", self.user, self.alternative)

    def test_retirement_blocks_public_selection_but_preserves_private_permissions(self):
        self.assertIn(
            self.offering,
            ProductOffering.product_offerings_available_to_user(self.user),
        )
        self.assertIn(
            self.offering,
            organisation_service.offerings_available_to_organisation(actor=self.user),
        )
        self.offering.product.selectable_offerings.remove(self.offering)
        self.assertNotIn(
            self.offering,
            ProductOffering.product_offerings_available_to_user(self.user),
        )
        self.assertIn(
            self.alternative,
            ProductOffering.product_offerings_available_to_user(self.user),
        )
        self.assertIn(
            self.offering,
            organisation_service.offerings_available_to_organisation(actor=self.user),
        )

        remove_perm("peachjam_subs.can_subscribe", self.user, self.offering)
        self.assertNotIn(
            self.offering,
            organisation_service.offerings_available_to_organisation(actor=self.user),
        )

    def test_cross_product_listing_is_valid_until_last_listing_is_removed(self):
        other = self.alternative.product
        self.offering.product.selectable_offerings.remove(self.offering)
        from peachjam_subs.models import Product

        other = Product.objects.create(name="Campaign listing", tier=999)
        other.selectable_offerings.add(self.offering)
        self.assertIn(
            self.offering,
            ProductOffering.product_offerings_available_to_user(self.user),
        )
        other.selectable_offerings.clear()
        self.assertNotIn(
            self.offering,
            ProductOffering.product_offerings_available_to_user(self.user),
        )

    def test_retirement_does_not_change_existing_subscription(self):
        sub = Subscription.objects.create(
            user=self.user, product_offering=self.offering, status="active"
        )
        self.offering.product.selectable_offerings.remove(self.offering)
        sub.refresh_from_db()
        self.assertEqual(self.offering.pk, sub.product_offering_id)
        self.assertEqual("active", sub.status)
