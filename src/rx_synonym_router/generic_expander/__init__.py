"""Order-independent brand-to-generic equivalence canonicalization with version-scoped caching."""

from .contracts import (
    CanonicalGenericGroup,
    ExpanderCacheStats,
    ExpanderPolicy,
    ExpansionCandidate,
    ExpansionResult,
)
from .service import GenericExpanderService

__all__ = [
    "CanonicalGenericGroup",
    "ExpanderCacheStats",
    "ExpanderPolicy",
    "ExpansionCandidate",
    "ExpansionResult",
    "GenericExpanderService",
]
