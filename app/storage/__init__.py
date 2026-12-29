"""Storage: opinion outbox, feedback queue, ticket index (P1).

Only summaries the member confirmed are written to disk, as plaintext items
with a fixed set of fields; the ticket index stores only sha256(ticket id) ->
status.
"""

from app.storage.submit_hook import (
    OutboxSubmitHook,
    StorageBackend,
    StorageConfigError,
    TicketIndexStatusLookup,
    build_storage,
    normalize_ticket_id,
)

__all__ = [
    "OutboxSubmitHook",
    "StorageBackend",
    "StorageConfigError",
    "TicketIndexStatusLookup",
    "build_storage",
    "normalize_ticket_id",
]
