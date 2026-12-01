import random
from datetime import timedelta

from background_task.models import Task
from botocore.exceptions import ClientError
from django.utils import timezone


class DocumentEmbeddingTaskCoordinator:
    """Coordinate priority and throttling cooldowns for document embeddings."""

    task_name = "peachjam_ml.tasks.update_document_embeddings"
    queue_name = "peachjam"
    priority = -5
    throttle_error_code = "ThrottlingException"
    minimum_cooldown = 30 * 60
    maximum_cooldown = 60 * 60

    def is_throttling_error(self, error):
        """Return whether an exception is a Bedrock throttling response."""
        return (
            isinstance(error, ClientError)
            and error.response.get("Error", {}).get("Code") == self.throttle_error_code
        )

    def get_resume_at(self, error):
        """Choose a jittered cooldown, honoring a longer Retry-After header."""
        cooldown = random.randint(self.minimum_cooldown, self.maximum_cooldown)
        retry_after = self.get_retry_after(error)
        return timezone.now() + timedelta(seconds=max(cooldown, retry_after))

    def get_retry_after(self, error):
        """Return a Retry-After duration in seconds when Bedrock provides one."""
        headers = error.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
        try:
            return int(headers.get("retry-after", 0))
        except (TypeError, ValueError):
            return 0

    def postpone_pending_tasks(self, resume_at):
        """Postpone unlocked document embedding tasks until the cooldown ends."""
        return (
            Task.objects.unlocked(timezone.now())
            .filter(
                task_name=self.task_name,
                queue=self.queue_name,
                failed_at__isnull=True,
                run_at__lt=resume_at,
            )
            .update(run_at=resume_at, priority=self.priority)
        )


document_embedding_task_coordinator = DocumentEmbeddingTaskCoordinator()
