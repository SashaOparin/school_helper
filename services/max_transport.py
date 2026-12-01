"""Adapt MAX messages to the update and bot interfaces used by the school handlers."""

from collections import OrderedDict
from itertools import count
import json
import logging
import mimetypes
from pathlib import PurePosixPath
import re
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
    if recipient.get("chat_type") == "chat":
        return {"id": abs(recipient["chat_id"]), "type": "group"}
    return {"id": user_id, "type": "private"}


def _keyboard(markup):
    rows = []
    for row in (markup or {}).get("inline_keyboard", ()):
        buttons = []
        for button in row:
            if "callback_data" in button:
                button_data = {"type": "callback", "payload": button["callback_data"]}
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

    @property
    def read_timeout(self):
        return 30

    async def initialize(self):
        self._http = httpx.AsyncClient(timeout=self.read_timeout, trust_env=False)

    async def shutdown(self):
        if self._http is not None:
            await self._http.aclose()
            self._http = None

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
            callback = event["callback"]
            user = _user(callback["user"])
            chat = self._chat_for(user["id"], raw_message["recipient"])
            sender = _user(raw_message["sender"]) if raw_message.get("sender") else self._me
            message = self._base_message(body, sender, chat, raw_message.get("timestamp", timestamp))
            query = {
                "id": callback["callback_id"], "from": user, "message": message,
                "chat_instance": str(chat["id"]), "data": callback.get("payload"),
            }
            yield Update.de_json(
                {"update_id": next(self._update_ids), "callback_query": query}, ptb_bot
            )
        elif kind == "message_created" and raw_message.get("sender"):
            user = _user(raw_message["sender"])
            if user["is_bot"]:
                return
            chat = self._chat_for(user["id"], raw_message["recipient"])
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
        except (BadRequest, KeyError) as error:
            description = str(error) if isinstance(error, BadRequest) else "MAX: объект недоступен"
            return 400, json.dumps({"ok": False, "description": description}).encode()
        except InvalidToken:
            return 401, b'{"ok":false,"description":"MAX bot authentication failed"}'
        except MaxApiError as error:
            logger.warning("MAX rejected %s (HTTP %s)", endpoint, error.code)
            status = 400 if error.code < 500 else 502
            return status, b'{"ok":false,"description":"MAX API rejected the request"}'
        except (ClientError, MaxConnection, MaxUploadFileFailed, TimeoutError):
            raise NetworkError("MAX: ошибка подключения") from None
        return 200, json.dumps({"ok": True, "result": result}).encode()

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
            answer = await self.max.send_callback(
                params["callback_query_id"], notification=params.get("text")
            )
            return answer.success
        if endpoint == "getFile":
            file_id = params["file_id"]
            _, filename, size, _ = self._media[file_id]
            return {
                "file_id": file_id, "file_unique_id": file_id, "file_size": size,
                "file_path": f"{file_id}/{quote(filename or 'attachment')}",
            }
        if endpoint == "deleteMessage":
            mid = self._messages.get(params["message_id"])
            return not mid or (await self.max.delete_message(mid)).success

        attachments = _keyboard(params.get("reply_markup"))
        format_ = TextFormat.HTML if params.get("parse_mode") == "HTML" else None
        if endpoint in {"editMessageText", "editMessageReplyMarkup"}:
            mid = self._messages[params["message_id"]]
            result = await self.max.edit_message(
                mid, text=params.get("text"), attachments=attachments, format=format_
            )
            if result is None or not result.success:
                raise BadRequest("MAX: сообщение не удалось обновить")
            return True
        if endpoint not in {"sendMessage", "sendPhoto"}:
            raise BadRequest(f"MAX: операция {endpoint} не поддерживается")
        chat_id = params["chat_id"]
        recipient = {"user_id": -chat_id} if chat_id < 0 else {"chat_id": self._group_ids[chat_id]}
        link = None
        reply = params.get("reply_parameters") or {}
        mid = self._messages.get(reply.get("message_id"))
        if mid:
            link = NewMessageLink(type="reply", mid=mid)
        if endpoint == "sendPhoto":
            if files:
                filename, data, _ = next(iter(files.values()))
                attachments.insert(0, InputMediaBuffer(data, filename, UploadType.IMAGE))
            else:
                attachments.insert(0, InputMedia(params["photo"].removeprefix("file://"), UploadType.IMAGE))
        text = params.get("text", params.get("caption"))
        sent = await self.max.send_message(
            **recipient, text=text, attachments=attachments, link=link, format=format_,
            notify=not params.get("disable_notification", False),
            disable_link_preview=(params.get("link_preview_options") or {}).get("is_disabled"),
        )
        if sent is None or sent.message.body is None:
            raise BadRequest("MAX: сообщение не отправлено")
        chat = {"id": chat_id, "type": "private" if chat_id < 0 else "group"}
        body = sent.message.body.model_dump()
        return self._base_message(body, self._me, chat, sent.message.timestamp)
