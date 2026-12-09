import logging
from datetime import timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import GET_STATE, FSMField, transition
from guardian.shortcuts import get_objects_for_user

from peachjam.models import SingletonModel
from peachjam_subs.dates import period_bounds, site_date
from peachjam_subs.lifecycle_signals import subscription_activation_check

log = logging.getLogger(__name__)


def validate_selectable_offering_catalog(product_offering_pairs):
    """Validate cross-product assumptions for user-selectable offerings."""
    entries = []
    for product, offerings in product_offering_pairs:
        offerings = list(offerings)
        offerings_by_period = {}
        for offering in offerings:
            period = offering.pricing_plan.period
            if period in offerings_by_period:
                raise ValidationError(
                    _(
                        "Product '%(product)s' has more than one selectable %(period)s offering."
                    )
                    % {"product": product.name, "period": period}
                )
            offerings_by_period[period] = offering

        monthly = offerings_by_period.get(PricingPlan.Period.MONTHLY)
        annual = offerings_by_period.get(PricingPlan.Period.ANNUALLY)
        if (
            monthly
            and annual
            and monthly.pricing_plan.price > 0
            and annual.pricing_plan.price <= monthly.pricing_plan.price
        ):
            raise ValidationError(
                _(
                    "Product '%(product)s' annual selectable price (%(annual)s) must be higher than monthly "
                    "(%(monthly)s)."
                )
                % {
                    "product": product.name,
                    "annual": annual.pricing_plan.price,
                    "monthly": monthly.pricing_plan.price,
                }
            )

        for period, offering in offerings_by_period.items():
            entries.append(
                {
                    "product_name": product.name,
                    "tier": product.tier,
                    "period": period,
                    "price": offering.pricing_plan.price,
                }
            )

    for period in PricingPlan.Period.values:
        period_entries = sorted(
            [entry for entry in entries if entry["period"] == period],
            key=lambda item: item["tier"],
        )
        prev = None
        for entry in period_entries:
            if prev and entry["price"] <= prev["price"]:
                raise ValidationError(
                    _(
                        "Selectable %(period)s pricing must increase with tier: "
                        "'%(product)s' (%(price)s) is not higher than '%(prev_product)s' (%(prev_price)s)."
                    )
                    % {
                        "period": period,
                        "product": entry["product_name"],
                        "price": entry["price"],
                        "prev_product": prev["product_name"],
                        "prev_price": prev["price"],
                    }
                )
            prev = entry


class Feature(models.Model):
    name = models.CharField(max_length=100, unique=True)
    permissions = models.ManyToManyField(Permission, blank=True)
    ordering = models.IntegerField(default=0)

    class Meta:
        ordering = ("ordering",)

    def __str__(self):
        return self.name


