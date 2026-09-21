"""Minimal official Bot API adapter. Explicit construction; no retries or redirects."""

import asyncio
import hashlib
import http.client
import re
import secrets
import uuid
from dataclasses import dataclass

from nerdush.contracts.base import canonical_json, strict_json

from .intake import BOT_COMMANDS, destination


class SendUnknown(RuntimeError):
    def __init__(self):
        super().__init__("telegram_result_unknown")


class SendRejected(RuntimeError):
    def __init__(self, code, retry_after=None):
        self.code, self.retry_after = code, retry_after
        super().__init__(f"telegram_rejected_{code}")


@dataclass(frozen=True)
class WirePart:
    text: str | None = None
    filename: str | None = None
    data: bytes | None = None

    def fingerprint(self):
        return hashlib.sha256(canonical_json([self.text, self.filename,
            None if self.data is None else hashlib.sha256(self.data).hexdigest()]).encode()).hexdigest()


@dataclass(frozen=True)
class ProgressHandle:
    kind: str
    identifier: int


def split_text(text):
    """Lossless plain text; conservative 4096 UTF-16 units, no codepoint cut."""
    parts, start, units = [], 0, 0
    for index, char in enumerate(text):
        width = len(char.encode("utf-16-le")) // 2
        if units + width > 4096:
            parts.append(text[start:index])
            start, units = index, 0
        units += width
    if start < len(text):
        parts.append(text[start:])
    return tuple(parts)


def multipart(fields, part):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", part.filename or "") or not isinstance(part.data, bytes):
        raise ValueError("invalid_telegram_document")
    if len(part.data) > 50_000_000:
        raise ValueError("telegram_document_exceeds_api_limit")
    boundary = "nerdush-" + uuid.uuid4().hex
    chunks = []
    for key, value in fields.items():
        body = str(value) if isinstance(value, (str, int)) else canonical_json(value)
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{body}\r\n'.encode())
    chunks.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{part.filename}"\r\nContent-Type: application/json\r\n\r\n'.encode(),
                   part.data, f"\r\n--{boundary}--\r\n".encode()))
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


