class AIProviderUnavailable(RuntimeError):
    """Raised when an AI capability is requested without a configured provider."""


class AIContentProvider:
    """Provider-independent contract for optional AI content capabilities."""

    def draft_script(self, *, subject, topic, learning_objectives):
        raise AIProviderUnavailable(self.unavailable_message)

    def draft_lesson(self, *, subject, topic, learning_objectives):
        raise AIProviderUnavailable(self.unavailable_message)

    def generate_quiz(self, *, subject, topic, learning_objectives):
        raise AIProviderUnavailable(self.unavailable_message)

    def generate_video(self, *, script, duration_seconds=None):
        raise AIProviderUnavailable(self.unavailable_message)

    @property
    def unavailable_message(self):
        return "AI assistance is unavailable because no provider is configured."


class NoAIContentProvider(AIContentProvider):
    """Manual authoring remains available when no external provider is configured."""


def get_ai_content_provider():
    return NoAIContentProvider()


def get_lesson_draft_provider():
    """Compatibility accessor for callers that only need lesson drafting."""
    return get_ai_content_provider()