class Product(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, null=True)
    group = models.OneToOneField(Group, on_delete=models.CASCADE, null=True, blank=True)
    features = models.ManyToManyField(Feature, blank=True)
    key_features = models.ManyToManyField(
        Feature,
        blank=True,
        help_text="These features are highlighted in the product listing.",
        related_name="+",
    )
    selectable_offerings = models.ManyToManyField(
        "peachjam_subs.ProductOffering",
        blank=True,
        related_name="selectable_for_products",
        help_text=_(
            "Offerings explicitly available to users for this product (for example monthly and annual)."
        ),
    )
    # used to compare products
    tier = models.IntegerField(default=10)

    saved_document_limit = models.IntegerField(
        default=999999,
        help_text="The is the maximum number of documents a user can save.",
    )
    folder_limit = models.IntegerField(
        default=999999,
        help_text="The is the maximum number of folders a user can create.",
    )
    search_alert_limit = models.IntegerField(
        default=999999,
        help_text="The is the maximum number of search alerts a user can create.",
    )
    following_limit = models.IntegerField(
        default=999999,
        help_text="The is the maximum number of entities a user can follow.",
    )
    document_chat_limit = models.IntegerField(
        default=999999,
        help_text="The is the maximum number of chats per month a user can create.",
    )

    FEATURES_WITH_LIMIT = [
        "saved_document_limit",
        "folder_limit",
        "search_alert_limit",
        "following_limit",
        "document_chat_limit",
    ]

    class Meta:
        ordering = ("tier",)

    def save(self, *args, **kwargs):
        if not self.group:
            self.group, created = Group.objects.get_or_create(
                name=f"Product: {self.name}"
            )
        super().save(*args, **kwargs)

    def reset_permissions(self):
        """Ensure the group's permissions are correct."""
        if self.group:
            self.group.permissions.clear()
            for feature in self.features.all():
                self.group.permissions.add(*feature.permissions.all())

    def key_features_sorted(self):
        return self.key_features.all().order_by("ordering")

    def __str__(self):
        return self.name

    @classmethod
    def get_lowest_product_for_permission(cls, perm):
        """
        Return the best (lowest tier) product offering that includes the given permission.
        Accepts either 'app_label.codename' or just 'codename'.
        """
        # If perm looks like "app_label.codename", split it
        if "." in perm:
            app_label, codename = perm.split(".", 1)
        else:
            # Lookup the Permission by codename only (could raise MultipleObjectsReturned if not unique)
            try:
                permission = Permission.objects.get(codename=perm)
            except Permission.DoesNotExist:
                return None
            app_label, codename = permission.content_type.app_label, permission.codename

        product = (
            subscription_settings()
            .key_products.filter(
                features__permissions__content_type__app_label=app_label,
                features__permissions__codename=codename,
            )
            .order_by("tier")
            .first()
        )
        return product

    @classmethod
    def get_user_upgrade_products(cls, user, feature=None, count=None):
        """
        Return a queryset of Product objects that are upgrades for the user.
        If feature and count are given, filter upgrades to those that raise the limit.
        """
        active_subscription = Subscription.objects.active_for_user(user).first()
        products = subscription_settings().key_products.all()

        if active_subscription:
            current_tier = active_subscription.product_offering.product.tier
            products = products.filter(tier__gt=current_tier)

        if feature and count is not None:
            if feature not in cls.FEATURES_WITH_LIMIT:
                raise ValueError(f"Unknown feature: {feature}")
            products = products.filter(**{f"{feature}__gt": count})

        return products.order_by("tier")

    def get_best_available_offering_for_user(self, user):
        """Return the best available selectable offering for the user.

        If the user has a current subscription, prefer offerings with the same
        billing period, then pick the lowest-priced option (with pk as tie-breaker).
        """
        if not user:
            return self.selectable_offerings.order_by(
                "pricing_plan__price", "pk"
            ).first()

        offerings = self.get_available_offerings_for_user(user)

        current_subscription = Subscription.get_or_create_active_for_user(user)
        preferred_period = current_subscription.product_offering.pricing_plan.period
        preferred_offering = (
            offerings.filter(pricing_plan__period=preferred_period)
            .order_by("pricing_plan__price", "pk")
            .first()
        )
        if preferred_offering:
            return preferred_offering

        return offerings.order_by("pricing_plan__price", "pk").first()

    def get_available_offerings_for_user(self, user):
        return ProductOffering.product_offerings_available_to_user(user).filter(
            pk__in=self.selectable_offerings.values("pk")
        )


