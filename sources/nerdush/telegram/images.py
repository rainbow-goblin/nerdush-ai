"""Read authorized Telegram image inputs without exposing Bot API file URLs."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from telegram import Document, Message, PhotoSize

from telegram.error import TelegramError

from nerdush.images import ImageSettings, validate_image

if TYPE_CHECKING:
    from nerdush.memory.sessions import SessionRepository


def image_file(message: Message | None) -> Document | PhotoSize | None:
    """Select the largest photo variant or an image document by declared MIME."""
    photos = getattr(message, 'photo', None) or []
    if photos:
        return max(photos, key=lambda photo: photo.width * photo.height)
    document = getattr(message, 'document', None)
    if document and (getattr(document, 'mime_type', '') or '').startswith('image/'):
        return document
    return None


async def collect_images(message: Message, sessions: SessionRepository, thread_id: str,
                         policy: ImageSettings, *, include_reply: bool = True) -> list[dict]:
    """Validate and retain current/replied images with their exact message relation."""
    references = []
    messages = [(message, 'forward' if getattr(message, 'forward_origin', None) else 'current')]
    if include_reply:
        messages.append((getattr(message, 'reply_to_message', None), 'reply'))
    for source, relation in messages:
        attachment = image_file(source)
        if attachment is None:
            continue
        if not policy.enabled:
            raise ValueError('image input is disabled')
        size = getattr(attachment, 'file_size', None)
        if size is not None and size > policy.max_bytes:
            raise ValueError('image exceeds the byte limit')
        try:
            async with asyncio.timeout(policy.download_timeout_seconds):
                remote = await attachment.get_file()
                data = bytes(await remote.download_as_bytearray())
        except (TelegramError, TimeoutError):
            # Provider exceptions may include the token-bearing download URL.
            raise ValueError('image download failed') from None
        reference = await asyncio.to_thread(validate_image, data, policy,
                                           message_id=getattr(source, 'message_id', None), relation=relation)
        await sessions.save_image(thread_id, reference, data)
        references.append(reference.model_dump())
    return references
