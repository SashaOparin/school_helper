"""Adapt MAX messages to the update and bot interfaces used by the school handlers."""

import asyncio
from collections import OrderedDict
from itertools import count
import html
import json
import logging
import mimetypes
from pathlib import PurePosixPath
import re
import time
from urllib.parse import quote, urlsplit

import httpx
from aiohttp import ClientError
from maxapi.enums.parse_mode import TextFormat
from maxapi.enums.upload_type import UploadType
from maxapi.exceptions.max import InvalidToken, MaxApiError, MaxConnection, MaxUploadFileFailed
from maxapi.types.attachments.attachment import Attachment
from maxapi.types.command import BotCommand
from maxapi.types.input_media import InputMedia, InputMediaBuffer
from maxapi.types.message import NewMessageLink
from telegram import Update
from telegram.error import BadRequest, NetworkError
from telegram.request import BaseRequest

logger = logging.getLogger(__name__)
COMMAND = re.compile(r"^/[a-zA-Z0-9_]+(?:@[a-zA-Z0-9_]+)?(?=\s|$)")
START_PAYLOAD = re.compile(r"[a-zA-Z0-9_-]{1,128}")
MEDIA_LIMITS = {"image": 20 * 1024**2, "file": 20 * 1024**2, "audio": 5_000_000}
# maxapi отклоняет len(text) >= 4000, поэтому режем с запасом.
MAX_TEXT_LIMIT = 3900
# В одном диалоге MAX допускает не больше 2 сообщений в секунду.
MIN_SEND_INTERVAL = 0.55
MAX_HTML_TAGS = {
    "b", "strong", "i", "em", "ins", "u", "s", "del", "code", "pre",
    "a", "mark", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
}
_TAG_RE = re.compile(r"<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)([^>]*)>")
_BR_RE = re.compile(r"<br\s*/?>|</p\s*>|</div\s*>", re.IGNORECASE)
_HTML_ANY_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")