class PricingPlan(models.Model):
    class Period(models.TextChoices):
        ANNUALLY = "annually", _("Annually")
        MONTHLY = "monthly", _("Monthly")

    name = models.CharField(max_length=100, unique=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    period = models.CharField(max_length=50, choices=Period.choices)
    currency_symbol = models.CharField(max_length=10, blank=True, null=True)

    @property
    def period_singular(self):
        return {
            self.Period.MONTHLY: _("month"),
            self.Period.ANNUALLY: _("year"),
        }.get(self.period, "")

    @property
    def price_str(self):
        return self.format_price(self.price)

    def format_price(self, price=None):
        price = self.price if price is None else price
        if price % 1 == 0:
            # no decimals
            return f"{self.currency_symbol}{price:.0f}"
        else:
            # two decimals
            return f"{self.currency_symbol}{price:.2f}"

    def format_price_per_period(self, price=None):
        price = self.price if price is None else price
        if price:
            return f"{self.format_price(price)}/{self.period_singular}"
        return _("FREE")

    @property
    def price_per_period(self):
        return self.format_price_per_period()

    @property
    def price_per_month(self):
        if self.price:
            if self.period == self.Period.MONTHLY:
                return self.price_per_period
            if self.period == self.Period.ANNUALLY:
                monthly_price = self.price / Decimal("12")
                return f"{self.format_price(monthly_price)}/{_('month')}"
        return _("FREE")

    def relative_delta(self):
        return {
            PricingPlan.Period.MONTHLY: relativedelta(months=1),
            PricingPlan.Period.ANNUALLY: relativedelta(years=1),
        }[self.period]

    def __str__(self):
        return f"{self.name}: {self.price_per_period}"


class ProductOffering(models.Model):
    name_override = models.CharField(
        max_length=100,
        blank=True,
        help_text=_(
            "Optional name shown when purchasing this offering. Defaults to the product name."
        ),
    )
    description_override = models.TextField(
        blank=True,
        help_text=_(
            "Optional description shown when purchasing this offering. Defaults to the product description."
        ),
    )
    available_to_organisations = models.BooleanField(
        default=True,
        help_text=_(
            "Allow new organisation subscriptions and seats. Existing seats can still renew or be reduced."
        ),
    )
    allow_discounts = models.BooleanField(default=True)
    initial_period_months = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Optional first paid term in calendar months. Renewals use the pricing plan."
        ),
    )
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    pricing_plan = models.ForeignKey(PricingPlan, on_delete=models.CASCADE)

    class Meta:
        permissions = [
            ("can_subscribe", "Can subscribe to this offering"),
        ]

    def __str__(self):
        return f"{self.display_name} - {self.pricing_plan}"

    @property
    def display_name(self):
        return self.name_override or self.product.name

    @property
    def display_description(self):
        return self.description_override or self.product.description

    @classmethod
    def product_offerings_available_to_user(cls, user):
        """Return a queryset of ProductOffering objects available to the user."""
        qs = get_objects_for_user(
            user, "peachjam_subs.can_subscribe", klass=cls
        ).filter(
            # Require this offering itself to be explicitly selectable.
            selectable_for_products__isnull=False
        )
        qs = qs.exclude(
            # exclude currently active (non-trial) subscription
            pk__in=Subscription.objects.active_for_user(user)
            .filter(is_trial=False)
            .values_list("product_offering", flat=True)
        )

        return qs.distinct().order_by("-pricing_plan__price")


class SubscriptionManager(models.Manager):
    def active_for_user(self, user):
        """
        Returns the active subscription for a user, if it exists.
        """
        return self.filter(user=user, status=Subscription.Status.ACTIVE).order_by(
            "-active_at"
        )


