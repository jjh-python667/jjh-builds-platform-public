import logging

import httpx

logger = logging.getLogger(__name__)


async def notify(webhook_url, event: str, target: str):
    if not webhook_url:
        logger.info("DevPulse notification (%s)", event)
        return
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.post(str(webhook_url), json={"event": event, "target": target})
            response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("Notification failed (%s)", type(exc).__name__)
