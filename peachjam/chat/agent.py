"""
This module defines the chat helpers for document-based chats using OpenAI Agents.

# How a chat works

A single chat interaction (human question + AI reply) is a run of an agent. The agent is configured
with document-specific tools and uses a shared session to preserve conversation history.

When a chat starts, the initial prompt is fetched from Langfuse, or read from the class-level fallback,
and used as the agent instructions.
Document metadata is added to the session as a developer message to provide context for the model.

# Follow-up queries

Follow-up queries in the same chat session re-use the same session ID. The session stores all prior
messages, so the agent sees the full history without re-injecting the initial prompt or metadata.

# Tools

The agent is configured with tools. If the model decides to use a tool, the Agents runtime invokes
it and includes the result in the conversation automatically.

# Persistence

Session state is stored in the primary database via SQLAlchemySession, using the Django database
configuration. The session ID is the ChatThread UUID, so a user can resume the conversation across
requests.

# Langfuse

The module integrates with Langfuse for prompt management and observability of chat interactions.

# Configuration

The following must be configured as ENV variables:

* CHAT_ENABLED = true
* OPENAI_API_KEY
* CHAT_ASSISTANT_NAME (optional)

Langfuse is optional when ``DocumentChat.INITIAL_PROMPT`` is set by a site.
"""

import logging
import os

import lxml
from agents import Agent
from agents.extensions.memory import SQLAlchemySession
from agents.items import MessageOutputItem
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from html_to_markdown import convert as html_to_markdown
from martor.utils import markdownify
from requests import HTTPError

from ..analysis.citations import citation_analyser
from ..langfuse import PROMPT_CACHE_TTL_SECS, langfuse
from ..xmlutils import parse_html_str
from .tools import DocumentChatContext, get_citator_citations, get_tools_for_document

logger = logging.getLogger(__name__)


def get_db_url() -> str:
    db_config = settings.DATABASES["default"]
    port = db_config.get("PORT") or "5432"  # default PostgreSQL port
    return (
        f"postgresql+psycopg://{db_config['USER']}:{db_config['PASSWORD']}"
        f"@{db_config['HOST']}:{port}/{db_config['NAME']}"
    )


def get_session(thread) -> SQLAlchemySession:
    return SQLAlchemySession.from_url(
        session_id=str(thread.id),
        url=get_db_url(),
        sessions_table="openai_agent_sessions",
        messages_table="openai_agent_messages",
        create_tables=True,
        # ensure that prepared statements are not used, since they don't play well with bgbouncer
        # see https://github.com/psycopg/psycopg/issues/935
        engine_kwargs={"connect_args": {"prepare_threshold": None}},
    )