class Subscription(models.Model):
    """A user's subscription to a product offering.

    Only one subscription can be active at a time for a user. There can be multiple pending subscriptions.

    Every day, just after midnight, the system activates subscriptions that have a start date of today. It then
    closes any active subscriptions that had an end date at or before yesterday. Because activating a new subscription
    also deactivates any existing subscription, this means that a user can be upgraded or downgraded to a different
    subscription tier by ensuring the new subscription starts the day after the old one ends.
    """

    class Status(models.TextChoices):
        """
        Flow diagrom:

        pending -> active -> closed
                -> closed
        """

        PENDING = "pending", _("Pending")
        ACTIVE = "active", _("Active")
        CLOSED = "closed", _("Closed")

    user = models.ForeignKey(
        User, related_name="subscriptions", on_delete=models.CASCADE
    )
    product_offering = models.ForeignKey(ProductOffering, on_delete=models.PROTECT)
    status = FSMField(choices=Status.choices, max_length=20, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    active_at = models.DateTimeField(null=True, blank=True)
    billing_anchor_on = models.DateField(null=True, blank=True, editable=False)
    # Exclusive boundary: the first ordinary renewal period starts on this date.
    initial_period_ends_on = models.DateField(null=True, blank=True, editable=False)
    closed_at = models.DateTimeField(null=True, blank=True)

    is_trial = models.BooleanField(
        default=False, help_text="Whether this is a trial subscription"
    )
    """ If this is a trial subscription, then trial_replaces points to the subscription it is replacing. When this trial
    ends, the replaced subscription (if any) is re-activated. """
    trial_replaces = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="trial_subscriptions",
    )

    starts_on = models.DateField(
        null=True, blank=True, help_text="Date when the subscription becomes active"
    )
    ends_on = models.DateField(
        null=True, blank=True, help_text="Date when the subscription ends"
    )

    objects = SubscriptionManager()

    def activation_block_reason(self):
        """Explain why activation must wait, or return None when it may proceed."""
        if self.starts_on is not None and self.starts_on > site_date():
            return _("The subscription start date has not arrived.")
        return next(
            (
                reason
                for _, reason in subscription_activation_check.send(
                    sender=type(self), subscription=self
                )
                if reason
            ),
            None,
        )

    def can_activate(self):
        return self.activation_block_reason() is None

    @property
    def product(self):
        return self.product_offering.product

    @property
    def is_active(self):
        return self.status == Subscription.Status.ACTIVE

    @property
    def is_pending(self):
        return self.status == Subscription.Status.PENDING

    @property
    def is_closed(self):
        return self.status == Subscription.Status.CLOSED

    def is_downgrade_to(self, product_offering):
        """Return whether an offering moves the user to a lower entitlement tier."""
        return product_offering.product.tier < self.product.tier

    @transition(
        field=status,
        source=[Status.PENDING],
        # can either go to active or remain pending, use the final status to determine
        target=GET_STATE(
            lambda self, *args, **kwargs: self.status, [Status.ACTIVE, Status.PENDING]
        ),
        conditions=[can_activate],
    )
    def activate(self, allow_trial=True):
        """Activate this subscription. This also closes any other active subscriptions for the user.

        If a trial upgrade is applicable to the user, then:

        - create a trial subscription and activate it, and link it back to this one
        - this subscription remains in pending, but `active_at` is set to now
        - the trial end date, and this subscription start date, are set appropriately
        """
        log.info(f"Activating subscription {self}")

        # ensure all other subscriptions for the user are closed
        for sub in (
            Subscription.objects.filter(
                user=self.user, status=Subscription.Status.ACTIVE
            )
            .exclude(pk=self.pk)
            .all()
        ):
            sub.close()
            if sub.is_trial and sub.trial_replaces:
                log.info(
                    f"Subscription closes {sub} which is a trial, and so also closes {sub.trial_replaces}"
                )
                if (
                    sub.trial_replaces_id != self.pk
                    and not sub.trial_replaces.is_closed
                ):
                    # the trial is being replaced by a new subscription, so close the replaced one too
                    sub.trial_replaces.close()

        # it might already be set, if there was a trial subscription, and we don't want to lose that timestamp
        self.active_at = self.active_at or timezone.now()
        self.billing_anchor_on = self.billing_anchor_on or site_date(self.active_at)

        # set up a trial if applicable
        sub_settings = subscription_settings()
        trial_offering = sub_settings.get_trial_offering(self) if allow_trial else None
        if trial_offering:
            trial = Subscription.objects.create(
                user=self.user,
                product_offering=trial_offering,
                is_trial=True,
                trial_replaces=self,
                ends_on=site_date()
                + timedelta(days=sub_settings.trial_duration_days - 1),
            )

            # set this subscription to start when the trial ends
            self.starts_on = trial.ends_on + timedelta(days=1)

            log.info(f"Created trial subscription {trial} in place of {self}")
            trial.activate()
        else:
            self.status = Subscription.Status.ACTIVE

        self.save()

        if self.status == Subscription.Status.ACTIVE:
            from peachjam_subs.limits import reconcile_user_subscription_limits

            reconcile_user_subscription_limits(self.user, self)

    @transition(
        field=status, source=[Status.ACTIVE, Status.PENDING], target=Status.CLOSED
    )
    def close(self):
        log.info(f"Closing subscription {self}")
        self.closed_at = timezone.now()
        self.status = Subscription.Status.CLOSED
        self.save()

    def period_bounds_for_date(self, date):
        """Return the start and end dates for the subscription period containing the given date."""
        anchor = self.billing_anchor_on or (
            site_date(self.active_at) if self.active_at else (self.starts_on or date)
        )
        if self.initial_period_ends_on:
            if date < self.initial_period_ends_on:
                return anchor, self.initial_period_ends_on - timedelta(days=1)
            anchor = self.initial_period_ends_on
        return period_bounds(anchor, date, self.product_offering.pricing_plan.period)

    def end_of_current_period(self):
        """Returns the last day of the current subscription period."""
        return self.period_bounds_for_date(site_date())[1]

    def start_of_current_period(self):
        """Returns the first day of the current subscription period."""
        return self.period_bounds_for_date(site_date())[0]

    def next_billing_date(self):
        """This is always two days after the end of the current period, which is one day after the start of the next
        period. This avoids issues with billing on the same day as a subscription starts or ends.
        """
        return self.end_of_current_period() + timedelta(days=2)

    def prorate(self):
        """Pro-rate this subscription for the remainder of the period, returning a (days, value) tuple describing
        the days remaining on the current subscription and the total value for those days.
        """
        # rate per day
        end_date = self.end_of_current_period()
        total_days = Decimal((end_date - self.start_of_current_period()).days + 1)
        daily_rate = self.product_offering.pricing_plan.price / total_days

        # remaining days and their value
        today = site_date()
        remaining_days = (end_date - today).days + 1  # includes today
        value = daily_rate * remaining_days

        return remaining_days, value

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.product_offering.product.group:
            if self.status == Subscription.Status.ACTIVE:
                self.product_offering.product.group.user_set.add(self.user)
            else:
                self.product_offering.product.group.user_set.remove(self.user)

    def __str__(self):
        trial = ""
        if self.is_trial:
            trial = f" (trial for {self.trial_replaces})"
        return f"Subscription<#{self.pk} ({self.status}) for {self.user.username} - {self.product_offering}{trial}>"

    @classmethod
    def get_or_create_active_for_user(cls, user):
        """
        Get the active subscription for a user, or create a new one if it doesn't exist.
        """
        subscription = cls.objects.active_for_user(user).first()
        if not subscription:
            # Create a default subscription with the default product offering
            sub_settings = subscription_settings()
            if sub_settings.default_product_offering:
                subscription = cls.objects.create(
                    user=user,
                    product_offering=sub_settings.default_product_offering,
                )
                subscription.activate()
        return subscription

    @classmethod
    def replace_user_subscription(
        cls, user, product_offering, starts_on=None, close_pending=True
    ):
        """Create a replacement subscription, closing pending replacements first."""
        if close_pending:
            for sub in cls.objects.filter(user=user, status=cls.Status.PENDING):
                log.info(
                    f"Closing pending subscription {sub} because it is being replaced by a new one"
                )
                sub.close()

        subscription = cls.objects.create(
            user=user,
            product_offering=product_offering,
            status=cls.Status.PENDING,
            starts_on=starts_on,
        )
        log.info(f"Created replacement subscription {subscription}")
        if subscription.can_activate():
            subscription.activate()
        return subscription

    @classmethod
    def update_subscriptions(cls):
        """Activate pending subscriptions and close active subscriptions as needed."""
        today = site_date()

        # Activate pending subscriptions that should be active today
        for sub in cls.objects.filter(
            status=cls.Status.PENDING, starts_on__lte=today
        ).all():
            if sub.can_activate():
                sub.activate()

        # Close active subscriptions that have ended
        for sub in cls.objects.filter(
            status__in=[cls.Status.ACTIVE, cls.Status.PENDING], ends_on__lt=today
        ).all():
            sub.close()

        # ensure all users have a subscription
        for user in User.objects.filter(subscriptions__isnull=True).all():
            cls.get_or_create_active_for_user(user)

    def check_feature_limit(self, feature: str):
        """
        Check if this subscription's user has reached the limit for a feature.
        Returns:
            {
                "reached": bool,            # True if limit is reached
                "upgrade_product": Product or None,
            }
        """
        # resolve the related manager
        manager = {
            "saved_document_limit": self.user.saved_documents.filter(
                subscription_locked_at__isnull=True
            ),
            "folder_limit": self.user.folders.filter(
                subscription_locked_at__isnull=True
            ),
            "search_alert_limit": self.user.saved_searches.filter(
                subscription_locked_at__isnull=True
            ),
            "following_limit": self.user.following.filter(
                subscription_locked_at__isnull=True,
                saved_search__isnull=True,
                saved_document__isnull=True,
            ),
        }[feature]

        count = manager.count()
        return self.get_feature_limit_status(feature, count)

    def get_feature_limit_status(self, feature, count):
        # get the configured limit for this feature, if the feature string is bad, fail
        limit = getattr(self.product_offering.product, feature)

        # within limit?
        if count < limit:
            return False, None

        # over limit → suggest upgrade
        upgrade = Product.get_user_upgrade_products(
            self.user,
            feature=feature,
            count=count,
        ).first()

        return True, upgrade


