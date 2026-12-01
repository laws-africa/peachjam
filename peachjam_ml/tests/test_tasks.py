from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from background_task.models import Task
from botocore.exceptions import ClientError
from django.test import TestCase

from peachjam.models import Country, GenericDocument, Language
from peachjam_ml.models import DocumentEmbedding
from peachjam_ml.services import document_embedding_task_coordinator
from peachjam_ml.tasks import update_document_embeddings


class TestUpdateDocumentEmbeddingsTask(TestCase):
    fixtures = ["tests/countries", "tests/languages"]

    def setUp(self):
        self.document = GenericDocument.objects.create(
            jurisdiction=Country.objects.first(),
            title="Test",
            date=date.today(),
            language=Language.objects.first(),
            frbr_uri_doctype="doc",
            frbr_uri_number="test",
            frbr_uri_date="2024",
        )

    def make_client_error(self, code, retry_after=None):
        headers = {}
        if retry_after is not None:
            headers["retry-after"] = str(retry_after)
        return ClientError(
            {
                "Error": {"Code": code, "Message": code},
                "ResponseMetadata": {"HTTPHeaders": headers},
            },
            "InvokeModel",
        )

    def make_task(self, task_name, run_at, queue="peachjam", priority=0):
        return Task.objects.create(
            task_name=task_name,
            task_params="[[], {}]",
            task_hash=(task_name + str(run_at))[:40].ljust(40, "0"),
            queue=queue,
            run_at=run_at,
            priority=priority,
        )

    def test_queued_task_has_low_priority(self):
        task = update_document_embeddings(self.document.pk)

        self.assertEqual(
            update_document_embeddings.name,
            document_embedding_task_coordinator.task_name,
        )
        self.assertEqual(document_embedding_task_coordinator.priority, task.priority)
        self.assertEqual(document_embedding_task_coordinator.queue_name, task.queue)

    @patch("peachjam_ml.tasks.DocumentEmbedding.refresh_for_document_content")
    def test_throttling_rolls_back_and_postpones_embedding_tasks(self, mock_refresh):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        resume_at = now + timedelta(minutes=45)
        pending = self.make_task(
            document_embedding_task_coordinator.task_name,
            now,
        )
        unrelated = self.make_task("peachjam.tasks.rank_works", now)

        def create_embedding_then_throttle(document):
            DocumentEmbedding.objects.create(document=document)
            raise self.make_client_error("ThrottlingException")

        mock_refresh.side_effect = create_embedding_then_throttle
        with patch.object(
            document_embedding_task_coordinator,
            "get_resume_at",
            return_value=resume_at,
        ):
            update_document_embeddings.now(self.document.pk)

        self.assertFalse(
            DocumentEmbedding.objects.filter(document=self.document).exists()
        )
        pending.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(resume_at, pending.run_at)
        self.assertEqual(document_embedding_task_coordinator.priority, pending.priority)
        self.assertEqual(now, unrelated.run_at)
        self.assertEqual(0, unrelated.priority)

        retry = Task.objects.get(
            task_name=document_embedding_task_coordinator.task_name,
            task_params=f"[[{self.document.pk}], {{}}]",
        )
        self.assertEqual(resume_at, retry.run_at)
        self.assertEqual(document_embedding_task_coordinator.priority, retry.priority)

    @patch("peachjam_ml.tasks.DocumentEmbedding.refresh_for_document_content")
    def test_non_throttling_client_error_is_raised(self, mock_refresh):
        mock_refresh.side_effect = self.make_client_error("AccessDeniedException")

        with self.assertRaises(ClientError):
            update_document_embeddings.now(self.document.pk)

        self.assertFalse(
            Task.objects.filter(
                task_name=document_embedding_task_coordinator.task_name
            ).exists()
        )

    def test_retry_after_extends_cooldown(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        error = self.make_client_error("ThrottlingException", retry_after=7200)

        with (
            patch("peachjam_ml.services.random.randint", return_value=1800),
            patch("peachjam_ml.services.timezone.now", return_value=now),
        ):
            resume_at = document_embedding_task_coordinator.get_resume_at(error)

        self.assertEqual(now + timedelta(hours=2), resume_at)

    def test_does_not_bring_later_embedding_task_forward(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        resume_at = now + timedelta(minutes=45)
        later = self.make_task(
            document_embedding_task_coordinator.task_name,
            now + timedelta(hours=2),
        )

        updated = document_embedding_task_coordinator.postpone_pending_tasks(resume_at)

        later.refresh_from_db()
        self.assertEqual(0, updated)
        self.assertEqual(now + timedelta(hours=2), later.run_at)
        self.assertEqual(0, later.priority)

    def test_does_not_postpone_locked_embedding_task(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        resume_at = now + timedelta(minutes=45)
        locked = self.make_task(
            document_embedding_task_coordinator.task_name,
            now,
        )
        locked.locked_at = now
        locked.locked_by = "worker"
        locked.save(update_fields=["locked_at", "locked_by"])

        with patch("peachjam_ml.services.timezone.now", return_value=now):
            updated = document_embedding_task_coordinator.postpone_pending_tasks(
                resume_at
            )

        locked.refresh_from_db()
        self.assertEqual(0, updated)
        self.assertEqual(now, locked.run_at)
        self.assertEqual(0, locked.priority)
