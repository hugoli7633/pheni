"""Storage: age encryption, upload queue, ticket index (P1).

Only ciphertext produced with the representative's age *public* key may be
written to disk; the ticket index stores only sha256(ticket id) -> status.
"""

from app.storage.submit_hook import (
    AgeSubmitHook,
    StorageBackend,
    StorageConfigError,
    TicketIndexStatusLookup,
    build_storage,
    normalize_ticket_id,
)

__all__ = [
    "AgeSubmitHook",
    "StorageBackend",
    "StorageConfigError",
    "TicketIndexStatusLookup",
    "build_storage",
    "normalize_ticket_id",
]