class DocumentChat:
    INITIAL_PROMPT_NAME = "chat/document/initial"
    INITIAL_PROMPT = ""
    CHAT_MODEL_NAME = settings.OPENAI_MODEL

    def __init__(self, thread):
        self.thread = thread
        self.document = thread.document
        self.user = thread.user
        self.context = DocumentChatContext(
            document_id=self.document.id,
            user_id=self.user.id,
            thread_id=str(thread.id),
        )
        self.session = get_session(thread)
        self.agent = self.build_agent()

    async def setup(self) -> None:
        """Add initial message to the session if it's empty, containing metadata about the document."""
        items = await self.session.get_items()
        if items:
            return

        metadata_items = await sync_to_async(self.build_metadata_items)()
        await self.session.add_items(metadata_items)

    def build_metadata_items(self) -> list[dict]:
        return [{"role": "developer", "content": self.doc_metadata_text()}]

    def build_agent(self) -> Agent[DocumentChatContext]:
        return Agent(
            name=os.environ.get("CHAT_ASSISTANT_NAME", "document-chat"),
            instructions=self.compile_initial_prompt(),
            tools=get_tools_for_document(self.document),
            model=self.CHAT_MODEL_NAME,
        )

    @classmethod
    def langfuse_configured(cls) -> bool:
        return all(
            (os.environ.get(name) or "").strip()
            for name in ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"]
        )

    def compile_initial_prompt(self) -> str:
        app = settings.PEACHJAM["APP_NAME"]
        variables = {"app": app, "user_name": self.user.get_full_name()}

        if self.langfuse_configured():
            prompt = langfuse.get_prompt(
                self.INITIAL_PROMPT_NAME,
                cache_ttl_seconds=PROMPT_CACHE_TTL_SECS,
                fallback=self.INITIAL_PROMPT or None,
            )
            return prompt.compile(**variables)

        if not self.INITIAL_PROMPT.strip():
            raise ImproperlyConfigured(
                "Document chat requires Langfuse credentials or a non-empty "
                "DocumentChat.INITIAL_PROMPT."
            )

        prompt = self.INITIAL_PROMPT
        for key, value in variables.items():
            prompt = prompt.replace(f"{{{{{key}}}}}", value)
        return prompt

    def doc_metadata_text(self) -> str:
        metadata = [
            f"Title: {self.document.title}",
            f"Date of this version: {self.document.date.isoformat()}",
            f"Type of document: {self.document.nature}",
        ]

        if self.document.citation and self.document.citation != self.document.title:
            metadata.append(f"Citation: {self.document.citation}")

        alternative_names = self.document.alternative_names.all()
        if alternative_names:
            metadata.append(
                "Also referred to/cited as: "
                + "; ".join(an.title for an in alternative_names)
            )

        doc_type = self.document.doc_type
        handler_name = f"doc_metadata_{doc_type}"
        handler = getattr(self, handler_name, None)
        if callable(handler):
            metadata.extend(handler())

        msg = (
            "Here is some information about the document to help answer questions:\n\n"
            + "\n".join(metadata)
        )
        return msg

    def doc_metadata_legislation(self) -> list[str]:
        metadata: list[str] = []

        if self.document.repealed:
            metadata.append("This legislation has been repealed.")
            repeal_info = self.document.metadata_json.get("repeal", None)
            if repeal_info:
                metadata.append(
                    f"Repealed on {repeal_info['date']} by {repeal_info['repealing_title']}."
                )

        if self.document.commenced:
            if self.document.metadata_json.get("commenced_in_full"):
                metadata.append(
                    f"This legislation commenced on {self.document.metadata_json['commencement_date']}. "
                    "Some provisions may have commenced after this date. "
                    "More information on commencements may be available from other tools."
                )
            else:
                metadata.append(
                    f"This legislation partially commenced on {self.document.metadata_json['commencement_date']}. "
                    "More information on commencements may be available from other tools."
                )
        else:
            metadata.append("This legislation has not yet commenced.")

        return metadata

    def doc_metadata_judgment(self) -> list[str]:
        metadata: list[str] = []

        if self.document.anonymised:
            metadata.append(
                "This judgment has anonymised to protect personal information in compliance with the law."
            )
        if self.document.court:
            metadata.append(f"Court: {self.document.court.name}")
        if self.document.judges:
            metadata.append(
                "Judges: "
                + ", ".join(judge.name for judge in self.document.judges.all())
            )
        if self.document.blurb:
            metadata.append(f"Short summary: {self.document.blurb}")
        if self.document.flynote:
            metadata.append(f"Flynote: {self.document.flynote}")
        if self.document.case_summary:
            metadata.append(f"Case summary: {self.document.case_summary}")
        if self.document.issues:
            metadata.append("Issues: \n  * " + "\n  * ".join(self.document.issues))
        if self.document.held:
            metadata.append("Held: \n  * " + "\n  * ".join(self.document.held))
        if self.document.order:
            metadata.append(f"Order: {self.document.order}")

        return metadata

    def markup_refs(self, text: str) -> str:
        """Markup refs in the AI response message."""
        if not text or len(text.strip()) <= 5:
            return text

        # parse this as markdown first and then the HTML, to prevent marking up refs inside code blocks or links
        html = parse_html_str(markdownify(text))

        # run local citation analyser
        citation_analyser.markup_html_matches(self.document.expression_uri(), html)

        # back to a string
        html = lxml.html.tostring(html, encoding="unicode")

        try:
            # run remote citation analyser
            resp = get_citator_citations(self.document.expression_frbr_uri, html=html)
            html = resp["body"]
        except HTTPError as e:
            logger.warning(f"Ignoring error calling citator API: {e}", exc_info=e)

        # turn back into markdown
        text = html_to_markdown(html)
        return text


def extract_assistant_response(result) -> dict:
    for item in reversed(result.new_items):
        if isinstance(item, MessageOutputItem):
            return {
                "id": item.raw_item.id,
                "role": "ai",
                "content": str(result.final_output or ""),
            }