class OffboardingFeedback(models.Model):
    """A customer's stated reason for reducing their subscription or deleting an account."""

    class EventType(models.TextChoices):
        SUBSCRIPTION_DOWNGRADE = "subscription-downgrade", _("Subscription downgrade")
        ACCOUNT_DELETION = "account-deletion", _("Account deletion")

    class Reason(models.TextChoices):
        TOO_EXPENSIVE = "too-expensive", _("Too expensive")
        NOT_USING_ENOUGH = "not-using-enough", _("Not using it enough")
        MISSING_FEATURE = "missing-feature", _("Missing a feature")
        MISSING_JUDGMENTS = (
            "missing-judgments",
            _("The court judgments I need aren't available"),
        )
        MISSING_LEGISLATION = (
            "missing-legislation",
            _("The legislation I need isn't available"),
        )
        TECHNICAL_ISSUE = "technical-issue", _("Technical issue")
        SWITCHING_ALTERNATIVE = (
            "switching-alternative",
            _("Switching to an alternative"),
        )
        TEMPORARY_NEED = "temporary-need", _("Temporary need")
        OTHER = "other", _("Other")

    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="offboarding_feedback",
    )
    event_type = models.CharField(max_length=32, choices=EventType.choices)
    reason = models.CharField(max_length=32, choices=Reason.choices)
    comment = models.TextField(blank=True)
    confirmation_token = models.UUIDField(null=True, blank=True)
    current_product_offering = models.ForeignKey(
        ProductOffering,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="current_offboarding_feedback",
    )
    requested_product_offering = models.ForeignKey(
        ProductOffering,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requested_offboarding_feedback",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("user", "event_type", "confirmation_token"),
                name="unique_offboarding_feedback_confirmation",
            )
        ]

    @classmethod
    def record_downgrade(
        cls,
        user,
        current_subscription,
        requested_product_offering,
        reason,
        comment,
        confirmation_token,
    ):
        return cls.objects.get_or_create(
            user=user,
            event_type=cls.EventType.SUBSCRIPTION_DOWNGRADE,
            confirmation_token=confirmation_token,
            defaults={
                "reason": reason,
                "comment": comment,
                "current_product_offering": current_subscription.product_offering,
                "requested_product_offering": requested_product_offering,
            },
        )

    @classmethod
    def record_account_deletion(cls, reason, comment):
        return cls.objects.create(
            event_type=cls.EventType.ACCOUNT_DELETION,
            reason=reason,
            comment=comment,
        )

    def __str__(self):
        return f"{self.get_event_type_display()}: {self.get_reason_display()}"