class BotAPI:
    def __init__(self, *, token, policy, exchange=None):
        if not isinstance(token, str) or not re.fullmatch(str(policy.bot_id) + r":[A-Za-z0-9_-]+", token):
            raise ValueError("telegram_token_identity_mismatch")
        self._token, self.policy = token, policy
        self._exchange = exchange or self._https

    def _https(self, method, body, content_type):
        connection = http.client.HTTPSConnection("api.telegram.org", timeout=self.policy.request_timeout_seconds)
        try:
            connection.request("POST", "/bot" + self._token + "/" + method, body=body,
                               headers={"Content-Type": content_type})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    async def call(self, method, parameters, document=None):
        if method not in {"getMe", "getWebhookInfo", "getMyCommands", "setMyCommands",
                          "getUpdates", "sendMessage", "sendDocument", "sendChatAction",
                          "sendMessageDraft", "editEphemeralMessageText",
                          "deleteEphemeralMessage"}:
            raise ValueError("unsupported_telegram_method")
        if document:
            body, content_type = multipart(parameters, document)
        else:
            body, content_type = canonical_json(parameters).encode(), "application/json"
        try:
            status, data = await asyncio.wait_for(asyncio.to_thread(self._exchange, method, body, content_type),
                                                  timeout=self.policy.request_timeout_seconds)
            value = strict_json(data.decode("utf-8"))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never leak token-bearing URLs, request bodies or remote descriptions.
            raise SendUnknown() from None
        if not isinstance(value, dict):
            raise SendUnknown()
        if value.get("ok") is False:
            code = value.get("error_code")
            if type(code) is int and 400 <= code < 500 and (status == 200 or 400 <= status < 500):
                parameters = value.get("parameters")
                retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
                raise SendRejected(code, retry if type(retry) is int and retry > 0 else None)
            raise SendUnknown()
        if status != 200 or value.get("ok") is not True or "result" not in value:
            raise SendUnknown()
        return value["result"]

    async def verify_identity(self):
        """Read-only commissioning; never consume updates or alter a webhook."""
        value = await self.call("getMe", {})
        if (not isinstance(value, dict) or type(value.get("id")) is not int
                or value['id'] != self.policy.bot_id or value.get('is_bot') is not True
                or not isinstance(value.get('username'), str)):
            raise ValueError('telegram_remote_identity_mismatch')
        if self.policy.bot_username == 'pending_bot':
            self.policy = self.policy.model_copy(update={"bot_username": value["username"]})
        elif value['username'].casefold() != self.policy.bot_username.casefold():
            raise ValueError('telegram_remote_identity_mismatch')
        webhook = await self.call('getWebhookInfo', {})
        if not isinstance(webhook, dict) or webhook.get('url') != '':
            raise ValueError('telegram_polling_requires_no_webhook')

    async def ensure_commands(self):
        """Publish the single ordered command surface only when it changed."""
        desired = [{"command": command, "description": description}
                   for command, description in BOT_COMMANDS]
        current = await self.call("getMyCommands", {})
        if not isinstance(current, list):
            raise TypeError("telegram_commands_invalid")
        if current == desired:
            return False
        changed = await self.call("setMyCommands", {"commands": desired})
        if changed is not True:
            raise ValueError("telegram_commands_update_failed")
        return True

    async def resolve_identity(self):
        """Resolve the non-secret username; bot id is already bound to the token."""
        value = await self.call("getMe", {})
        if (not isinstance(value, dict) or value.get("id") != self.policy.bot_id
                or value.get("is_bot") is not True
                or not isinstance(value.get("username"), str)):
            raise ValueError("telegram_remote_identity_mismatch")
        self.policy = self.policy.model_copy(update={"bot_username": value["username"]})
        return self.policy

    async def updates(self, offset):
        value = await self.call("getUpdates", {"offset": offset, "timeout": self.policy.poll_timeout_seconds,
                                               "allowed_updates": ["message"]})
        if not isinstance(value, list) or any(not isinstance(v, dict) for v in value):
            raise SendUnknown()
        return value

    async def send(self, target, part):
        parameters = destination(target, self.policy.bot_id)
        if part.text is not None:
            if not part.text or len(split_text(part.text)) != 1 or part.data is not None:
                raise ValueError("invalid_telegram_text_part")
            parameters.update(text=part.text, link_preview_options={"is_disabled": True})
            value = await self.call("sendMessage", parameters)
        else:
            value = await self.call("sendDocument", parameters, document=part)
        if (not isinstance(value, dict) or type(value.get("message_id")) is not int or value["message_id"] <= 0
                or not isinstance(value.get("chat"), dict) or value["chat"].get("id") != parameters["chat_id"]
                or value.get("message_thread_id", 0) != parameters.get("message_thread_id", 0)):
            raise SendUnknown()
        return f"telegram:{self.policy.bot_id}:{parameters['chat_id']}:{value['message_id']}"

    async def typing(self, target):
        parameters = destination(target, self.policy.bot_id)
        parameters.pop("reply_parameters")
        parameters["action"] = "typing"
        await self.call("sendChatAction", parameters)

    async def begin_progress(self, message, text):
        if message.chat_type == "private":
            identifier = secrets.randbelow(2_147_483_646) + 1
            parameters = {"chat_id": message.chat_id, "draft_id": identifier,
                          "text": text}
            if message.topic_id is not None:
                parameters["message_thread_id"] = message.topic_id
            await self.call("sendMessageDraft", parameters)
            return ProgressHandle("draft", identifier)
        parameters = {
            "chat_id": message.chat_id,
            "ephemeral_message_parameters": {"receiver_user_id": message.user_id},
            "text": text,
            "disable_notification": True,
        }
        if message.topic_id is not None:
            parameters["message_thread_id"] = message.topic_id
        value = await self.call("sendMessage", parameters)
        identifier = value.get("ephemeral_message_id") if isinstance(value, dict) else None
        return (ProgressHandle("ephemeral", identifier)
                if type(identifier) is int and identifier > 0 else ProgressHandle("transient", 0))

    async def update_progress(self, message, handle, text):
        if handle.kind == "draft":
            parameters = {"chat_id": message.chat_id, "draft_id": handle.identifier,
                          "text": text}
            if message.topic_id is not None:
                parameters["message_thread_id"] = message.topic_id
            await self.call("sendMessageDraft", parameters)
            return True
        if handle.kind == "ephemeral":
            await self.call("editEphemeralMessageText", {
                "chat_id": message.chat_id, "receiver_user_id": message.user_id,
                "ephemeral_message_id": handle.identifier, "text": text})
            return True
        return False

    async def end_progress(self, message, handle):
        if handle.kind != "ephemeral":
            return
        await self.call("deleteEphemeralMessage", {
            "chat_id": message.chat_id, "receiver_user_id": message.user_id,
            "ephemeral_message_id": handle.identifier})
