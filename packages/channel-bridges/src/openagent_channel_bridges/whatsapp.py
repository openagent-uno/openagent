"""WhatsApp bridge via Green API — translates WA messages ↔ Gateway WS."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import shutil
import socket
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from openagent_channel_bridges.base import BaseBridge
from openagent_channel_bridges.contracts import AttachmentRejected, BridgeContext, BridgeHistoryMessage, BridgePart
from openagent_core.media import is_blocked_attachment
from openagent_channel_bridges.formatting import markdown_to_whatsapp
from openagent_channel_bridges.base import elog
from openagent_channel_bridges.commands import BRIDGE_COMMANDS, bridge_welcome_text
from openagent_channel_bridges.media import attachment_limit_bytes, media_file_snapshot, safe_attachment_filename

logger = logging.getLogger(__name__)

# WhatsApp message size limit (Green API allows up to 65 536 chars; keep
# generous headroom for our own framing).
WHATSAPP_MSG_LIMIT = 4096
_WA_MEDIA_DOWNLOAD_TIMEOUT = 120.0
_WA_MAX_REDIRECTS = 5
_PERSONAL_CHAT = re.compile(r"[1-9][0-9]{1,14}@c\.us")


class _WhatsAppDownloadError(Exception):
    """Media retrieval failed without exposing the remote URL to the user."""


class _WhatsAppAttachmentTooLarge(_WhatsAppDownloadError):
    def __init__(self, size_bytes: int) -> None:
        self.size_bytes = size_bytes
        super().__init__(f"attachment exceeds input limit ({size_bytes} bytes)")


def _is_public_address(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_global
    except ValueError:
        return False


def _validate_whatsapp_media_url(url: str) -> str:
    """Reject credentials, unsafe schemes/ports and private IP literals."""
    parsed = urlsplit(str(url or ""))
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise _WhatsAppDownloadError("unsafe media URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise _WhatsAppDownloadError("invalid media URL port") from exc
    if port not in {None, 443}:
        raise _WhatsAppDownloadError("unsafe media URL port")
    # Literal addresses bypass DNS resolution in some HTTP stacks, so apply
    # the same global-address policy here as in the connector resolver.
    try:
        literal = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise _WhatsAppDownloadError("private media address")
    return parsed.geturl()


class _PublicAddressResolver:
    """aiohttp resolver that never hands a private address to the socket.

    Resolving inside the connector closes the DNS-rebinding gap created by a
    separate "check then fetch" lookup: the exact validated addresses below
    are the ones aiohttp is allowed to connect to.
    """

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: int = socket.AF_UNSPEC,
    ) -> list[dict]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
            family=family,
        )
        if not infos:
            raise OSError("media host did not resolve")
        resolved: list[dict] = []
        seen: set[tuple[str, int]] = set()
        for address_family, socktype, proto, _canonname, sockaddr in infos:
            address = str(sockaddr[0])
            resolved_port = int(sockaddr[1])
            if not _is_public_address(address):
                # Reject the hostname as a whole if *any* answer is private;
                # silently choosing a public sibling enables mixed-answer
                # rebinding attacks and makes resolver order security-relevant.
                raise OSError("media host resolved to a non-public address")
            key = (address, resolved_port)
            if key in seen:
                continue
            seen.add(key)
            resolved.append({
                "hostname": host,
                "host": address,
                "port": resolved_port,
                "family": address_family,
                "proto": proto,
                "flags": 0,
            })
        return resolved

    async def close(self) -> None:
        return None


class WhatsAppBridge(BaseBridge):
    editable_turns = True
    """WhatsApp (Green API) ↔ Gateway bridge."""

    name = "whatsapp"
    message_limit = WHATSAPP_MSG_LIMIT

    def __init__(
        self,
        instance_id: str,
        api_token: str,
        allowed_users: list[str] | None = None,
        personality: str | None = None,
        live: bool = True,
        *,
        transport,
        binding_id: str,
    ):
        super().__init__(transport=transport, binding_id=binding_id, personality=personality, live=live)
        if not isinstance(binding_id, str) or not binding_id:
            raise ValueError("A host-owned binding_id is required")
        self.binding_id = binding_id
        self.instance_id = instance_id
        self.api_token = api_token
        self.allowed_users = set(str(u) for u in allowed_users) if allowed_users else None
        self._greenapi = None

    async def _run(self) -> None:
        try:
            from whatsapp_api_client_python import API as GreenAPI
        except ImportError:
            raise ImportError("Install: pip install openagent-framework[whatsapp]")

        self._greenapi = GreenAPI.GreenApi(self.instance_id, self.api_token)
        logger.info("WhatsApp bridge started")

        while not self._should_stop and not self._gateway_lost.is_set():
            try:
                response = await asyncio.to_thread(self._greenapi.receiving.receiveNotification)
                if not response or not response.data:
                    await asyncio.sleep(1)
                    continue

                receipt_id = response.data.get("receiptId")
                body = response.data.get("body", {})

                if body.get("typeWebhook") == "incomingMessageReceived":
                    await self._handle(body)

                if receipt_id:
                    await asyncio.to_thread(self._greenapi.receiving.deleteNotification, receipt_id)
            except Exception as e:
                logger.error("WhatsApp poll error: %s", type(e).__name__)
                await asyncio.sleep(5)

    async def _handle(self, body: dict) -> None:
        sender = body.get("senderData", {})
        chat_id = sender.get("chatId", "")
        route_user_id = chat_id.replace("@c.us", "").replace("@g.us", "")
        sender_ref = str(sender.get("sender") or sender.get("senderId") or
                         (chat_id if not chat_id.endswith("@g.us") else ""))
        user_id = sender_ref.replace("@c.us", "").replace("@g.us", "")

        if self.allowed_users and user_id not in self.allowed_users:
            return
        instance = body.get("instanceData")
        # GREEN API's authenticated incoming notification names both the receiving
        # instance and the sender. A group has a different chat and participant.
        private_message = (
            body.get("typeWebhook") == "incomingMessageReceived"
            and isinstance(instance, dict)
            and instance.get("typeInstance") == "whatsapp"
            and str(instance.get("idInstance")) == str(self.instance_id)
            and isinstance(chat_id, str)
            and _PERSONAL_CHAT.fullmatch(chat_id) is not None
            and sender.get("sender") == chat_id
        )
        bridge_context = BridgeContext(self.binding_id, self.name, str(self.instance_id),
            user_id, str(chat_id), str(body.get("idMessage") or ""),
            conversation_kind="direct" if private_message else "unknown")
        await self.authorize_context(bridge_context)

        processing = None
        try:
            # Only presence projects the already admitted personal route.
            # The original actor, allowlist and execution context stay intact.
            if chat_id.endswith("@c.us") and user_id == chat_id.removesuffix("@c.us"):
                presence = replace(bridge_context, conversation_kind="direct")
                processing = await self.begin_processing(chat_id, presence)
            elog("bridge.message", bridge="whatsapp", user_id=user_id)
            msg_data = body.get("messageData", {})
            msg_type = msg_data.get("typeMessage", "")
            text = ""
            voice_detected = False
            temp_dirs: set[Path] = set()

            attachments: list[dict] = []

            if msg_type == "textMessage":
                text = msg_data.get("textMessageData", {}).get("textMessage", "")
            elif msg_type == "extendedTextMessage":
                text = msg_data.get("extendedTextMessageData", {}).get("text", "")

            # Handle slash commands (text-only, no buttons on WhatsApp)
            if text.startswith("/"):
                cmd = text.strip()[1:].split()[0].lower()
                if cmd in (*BRIDGE_COMMANDS, "start"):
                    if cmd == "start":
                        await self._send_text(chat_id, bridge_welcome_text())
                    else:
                        # Scope scope-sensitive commands to this user's
                        # session so one WhatsApp contact's /clear doesn't
                        # wipe another's conversation on the same bot.
                        # Forward any inline argument (e.g. /model gpt-4o).
                        wa_parts = text.strip()[1:].split(None, 1)
                        wa_arg = wa_parts[1] if len(wa_parts) > 1 else None
                        if cmd == "compact":
                            # "Compacting conversation" → "Compacted conversation"
                            # as two short messages (WhatsApp has no edit API),
                            # matching the automatic path — the command has no turn
                            # collector to carry the compaction notice.
                            await self.run_compact_command(chat_id, f"wa:{route_user_id}", context=bridge_context)
                            return
                        result = await self.send_command_full(
                            cmd, session_id=f"wa:{route_user_id}", arg=wa_arg,
                            context=bridge_context,
                        )
                        # WhatsApp (Green API) has no reliable interactive
                        # button/list primitive, so ``render_picker`` is not
                        # overridden — ``deliver_command_result`` degrades to
                        # the text option list, which now enumerates every
                        # configured model with its id for easy copy/switch.
                        await self.deliver_command_result(chat_id, result)
                    return
            elif msg_type in ("audioMessage", "voiceMessage"):
                file_data = msg_data.get("fileMessageData", {})
                url = file_data.get("downloadUrl", "")
                mime = str(file_data.get("mimeType") or "audio/ogg")
                # Green API may deliver regular audio (MP3/M4A) through the
                # same envelope as push-to-talk notes.  Preserve its original
                # filename so provider routing and the channel's outbound
                # primitive do not incorrectly treat every payload as OGG.
                fallback = "voice.ogg" if msg_type == "voiceMessage" else "audio"
                fname = safe_attachment_filename(
                    file_data.get("fileName") or fallback,
                )
                path = await self._download_or_notify(chat_id, url, fname, context=bridge_context)
                if path:
                    temp_dirs.add(Path(path).parent)
                    voice_detected = True
                    text = await self.transcribe_with_fallback(path, context=bridge_context)
                    attachments.append({
                        "type": "voice",
                        "kind": "voice",
                        "path": path,
                        "filename": fname,
                        "mime_type": mime,
                        "size_bytes": Path(path).stat().st_size,
                        "provider_attachment_id": str(body["idMessage"]) if body.get("idMessage") is not None else None,
                    })
            elif msg_type == "imageMessage":
                file_data = msg_data.get("fileMessageData", {})
                text = file_data.get("caption", "")
                url = file_data.get("downloadUrl", "")
                fname = safe_attachment_filename(file_data.get("fileName", "image.jpg"))
                path = await self._download_or_notify(chat_id, url, fname, context=bridge_context)
                if path:
                    temp_dirs.add(Path(path).parent)
                    attachments.append({
                        "type": "image",
                        "kind": "image",
                        "path": path,
                        "filename": fname,
                        "mime_type": file_data.get("mimeType") or "image/jpeg",
                        "size_bytes": Path(path).stat().st_size,
                        "provider_attachment_id": str(body["idMessage"]) if body.get("idMessage") is not None else None,
                    })
            elif msg_type == "documentMessage":
                file_data = msg_data.get("fileMessageData", {})
                text = file_data.get("caption", "")
                url = file_data.get("downloadUrl", "")
                fname = safe_attachment_filename(file_data.get("fileName", "document"))
                if not is_blocked_attachment(fname):
                    path = await self._download_or_notify(chat_id, url, fname, context=bridge_context)
                    if path:
                        temp_dirs.add(Path(path).parent)
                        mime = file_data.get("mimeType") or None
                        kind = "image" if str(mime or "").startswith("image/") else "file"
                        attachments.append({
                            "type": kind,
                            "kind": kind,
                            "path": path,
                            "filename": fname,
                            "mime_type": mime,
                            "size_bytes": Path(path).stat().st_size,
                            "provider_attachment_id": str(body["idMessage"]) if body.get("idMessage") is not None else None,
                        })
                else:
                    await self._send_text(chat_id, f"⚠️ Blocked: {fname}")
            elif msg_type == "videoMessage":
                file_data = msg_data.get("fileMessageData", {})
                text = file_data.get("caption", "")
                url = file_data.get("downloadUrl", "")
                fname = safe_attachment_filename(file_data.get("fileName", "video.mp4"))
                path = await self._download_or_notify(chat_id, url, fname, context=bridge_context)
                if path:
                    temp_dirs.add(Path(path).parent)
                    attachments.append({
                        "type": "video",
                        "kind": "video",
                        "path": path,
                        "filename": fname,
                        "mime_type": file_data.get("mimeType") or "video/mp4",
                        "size_bytes": Path(path).stat().st_size,
                        "provider_attachment_id": str(body["idMessage"]) if body.get("idMessage") is not None else None,
                    })

            try:
                if not text and not attachments:
                    return

                sender_ref = str(
                    sender.get("sender")
                    or sender.get("senderId")
                    or chat_id
                )
                author_id = sender_ref.replace("@c.us", "").replace("@g.us", "")
                await self.dispatch_turn(
                    chat_id, f"wa:{route_user_id}", text, voice_detected=voice_detected,
                    context=bridge_context,
                    attachments=attachments,
                    author={
                        "kind": "human",
                        "handle": f"whatsapp:{author_id}",
                        "display": str(sender.get("senderName") or author_id),
                    },
                )
            finally:
                for tmp_dir in temp_dirs:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
        finally:
            await self.end_processing(processing)

    # ── Platform primitives (consumed by BaseBridge.dispatch_turn) ──
    #
    def native_typing(self, chat_id, context):
        from .typing import TypingSpec, TypingRateLimited
        if str(chat_id) != context.conversation_id:
            raise PermissionError("WhatsApp typing target differs from context")
        if (context.conversation_kind != "direct" or context.account_id != str(self.instance_id)
                or not str(chat_id).endswith("@c.us")
                or context.actor_id != str(chat_id).removesuffix("@c.us")):
            return None
        services = getattr(self._greenapi, "serviceMethods", None)
        method = getattr(services, "sendTypingAsync", None)
        # Old Green API clients without the documented async method remain
        # unsupported. Do not spawn uncancellable synchronous worker threads.
        if not callable(method):
            return None

        async def pulse():
            if self.allowed_users and context.actor_id not in self.allowed_users:
                raise PermissionError("WhatsApp typing actor is no longer admitted")
            result = await method(str(chat_id), typingTime=10000)
            code = getattr(result, "code", 200)
            if code == 429:
                raise TypingRateLimited(30)
            if code != 200:
                raise PermissionError("WhatsApp typing unavailable")

        return TypingSpec(pulse, interval=7)

    async def post_status(self, chat_id, text: str):
        return None

    async def post_turn_message(self, chat_id, text: str):
        if str(chat_id) != self._resolve_context().conversation_id:
            raise PermissionError("WhatsApp reply target differs from its context")
        result = await asyncio.to_thread(self._greenapi.sending.sendMessage, chat_id, markdown_to_whatsapp(text))
        data = getattr(result, "data", result)
        if not isinstance(data, dict) or not isinstance(data.get("idMessage"), str):
            raise RuntimeError("WhatsApp did not acknowledge the message")
        return {"chat_id": str(chat_id), "message_id": data["idMessage"]}

    async def update_turn_message(self, chat_id, handle, text: str):
        if handle["chat_id"] != self._resolve_context().conversation_id or str(chat_id) != handle["chat_id"]:
            raise PermissionError("WhatsApp edit destination differs from context")
        import aiohttp
        url = f"https://api.green-api.com/waInstance{self.instance_id}/editMessage/{self.api_token}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as client:
            async with client.post(url, json={"chatId": str(chat_id), "idMessage": handle["message_id"],
                                               "message": markdown_to_whatsapp(text)}, allow_redirects=False) as response:
                if response.status != 200:
                    raise RuntimeError("WhatsApp rejected the message edit")
                data = await response.json()
                if not isinstance(data, dict) or not data.get("idMessage"):
                    raise RuntimeError("WhatsApp did not acknowledge the edit")

    async def send_text_chunk(self, chat_id, chunk: str) -> None:
        await self._send_text(chat_id, markdown_to_whatsapp(chunk))

    async def send_attachment(self, chat_id, att) -> None:
        if str(chat_id) != self._resolve_context().conversation_id:
            raise PermissionError("WhatsApp media target differs from context")
        path = Path(att.path)
        try:
            media_file_snapshot(path, limit=attachment_limit_bytes(direction="output"))
        except (OSError, ValueError):
            raise AttachmentRejected("WhatsApp attachment unavailable") from None
        try:
            result = await asyncio.to_thread(self._greenapi.sending.sendFileByUpload,
                                             chat_id, str(path), att.filename, "")
        except Exception:
            # A lost response may follow provider acceptance. Do not resubmit.
            raise RuntimeError("WhatsApp attachment upload unconfirmed") from None
        data = getattr(result, "data", result)
        code = getattr(result, "code", 200)
        if isinstance(code, int) and 400 <= code < 500 and code != 408:
            raise AttachmentRejected("WhatsApp rejected the attachment")
        ident = data.get("idMessage") if isinstance(data, dict) else None
        if code != 200 or not isinstance(ident, str) or not ident.strip():
            raise RuntimeError("WhatsApp attachment upload unconfirmed")

    async def _send_text(self, chat_id: str, text: str, *, context: BridgeContext | None = None) -> None:
        current = self._resolve_context(context)
        await self.authorize_context(current)
        if str(chat_id) != current.conversation_id:
            raise PermissionError("WhatsApp reply target differs from its context")
        try:
            await asyncio.to_thread(self._greenapi.sending.sendMessage, chat_id, text)
        except Exception as e:
            logger.error("WA send error: %s", type(e).__name__)

    async def _download_or_notify(
        self,
        chat_id: str,
        url: str,
        filename: str,
        *, context: BridgeContext | None = None,
    ) -> str | None:
        current = self._resolve_context(context)
        await self.authorize_context(current)
        try:
            path = await self._download(url, filename, context=current)
            if path:
                return path
            raise _WhatsAppDownloadError("empty download result")
        except _WhatsAppAttachmentTooLarge as exc:
            limit = attachment_limit_bytes(direction="input")
            elog(
                "bridge.whatsapp.attachment_rejected",
                level="warning",
                filename=filename,
                size_bytes=exc.size_bytes,
                limit_bytes=limit,
            )
            await self._send_text(
                chat_id,
                f"⚠️ File troppo grande: {filename} "
                f"({exc.size_bytes} byte; limite {limit} byte).",
            )
        except Exception as exc:  # noqa: BLE001
            elog(
                "bridge.whatsapp.attachment_download_failed",
                level="warning",
                filename=filename,
                error_type=type(exc).__name__,
            )
            await self._send_text(
                chat_id,
                f"⚠️ Impossibile scaricare {filename}. Riprova più tardi.",
            )
        return None

    async def _download(self, url: str, filename: str, *, context: BridgeContext | None = None) -> str:
        current = self._resolve_context(context)
        await self.authorize_context(current)
        filename = safe_attachment_filename(filename)
        tmp = tempfile.mkdtemp(prefix="oa_wa_")
        path = Path(tmp) / filename

        try:
            import aiohttp

            current_url = _validate_whatsapp_media_url(url)
            limit = attachment_limit_bytes(direction="input")
            timeout = aiohttp.ClientTimeout(total=_WA_MEDIA_DOWNLOAD_TIMEOUT)
            connector = aiohttp.TCPConnector(
                resolver=_PublicAddressResolver(),
                use_dns_cache=False,
            )
            async with aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers={"User-Agent": "OpenAgent/1"},
            ) as session:
                for redirect_count in range(_WA_MAX_REDIRECTS + 1):
                    await self.authorize_context(current)
                    async with session.get(
                        current_url,
                        allow_redirects=False,
                    ) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            if redirect_count >= _WA_MAX_REDIRECTS:
                                raise _WhatsAppDownloadError("too many redirects")
                            location = response.headers.get("Location")
                            if not location:
                                raise _WhatsAppDownloadError("redirect without location")
                            current_url = _validate_whatsapp_media_url(
                                urljoin(current_url, location)
                            )
                            continue
                        if response.status != 200:
                            raise _WhatsAppDownloadError(
                                f"media server returned HTTP {response.status}"
                            )
                        try:
                            declared_size = int(
                                response.headers.get("Content-Length") or 0
                            )
                        except ValueError:
                            declared_size = 0
                        if limit and declared_size > limit:
                            raise _WhatsAppAttachmentTooLarge(declared_size)
                        copied = 0
                        with path.open("wb") as out:
                            async for chunk in response.content.iter_chunked(1024 * 1024):
                                copied += len(chunk)
                                if limit and copied > limit:
                                    raise _WhatsAppAttachmentTooLarge(copied)
                                out.write(chunk)
                        break
                else:  # pragma: no cover - loop always exits by break/raise
                    raise _WhatsAppDownloadError("download did not complete")
            await self.authorize_context(current)
            return str(path.resolve())
        except Exception:
            with contextlib.suppress(OSError):
                path.unlink()
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    async def stop(self) -> None:
        self._should_stop = True
        self._greenapi = None
        await super().stop()