class SubscriptionSettings(SingletonModel):
    default_product_offering = models.ForeignKey(
        ProductOffering,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Default product offering"),
    )
    key_products = models.ManyToManyField(
        Product,
        blank=True,
        help_text=_("These products are highlighted in the product listing."),
    )
    trial_product_offering = models.ForeignKey(
        ProductOffering,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_("Trial product offering"),
        help_text=_("If set, this product offering is used for trials."),
    )
    trial_duration_days = models.IntegerField(
        default=14,
        verbose_name=_("Trial duration (days)"),
        help_text=_("Number of days for the trial period."),
    )

    class Meta:
        verbose_name = "Subscription Settings"
        verbose_name_plural = verbose_name

    def get_trial_offering(self, subscription):
        """Return the trial product offering if it is applicable to the given subscription.

        A trial is applicable if:
        - this is the first paid subscription for the user (i.e. no previous active or closed subscriptions)
        - this product has a lower tier than the trial product (i.e. it would be an upgrade)
        """
        if (
            self.trial_product_offering
            and not subscription.is_trial
            and subscription.product_offering.pricing_plan.price > 0
            and self.trial_product_offering.product.tier
            > subscription.product_offering.product.tier
        ):
            # check if the user has had a previously activated, non-free subscription
            if (
                not Subscription.objects.filter(
                    user=subscription.user,
                    active_at__isnull=False,
                    product_offering__pricing_plan__price__gt=0,
                )
                .exclude(
                    pk=subscription.pk,
                    status=Subscription.Status.PENDING,
                )
                .exists()
            ):
                return self.trial_product_offering

    def __str__(self):
        return "Subscription Settings"


def subscription_settings():
    return SubscriptionSettings.load()
