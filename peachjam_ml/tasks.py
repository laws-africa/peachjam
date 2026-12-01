import logging

from background_task import background
from botocore.exceptions import ClientError
from django.db import transaction

from peachjam.logging import log_context
from peachjam.models import CoreDocument
from peachjam_ml.models import DocumentEmbedding
from peachjam_ml.services import document_embedding_task_coordinator

log = logging.getLogger(__name__)


@background(
    queue="peachjam",
    remove_existing_tasks=True,
    schedule={"priority": document_embedding_task_coordinator.priority},
)
def update_document_embeddings(document_id):
    try:
        with transaction.atomic():
            log.info(f"Updating document embeddings for document {document_id}")

            document = CoreDocument.objects.filter(pk=document_id).first()
            if not document:
                log.info(f"No document with id {document_id} exists, ignoring.")
                return

            with log_context(frbr_uri=document.expression_frbr_uri):
                DocumentEmbedding.refresh_for_document_content(document)
                log.info("Done")
    except ClientError as error:
        if not document_embedding_task_coordinator.is_throttling_error(error):
            raise

        resume_at = document_embedding_task_coordinator.get_resume_at(error)
        postponed_count = document_embedding_task_coordinator.postpone_pending_tasks(
            resume_at
        )
        update_document_embeddings(
            document_id,
            schedule={
                "run_at": resume_at,
                "priority": document_embedding_task_coordinator.priority,
            },
        )
        log.warning(
            "Bedrock throttled document embeddings; postponed %s pending tasks "
            "until %s and requeued document %s",
            postponed_count,
            resume_at,
            document_id,
        )


@background(queue="peachjam", remove_existing_tasks=True)
@transaction.atomic
def update_summary_embeddings(document_id):
    log.info(f"Updating summary embeddings for document {document_id}")

    document = CoreDocument.objects.filter(pk=document_id).first()
    if not document:
        log.info(f"No document with id {document_id} exists, ignoring.")
        return

    with log_context(frbr_uri=document.expression_frbr_uri):
        DocumentEmbedding.refresh_for_document_summary(document)
        log.info("Done")
