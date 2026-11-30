import os
from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from peachjam.chat.agent import DocumentChat


class DocumentChatPromptTest(SimpleTestCase):
    def make_chat(self):
        chat = DocumentChat.__new__(DocumentChat)
        chat.user = Mock()
        chat.user.get_full_name.return_value = "Test User"
        return chat

    def test_uses_class_prompt_without_langfuse(self):
        chat = self.make_chat()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(
                DocumentChat,
                "INITIAL_PROMPT",
                "You are helping {{user_name}} on {{app}}.",
            ),
        ):
            prompt = chat.compile_initial_prompt()

        self.assertEqual("You are helping Test User on Peachjam.", prompt)

    def test_fails_without_langfuse_or_class_prompt(self):
        chat = self.make_chat()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(DocumentChat, "INITIAL_PROMPT", ""),
            self.assertRaisesMessage(
                ImproperlyConfigured,
                "Document chat requires Langfuse credentials or a non-empty "
                "DocumentChat.INITIAL_PROMPT.",
            ),
        ):
            chat.compile_initial_prompt()

    def test_uses_langfuse_when_configured(self):
        chat = self.make_chat()
        prompt = Mock()
        prompt.compile.return_value = "Compiled prompt"
        with (
            patch.dict(
                os.environ,
                {
                    "LANGFUSE_PUBLIC_KEY": "public",
                    "LANGFUSE_SECRET_KEY": "secret",
                },
                clear=True,
            ),
            patch("peachjam.chat.agent.langfuse.get_prompt", return_value=prompt),
        ):
            compiled = chat.compile_initial_prompt()

        self.assertEqual("Compiled prompt", compiled)
        prompt.compile.assert_called_once_with(app="Peachjam", user_name="Test User")
