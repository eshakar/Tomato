"""Provider names, exactly as X-Tomato-Chaos and GET /api/eval/providers spell them.

The list does not depend on credentials: real mode refuses to start the gateway unless every
provider here has a key, and fixture mode will supply a labelled adapter for each (Phase 02).
"""

from enum import StrEnum


class ProviderName(StrEnum):
    OPENAI = "openai"
    GEMINI = "gemini"
