import asyncio
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from asgiref.sync import async_to_sync
from django.contrib.auth.models import Permission, User
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls.base import reverse

from peachjam.chat.tools import DOCUMENT_TEXT_CHAT_MAX_LENGTH
from peachjam.models import Country, DocumentChatThread, GenericDocument, Language
from peachjam_subs.models import (
    Feature,
    Product,
    ProductOffering,
    Subscription,
    subscription_settings,
)


class TestAskAiBanner(SimpleTestCase):
    def render_banner(self, enabled, public):
        return render_to_string(
            "peachjam/document/_ask_ai_banner.html",
            {
                "PEACHJAM_JS_CONFIG": {
                    "chat": {
                        "enabled": enabled,
                        "public": public,
                        "assistantName": "AI",
                    }
                }
            },
        )

    def test_non_public_chat_still_shows_ask_ai_banner(self):
        html = self.render_banner(enabled=True, public=False)

        self.assertIn("Ask AI", html)
        self.assertIn('data-component="DocumentChatOpenButton"', html)
        self.assertNotIn("d-none", html)
        self.assertNotIn("DocumentChatBanner", html)

    def test_disabled_chat_hides_ask_ai_banner(self):
        self.assertEqual("", self.render_banner(enabled=False, public=False).strip())


class TestStartDocumentChatPermissions(TestCase):
    fixtures = ["tests/users", "tests/countries", "tests/languages", "tests/products"]

    def setUp(self):
        # Langfuse patches asyncio.run with nest_asyncio, which leaves loops open.
        # Use the standard runner so later async tests cannot reuse a stopped loop.
        self.enterContext(patch("asyncio.run", asyncio.runners.run))
        self.user = User.objects.get(pk=1)

        self.documents = [
            GenericDocument.objects.create(
                jurisdiction=Country.objects.first(),
                title=f"Test {idx}",
                date=date.today(),
                language=Language.objects.first(),
                frbr_uri_doctype="doc",
                frbr_uri_number=f"test-{idx}",
                frbr_uri_date="2024",
            )
            for idx in range(1, 4)
        ]

        self.product = Product.objects.get(pk=1)
        self.upgrade_product = Product.objects.get(pk=3)
        self.product.document_chat_limit = 2
        self.product.save()
        self.upgrade_product.document_chat_limit = 999999
        self.upgrade_product.save()

        sub_settings = subscription_settings()
        sub_settings.key_products.set([self.product, self.upgrade_product])
        sub_settings.save()

        permission = Permission.objects.get(
            content_type__app_label="peachjam",
            codename="add_documentchatthread",
        )
        feature = Feature.objects.create(name="Document chat")
        feature.permissions.add(permission)
        self.product.features.add(feature)
        self.upgrade_product.features.add(feature)
        self.product.reset_permissions()
        self.upgrade_product.reset_permissions()

        self.offering = ProductOffering.objects.get(pk=1)

    def chat_url(self, document):
        return reverse("document_chat", kwargs={"pk": document.pk})

    def activate_subscription(self, user):
        subscription = Subscription.objects.create(
            user=user,
            product_offering=self.offering,
            status=Subscription.Status.ACTIVE,
        )
        subscription.save()
        return subscription

    def test_anonymous_user_redirected_to_login(self):
        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(403, response.status_code)

    def test_authenticated_user_without_permission_gets_403(self):
        self.client.force_login(self.user)
        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(403, response.status_code)

    def test_authenticated_user_with_permission_can_start_chat(self):
        self.activate_subscription(self.user)
        self.client.force_login(self.user)
        response = self.client.post(self.chat_url(self.documents[0]))
        self.assertEqual(200, response.status_code)
        payload = response.json()
        self.assertTrue(payload.get("thread_id"))
        self.assertIn(self.upgrade_product.name, payload.get("usage_limit_html", ""))
        self.assertIn(
            f" {self.product.document_chat_limit} ", payload.get("usage_limit_html", "")
        )

    def test_authenticated_user_over_limit_gets_403(self):
        self.activate_subscription(self.user)
        self.client.force_login(self.user)

        for document in self.documents[:2]:
            DocumentChatThread.objects.create(user=self.user, core_document=document)

        response = self.client.post(self.chat_url(self.documents[2]))
        self.assertEqual(403, response.status_code)
        payload = response.json()
        self.assertIn("message_html", payload)
        self.assertIn(self.upgrade_product.name, payload["message_html"])
        self.assertIn(str(self.product.document_chat_limit), payload["message_html"])
        self.assertIn(f" {self.product.document_chat_limit} ", payload["message_html"])

    def test_usage_limit_html_in_get_when_no_thread(self):
        self.activate_subscription(self.user)
        self.client.force_login(self.user)

        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(404, response.status_code)
        payload = response.json()
        self.assertIn(self.upgrade_product.name, payload.get("usage_limit_html", ""))
        self.assertIn(
            f" {self.product.document_chat_limit} ", payload.get("usage_limit_html", "")
        )

    def test_usage_limit_html_absent_when_unlimited(self):
        self.product.document_chat_limit = 999999
        self.product.save()

        self.activate_subscription(self.user)
        self.client.force_login(self.user)

        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(404, response.status_code)
        payload = response.json()
        self.assertIsNone(payload.get("usage_limit_html"))

    def test_oversized_document_gets_403(self):
        document = self.documents[0]
        doc_content = document.get_or_create_document_content()
        doc_content.content_text = "x" * (DOCUMENT_TEXT_CHAT_MAX_LENGTH + 1)
        doc_content.save()

        self.activate_subscription(self.user)
        self.client.force_login(self.user)

        for method in [self.client.get, self.client.post]:
            response = method(self.chat_url(document))
            self.assertEqual(403, response.status_code)
            payload = response.json()
            self.assertIn("too large", payload["message_html"])

        self.assertFalse(
            DocumentChatThread.objects.filter(
                user=self.user, core_document=document
            ).exists()
        )

    def test_zero_limit_requires_upgrade_before_starting_chat(self):
        self.product.document_chat_limit = 0
        self.product.save()
        self.activate_subscription(self.user)
        self.client.force_login(self.user)

        for method in [self.client.get, self.client.post]:
            response = method(self.chat_url(self.documents[0]))
            self.assertEqual(403, response.status_code)
            html = response.json()["message_html"]
            self.assertIn("Ask AI is available with", html)
            self.assertIn(self.upgrade_product.name, html)
            self.assertNotIn("wait until next month", html)
            self.assertNotIn("0 chats", html)
            self.assertIn("no-store", response["Cache-Control"])
        self.assertFalse(self.user.chat_threads.exists())

    def test_anonymous_upgrade_prompt_skips_zero_limit_product(self):
        self.product.document_chat_limit = 0
        self.product.save()
        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(403, response.status_code)
        html = response.json()["message_html"]
        self.assertIn(self.upgrade_product.name, html)
        self.assertNotIn(self.product.name, html)
        self.assertNotIn("Create a free account", html)

    def test_downgrade_blocks_existing_chat_and_direct_stream(self):
        sub = self.activate_subscription(self.user)
        self.client.force_login(self.user)
        response = self.client.post(self.chat_url(self.documents[0]))
        self.assertEqual(200, response.status_code)
        thread_id = response.json()["thread_id"]

        free_product = Product.objects.get(pk=2)
        free_product.document_chat_limit = 0
        free_product.features.set(self.product.features.all())
        free_product.save()
        free_product.reset_permissions()
        sub.product_offering = ProductOffering.objects.get(pk=2)
        sub.save()

        for url in [
            self.chat_url(self.documents[0]),
            reverse("document_chat_stream", kwargs={"pk": thread_id})
            + "?id=test&c=Hello",
        ]:
            response = self.client.get(url)
            self.assertEqual(403, response.status_code)
            self.assertFalse(response.streaming)
            self.assertIn("Ask AI is available with", response.json()["message_html"])
        self.assertTrue(DocumentChatThread.objects.filter(pk=thread_id).exists())

    def test_positive_limit_allows_existing_chat_at_monthly_limit(self):
        self.product.document_chat_limit = 1
        self.product.save()
        self.activate_subscription(self.user)
        self.client.force_login(self.user)
        thread = DocumentChatThread.objects.create(
            user=self.user, core_document=self.documents[0]
        )
        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(200, response.status_code)
        self.assertEqual(str(thread.pk), response.json()["thread_id"])
        self.async_client.force_login(self.user)

        async def fake_stream(*args, **kwargs):
            yield "event: done\ndata: {}\n\n"

        async def get_stream():
            response = await self.async_client.get(
                reverse("document_chat_stream", kwargs={"pk": thread.pk})
                + "?id=test&c=Hello"
            )
            # Consume and close the response on the loop that created it.
            content = b"".join([chunk async for chunk in response])
            return response, content

        with patch("peachjam.views.chat.DocumentChatView.stream", new=fake_stream):
            response, content = async_to_sync(get_stream, force_new_loop=True)()

        self.assertEqual(200, response.status_code)
        self.assertTrue(response.streaming)
        self.assertTrue(response.closed)
        self.assertEqual(b"event: done\ndata: {}\n\n", content)

    def test_trial_uses_product_chat_allowance(self):
        sub = self.activate_subscription(self.user)
        sub.is_trial = True
        sub.save()
        self.client.force_login(self.user)
        response = self.client.post(self.chat_url(self.documents[0]))
        self.assertEqual(200, response.status_code)

    def test_unavailable_chat_has_no_broken_upgrade_link(self):
        self.product.document_chat_limit = 0
        self.product.save()
        self.upgrade_product.document_chat_limit = 0
        self.upgrade_product.save()
        self.activate_subscription(self.user)
        self.client.force_login(self.user)
        response = self.client.get(self.chat_url(self.documents[0]))
        self.assertEqual(403, response.status_code)
        self.assertIn("not currently available", response.json()["message_html"])

    def test_denied_chat_links_receive_permission_and_return_destination(self):
        self.product.document_chat_limit = 0
        self.product.save()
        document_url = f"http://testserver{self.documents[0].get_absolute_url()}"

        for authenticated in [False, True]:
            with self.subTest(authenticated=authenticated):
                if authenticated:
                    self.activate_subscription(self.user)
                    self.client.force_login(self.user)
                with patch(
                    "peachjam.auth.AccountAdapter.get_account_url",
                    return_value="/tracked-account/",
                ) as hook:
                    response = self.client.get(
                        self.chat_url(self.documents[0]),
                        HTTP_HX_CURRENT_URL=document_url,
                    )
                self.assertEqual(403, response.status_code)
                self.assertIn(
                    'href="/tracked-account/"', response.json()["message_html"]
                )
                subscribe = hook.call_args_list[0]
                self.assertEqual(subscribe.kwargs["action"], "subscribe")
                self.assertEqual(
                    subscribe.kwargs["permission"], "peachjam.add_documentchatthread"
                )
                self.assertEqual(
                    parse_qs(urlsplit(subscribe.args[1]).query)["next"],
                    [document_url],
                )
                if not authenticated:
                    login = hook.call_args_list[1]
                    self.assertEqual(login.kwargs["action"], "login")
                    self.assertEqual(
                        login.kwargs["permission"], "peachjam.add_documentchatthread"
                    )
                    self.assertEqual(
                        parse_qs(urlsplit(login.args[1]).query)["next"],
                        ["/tracked-account/"],
                    )

    def test_monthly_limit_link_uses_upgrade_attribution(self):
        self.activate_subscription(self.user)
        self.client.force_login(self.user)
        for document in self.documents[:2]:
            DocumentChatThread.objects.create(user=self.user, core_document=document)

        with patch(
            "peachjam.auth.AccountAdapter.get_account_url",
            side_effect=lambda request, url, **kwargs: (
                "/tracked-upgrade/" if kwargs["action"] == "upgrade" else url
            ),
        ) as hook:
            response = self.client.post(self.chat_url(self.documents[2]))
        self.assertEqual(403, response.status_code)
        self.assertIn('href="/tracked-upgrade/"', response.json()["message_html"])
        upgrade = hook.call_args_list[-1]
        self.assertEqual(upgrade.kwargs["action"], "upgrade")
        self.assertEqual(
            upgrade.kwargs["permission"], "peachjam.add_documentchatthread"
        )