class _MaxRejected(Exception):
    """MAX отклонил сообщение/правку: стоит повторить проще или новым сообщением."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


def _api_error_text(raw) -> str:
    if isinstance(raw, dict):
        code = raw.get("code")
        message = raw.get("message") or raw.get("error") or ""
        text = f"{code}: {message}" if code else str(message)
    else:
        text = str(raw or "")
    text = " ".join(text.split())
    return text[:200] or "MAX API error"


def max_html(text: str) -> str:
    """Привести Telegram HTML к подмножеству тегов MAX и экранировать голые '<'."""
    value = _BR_RE.sub("\n", str(text or ""))
    placeholders: list[str] = []

    def keep(match: re.Match) -> str:
        closing, name, attrs = match.group(1), match.group(2).lower(), match.group(3)
        if name not in MAX_HTML_TAGS:
            return ""
        if name == "a" and not closing and "href" not in attrs.lower():
            return ""
        placeholders.append(f"<{ '/' if closing else '' }{name}{attrs if not closing else ''}>")
        return f"\x00{len(placeholders) - 1}\x00"

    protected = _TAG_RE.sub(keep, value).replace("<", "&lt;")
    for index, tag in enumerate(placeholders):
        protected = protected.replace(f"\x00{index}\x00", tag)
    return protected


def plain_text(text: str) -> str:
    value = _BR_RE.sub("\n", str(text or ""))
    return html.unescape(_HTML_ANY_TAG_RE.sub("", value))


def split_text(text: str, limit: int = MAX_TEXT_LIMIT) -> list[str]:
    text = str(text or "")
    if not text:
        return []
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", " "):
            cut = window.rfind(sep)
            if cut >= limit // 2:
                cut += len(sep)
                break
        else:
            cut = limit
        chunk = rest[:cut].rstrip()
        if not chunk:
            chunk = rest[:limit]
            cut = limit
        parts.append(chunk)
        rest = rest[cut:].lstrip()
    if rest:
        parts.append(rest)
    return parts


def _recipient_key(recipient: dict) -> tuple:
    if "user_id" in recipient:
        return ("user", recipient["user_id"])
    return ("chat", recipient.get("chat_id"))


def _raw_retry_after(raw, default: float = 3.0) -> float:
    if isinstance(raw, dict):
        payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
        for key in ("retry_after", "retryAfter"):
            value = raw.get(key) or payload.get(key)
            try:
                if value is not None:
                    return max(1.0, min(float(value), 30.0))
            except (TypeError, ValueError):
                pass
    return default


def max_account_id(user_id):
    """Reserve negative account IDs for MAX in the shared SQLite database."""
    if user_id <= 0:
        raise ValueError("Invalid MAX account ID")
    return -user_id


def _user(user):
    return {
        "id": max_account_id(user["user_id"]),
        "first_name": user.get("first_name") or user.get("name") or "Ученик",
        "last_name": user.get("last_name"),
        "username": user.get("username"),
        "is_bot": user.get("is_bot", False),
    }


def _chat(user_id, recipient):
    if (recipient or {}).get("chat_type") == "chat":
        return {"id": abs(recipient["chat_id"]), "type": "group"}
    return {"id": user_id, "type": "private"}


def _keyboard(markup):
    rows = []
    for row in (markup or {}).get("inline_keyboard", ()):
        buttons = []
        for button in row:
            if "callback_data" in button:
                button_data = {"type": "callback", "payload": str(button["callback_data"])}
                intent = {"success": "positive", "danger": "negative"}.get(button.get("style"))
                if intent:
                    button_data["intent"] = intent
            elif "url" in button:
                button_data = {"type": "link", "url": button["url"]}
            else:
                continue
            buttons.append({"text": button["text"], **button_data})
        if buttons:
            rows.append(buttons)
    if not rows:
        return []
    return [Attachment.model_validate({"type": "inline_keyboard", "payload": {"buttons": rows}})]


class MaxTransport(BaseRequest):
    """Translate the Bot API calls made by shared handlers into MAX SDK calls."""

    def __init__(self, bot):
        self.max = bot
        self._counter = count(1)
        self._update_ids = count(1)
        self._message_ids = {}
        self._messages = OrderedDict()
        self._media = OrderedDict()
        self._group_ids = {}
        self._me = None
        self._http = None
        self._send_lock = asyncio.Lock()
        self._next_send_at = {}

    @property
    def read_timeout(self):
        return 30

    async def initialize(self):
        self._http = httpx.AsyncClient(timeout=self.read_timeout, trust_env=False, follow_redirects=True)

    async def shutdown(self):
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _throttle(self, recipient: dict) -> None:
        key = _recipient_key(recipient)
        async with self._send_lock:
            now = time.monotonic()
            scheduled = max(now, self._next_send_at.get(key, 0.0))
            self._next_send_at[key] = scheduled + MIN_SEND_INTERVAL
            if len(self._next_send_at) > 4096:
                for old_key in list(self._next_send_at)[:2048]:
                    self._next_send_at.pop(old_key, None)
        delay = scheduled - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    async def _send_max(self, recipient: dict, **kwargs):
        """send_message с троттлингом MAX и повтором при HTTP 429 (до 3 попыток)."""
        kwargs.setdefault("sleep_after_input_media", True)
        for attempt in range(3):
            await self._throttle(recipient)
            try:
                sent = await self.max.send_message(**recipient, **kwargs)
            except MaxApiError as error:
                if error.code == 429 and attempt < 2:
                    delay = _raw_retry_after(error.raw, default=3.0)
                    logger.warning("MAX rate limit (429) на sendMessage, пауза %.1f с", delay)
                    await asyncio.sleep(delay)
                    continue
                raise
            break
        if sent is None or getattr(sent, "message", None) is None or sent.message.body is None:
            raise _MaxRejected("MAX: сообщение не отправлено", 400)
        return sent

    def _message_result(self, sent, chat_id: int, chat_type: str = "private") -> dict:
        chat = {"id": chat_id, "type": chat_type}
        body = sent.message.body.model_dump()
        return self._base_message(body, self._me, chat, sent.message.timestamp)

    async def _edit_max(self, mid: str, text, attachments, format_):
        try:
            result = await self.max.edit_message(
                mid, text=text, attachments=attachments, format=format_
            )
        except MaxApiError as error:
            detail = _api_error_text(error.raw)
            if error.code >= 500 or error.code == 429:
                raise _MaxRejected(detail or "MAX: временная ошибка правки", 502) from error
            raise _MaxRejected(detail, 400) from error
        except RuntimeError as error:
            raise _MaxRejected(str(error) or "Не удалось отредактировать сообщение", 400) from error
        except ValueError as error:
            raise _MaxRejected(str(error) or "Недопустимые параметры правки", 400) from error
        if result is None:
            raise _MaxRejected("MAX: сообщение не удалось обновить", 400)
        if not getattr(result, "success", False):
            detail = getattr(result, "message", None) or "MAX: сообщение не удалось обновить"
            if "not modified" in str(detail).lower() or "не измен" in str(detail).lower():
                return True
            raise _MaxRejected(str(detail)[:200], 400)
        return True

    def _message_id(self, mid):
        if mid is None:
            return 0
        if mid in self._message_ids:
            message_id = self._message_ids[mid]
            self._messages.move_to_end(message_id)
            return message_id
        message_id = next(self._counter)
        self._messages[message_id] = mid
        self._message_ids[mid] = message_id
        if len(self._messages) > 8192:
            _, expired = self._messages.popitem(last=False)
            del self._message_ids[expired]
        return message_id

    def _chat_for(self, user_id, recipient):
        chat = _chat(user_id, recipient)
        if chat["type"] == "group":
            self._group_ids[chat["id"]] = recipient["chat_id"]
        return chat

    def _base_message(self, body, sender, chat, timestamp):
        message = {
            "message_id": self._message_id(body.get("mid")),
            "date": timestamp // 1000,
            "from": sender,
            "chat": chat,
        }
        if body.get("text") is not None:
            message["text"] = body["text"]
            command = COMMAND.match(body["text"])
            if command:
                message["entities"] = [
                    {"type": "bot_command", "offset": 0, "length": command.end()}
                ]
        return message

    def _attachment(self, attachment):
        kind = attachment.get("type")
        payload = attachment.get("payload") or {}
        url = urlsplit(payload.get("url") or "")
        if kind not in MEDIA_LIMITS or url.scheme != "https" or not url.hostname:
            return {}
        filename = attachment.get("filename") or payload.get("filename") or ""
        filename = PurePosixPath(filename or url.path).name
        mime_type = attachment.get("mime_type") or mimetypes.guess_type(filename)[0]
        if kind == "audio" and PurePosixPath(filename).suffix.lower() not in {
            ".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".webm",
        }:
            filename = "voice.ogg"
        file_id = str(next(self._counter))
        size = attachment.get("size", payload.get("size"))
        self._media[file_id] = (url.geturl(), filename, size, MEDIA_LIMITS[kind])
        if len(self._media) > 4096:
            self._media.popitem(last=False)
        file = {"file_id": file_id, "file_unique_id": file_id, "file_size": size}
        if kind == "image":
            return {"photo": [{**file, "width": 0, "height": 0}]}
        if kind == "audio":
            duration = attachment.get("duration", payload.get("duration")) or 0
            return {"voice": {**file, "duration": duration, "mime_type": mime_type}}
        return {"document": {**file, "file_name": filename, "mime_type": mime_type}}

    def updates(self, event, ptb_bot):
        """One MAX message can contain several photos or files."""
        kind = event["update_type"]
        timestamp = event["timestamp"]
        if kind == "bot_started":
            user = _user(event["user"])
            chat = _chat(user["id"], {})
            payload = event.get("payload") or ""
            text = f"/start {payload}" if START_PAYLOAD.fullmatch(payload) else "/start"
            message = self._base_message({"text": text}, user, chat, timestamp)
            yield Update.de_json({"update_id": next(self._update_ids), "message": message}, ptb_bot)
            return

        raw_message = event.get("message") or {}
        body = raw_message.get("body")
        if not body:
            return
        if kind == "message_callback":
            callback = event.get("callback") or {}
            if not callback.get("user") or "callback_id" not in callback:
                return
            user = _user(callback["user"])
            chat = self._chat_for(user["id"], raw_message.get("recipient") or {})
            sender = _user(raw_message["sender"]) if raw_message.get("sender") else self._me
            message = self._base_message(body, sender, chat, raw_message.get("timestamp", timestamp))
            query = {
                "id": callback["callback_id"], "from": user, "message": message,
                "chat_instance": str(chat["id"]), "data": callback.get("payload") or "",
            }
            yield Update.de_json(
                {"update_id": next(self._update_ids), "callback_query": query}, ptb_bot
            )
        elif kind == "message_created" and raw_message.get("sender"):
            user = _user(raw_message["sender"])
            if user["is_bot"]:
                return
            chat = self._chat_for(user["id"], raw_message.get("recipient") or {})
            message = self._base_message(body, user, chat, raw_message.get("timestamp", timestamp))
            media = [self._attachment(item) for item in body.get("attachments") or ()]
            media = [item for item in media if item]
            for item in media or [{}]:
                yield Update.de_json(
                    {"update_id": next(self._update_ids), "message": {**message, **item}},
                    ptb_bot,
                )

    async def _download(self, file_id):
        url, _, _, limit = self._media[file_id]
        data = bytearray()
        try:
            async with self._http.stream("GET", url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise BadRequest("Вложение превышает допустимый размер")
                    data.extend(chunk)
        except httpx.HTTPError:
            raise NetworkError("MAX: вложение недоступно") from None
        return bytes(data)

    async def do_request(self, url, method, request_data=None, **timeouts):
        parts = urlsplit(url).path.split("/")
        endpoint = parts[-1]
        try:
            if "file" in parts:
                return 200, await self._download(parts[-2])
            params = request_data.parameters if request_data else {}
            files = request_data.multipart_data if request_data else {}
            result = await self._call(endpoint, params, files)
        except BadRequest as error:
            return 400, json.dumps(
                {"ok": False, "description": str(error)[:200] or "Bad request"},
                ensure_ascii=False,
            ).encode()
        except _MaxRejected as error:
            code = error.code if error.code in (400, 429, 502) else 400
            payload = {"ok": False, "description": str(error)[:200] or "MAX request rejected"}
            if code == 429:
                payload["parameters"] = {"retry_after": 3}
            return code, json.dumps(payload, ensure_ascii=False).encode()
        except KeyError:
            return 400, b'{"ok":false,"description":"MAX: object unavailable"}'
        except InvalidToken:
            return 401, b'{"ok":false,"description":"MAX bot authentication failed"}'
        except ValueError:
            logger.warning("MAX rejected parameters for %s (ValueError)", endpoint)
            return 400, json.dumps(
                {"ok": False, "description": "MAX: недопустимые параметры сообщения"},
                ensure_ascii=False,
            ).encode()
        except MaxApiError as error:
            logger.warning("MAX rejected %s (HTTP %s): %s", endpoint, error.code, _api_error_text(error.raw))
            if error.code == 429:
                return 429, json.dumps(
                    {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 3}}
                ).encode()
            status = 400 if 400 <= int(error.code) < 500 else 502
            return status, json.dumps(
                {"ok": False, "description": _api_error_text(error.raw) or "MAX API rejected the request"},
                ensure_ascii=False,
            ).encode()
        except (ClientError, MaxConnection, MaxUploadFileFailed, TimeoutError):
            raise NetworkError("MAX: ошибка подключения") from None
        except Exception as error:  # noqa: BLE001 — не давать сырому исключению SDK уходить в молчание
            logger.warning("MAX %s failed with %s: %s", endpoint, type(error).__name__, str(error)[:200])
            status = 502 if endpoint in {"getMe", "getFile", "setMyCommands"} else 400
            return status, b'{"ok":false,"description":"MAX: operation failed"}'
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def _recipient(self, chat_id: int) -> dict:
        if chat_id < 0:
            return {"user_id": -chat_id}
        return {"chat_id": self._group_ids[chat_id]}

    def _chat_type(self, chat_id: int) -> str:
        return "private" if chat_id < 0 else "group"

    async def _call(self, endpoint, params, files):
        if endpoint == "getMe":
            if self._me is None:
                self._me = _user((await self.max.get_me()).model_dump())
            return self._me
        if endpoint == "setMyCommands":
            commands = [
                BotCommand(name=command["command"], description=command["description"])
                for command in params["commands"]
            ]
            try:
                await self.max.set_my_commands(*commands)
            except MaxApiError as error:
                if error.code not in {404, 405}:
                    raise
                logger.warning("MAX: список команд настраивается в кабинете бота")
            return True
        if endpoint == "answerCallbackQuery":
            text = params.get("text")
            notification = str(text)[:200] if text else "…"
            try:
                answer = await self.max.send_callback(
                    params["callback_query_id"], notification=notification
                )
            except MaxApiError as error:
                if 400 <= int(error.code) < 500:
                    logger.warning(
                        "MAX answerCallbackQuery rejected (HTTP %s): %s",
                        error.code,
                        _api_error_text(error.raw),
                    )
                    return False
                raise
            return bool(getattr(answer, "success", False))
        if endpoint == "getFile":
            file_id = params["file_id"]
            _, filename, size, _ = self._media[file_id]
            return {
                "file_id": file_id, "file_unique_id": file_id, "file_size": size,
                "file_path": f"{file_id}/{quote(filename or 'attachment')}",
            }
        if endpoint == "deleteMessage":
            mid = self._messages.get(params["message_id"])
            if not mid:
                return False
            try:
                deleted = await self.max.delete_message(mid)
            except MaxApiError as error:
                if error.code in (403, 404):
                    return False
                raise
            return bool(getattr(deleted, "success", False))

        attachments = _keyboard(params.get("reply_markup"))
        is_html = params.get("parse_mode") == "HTML"
        format_ = TextFormat.HTML if is_html else None

        if endpoint in {"editMessageText", "editMessageReplyMarkup"}:
            mid = self._messages.get(params["message_id"])
            if not mid:
                raise BadRequest("MAX: сообщение не найдено для правки")
            text = params.get("text")
            if endpoint == "editMessageReplyMarkup":
                try:
                    return await self._edit_max(mid, text, attachments, format_)
                except _MaxRejected as error:
                    raise BadRequest(str(error)[:200] or "MAX: правка отклонена") from error
            raw_text = text or ""
            chunks = split_text(max_html(raw_text) if is_html else raw_text)
            if not chunks:
                raise BadRequest("MAX: пустой текст сообщения")
            used_html = format_
            try:
                await self._edit_max(mid, chunks[0], attachments if len(chunks) == 1 else [], used_html)
            except _MaxRejected as error:
                if error.code != 400 or not is_html:
                    raise BadRequest(str(error)[:200] or "MAX: правка отклонена") from error
                plain_chunks = split_text(plain_text(raw_text)) or [plain_text(raw_text)[:MAX_TEXT_LIMIT]]
                first_markup = attachments if len(plain_chunks) == 1 else []
                await self._edit_max(mid, plain_chunks[0], first_markup, None)
                chunks = plain_chunks
                used_html = None
            recipient = self._recipient(params["chat_id"])
            for index, chunk in enumerate(chunks[1:], start=1):
                markup = attachments if index == len(chunks) - 1 else []
                try:
                    await self._send_max(recipient, text=chunk, attachments=markup, format=used_html)
                except (ValueError, MaxApiError) as error:
                    if isinstance(error, MaxApiError) and error.code >= 500 and error.code != 429:
                        raise
                    await self._send_max(
                        recipient, text=plain_text(chunk)[:MAX_TEXT_LIMIT],
                        attachments=markup, format=None,
                    )
            return True

        if endpoint == "sendMediaGroup":
            return await self._send_media_group(params, files)

        if endpoint not in {"sendMessage", "sendPhoto"}:
            raise BadRequest(f"MAX: операция {endpoint} не поддерживается")
        chat_id = params["chat_id"]
        recipient = self._recipient(chat_id)
        chat_type = self._chat_type(chat_id)
        link = None
        reply = params.get("reply_parameters") or {}
        mid = self._messages.get(reply.get("message_id"))
        if mid:
            link = NewMessageLink(type="reply", mid=mid)
        notify = not params.get("disable_notification", False)
        disable_preview = (params.get("link_preview_options") or {}).get("is_disabled")

        if endpoint == "sendPhoto":
            photo_attachments = list(attachments)
            if files:
                filename, data, _ = next(iter(files.values()))
                photo_attachments.insert(0, InputMediaBuffer(data, filename, UploadType.IMAGE))
            else:
                photo_attachments.insert(
                    0, InputMedia(str(params["photo"]).removeprefix("file://"), UploadType.IMAGE)
                )
            caption = params.get("text", params.get("caption"))
            caption = max_html(caption) if (caption and is_html) else caption
            sent = await self._send_max(
                recipient, text=caption, attachments=photo_attachments, link=link, format=format_,
                notify=notify, disable_link_preview=disable_preview,
            )
            return self._message_result(sent, chat_id, chat_type)

        raw_text = params.get("text") or ""
        chunks = split_text(max_html(raw_text) if is_html else raw_text) or [plain_text(raw_text)[:MAX_TEXT_LIMIT]]
        sent_results = []
        plain_mode = not is_html
        for index in range(len(chunks)):
            chunk = chunks[index]
            chunk_markup = attachments if index == len(chunks) - 1 else []
            try:
                sent = await self._send_max(
                    recipient, text=chunk, attachments=chunk_markup, link=link,
                    format=None if plain_mode else format_, notify=notify,
                    disable_link_preview=disable_preview,
                )
            except ValueError as error:
                raise BadRequest("MAX: недопустимые параметры сообщения") from error
            except MaxApiError as error:
                if error.code >= 500 and error.code != 429:
                    raise
                if plain_mode:
                    raise BadRequest("MAX: сообщение не отправлено") from error
                plain_mode = True
                rest_chunks = split_text(plain_text(raw_text))
                chunks = chunks[:index] + (rest_chunks[index:] or rest_chunks[:1])
                chunk = chunks[index]
                sent = await self._send_max(
                    recipient, text=chunk, attachments=chunk_markup, link=link,
                    format=None, notify=notify, disable_link_preview=disable_preview,
                )
            sent_results.append(self._message_result(sent, chat_id, chat_type))
        return sent_results[-1]

    async def _send_media_group(self, params, files) -> list[dict]:
        chat_id = params["chat_id"]
        recipient = self._recipient(chat_id)
        chat_type = self._chat_type(chat_id)
        result = []
        for item in params.get("media") or ():
            media_ref = str(item.get("media") or "")
            kind = getattr(item.get("type"), "value", item.get("type"))
            if kind != "photo":
                continue
            image = None
            if media_ref.startswith("attach://"):
                key = media_ref.split("://", 1)[1]
                file_tuple = (files or {}).get(key)
                if file_tuple:
                    filename, data, *_ = file_tuple
                    image = InputMediaBuffer(data, filename or "page.jpg", UploadType.IMAGE)
            elif media_ref.startswith(("http://", "https://", "file://")):
                image = InputMedia(media_ref.removeprefix("file://"), UploadType.IMAGE)
            elif (files or {}).get(media_ref):
                filename, data, *_ = files[media_ref]
                image = InputMediaBuffer(data, filename or "page.jpg", UploadType.IMAGE)
            if image is None:
                continue
            caption = item.get("caption") or None
            if caption and len(caption) >= MAX_TEXT_LIMIT:
                caption = caption[:MAX_TEXT_LIMIT - 1]
            sent = await self._send_max(
                recipient, text=caption, attachments=[image], sleep_after_input_media=False
            )
            result.append(self._message_result(sent, chat_id, chat_type))
        return result
