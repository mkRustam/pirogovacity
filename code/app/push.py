"""Guest push notifications.

RuStore and FCM are not wired yet. The iiko webhook calls
``notify_guest_status`` after the local order label changes. Fill this
function when push sending is added. Keep the webhook handler fast:
``concepts/webhook-limits.md`` allows 3 seconds and requires HTTP 200.
"""

from uuid import UUID


async def notify_guest_status(
    user_id: UUID,
    order_id: UUID,
    guest_status: str,
) -> None:
    """Send a status push. The stub accepts the call and does nothing."""
    return
