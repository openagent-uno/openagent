"""Provider acceptance is distinct from upload attempts and recipient read receipts."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openagent_channel_bridges.contracts import (BridgeAttachment, BridgeCapabilities, BridgeContext,
                                                BridgePart, BridgeReply)
from openagent_channel_bridges.telegram import TelegramBridge
from openagent_channel_bridges.whatsapp import WhatsAppBridge


class Host:
    def __init__(self, parts, legacy=False):
        self.parts = parts
        self.legacy_markers = legacy

    async def authorize_context(self, context):
        return True

    async def start(self):
        return BridgeCapabilities(output_media=("file", "image"))

    async def send(self, request, *, on_event=None):
        return BridgeReply(self.parts)

    async def stop(self):
        pass


def file(path, kind="file", mime="application/octet-stream", owned=False):
    return BridgePart(attachment=BridgeAttachment(kind, path.name, mime, local_path=str(path), owned=owned))


def wa_context():
    return BridgeContext("binding", "whatsapp", "instance", "123", "123@c.us", "event", conversation_kind="direct")


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_whatsapp_reply_distinguishes_rejected_missing_and_uncertain_uploads(tmp_path, legacy):
    paths = [tmp_path / f"item-{i}.txt" for i in range(5)]
    for path in paths[:-1]:
        path.write_text("data")
    parts = [file(path, owned=True) for path in paths]
    bridge = WhatsAppBridge("instance", "unused", transport=Host(parts, legacy), binding_id="binding", live=False)
    send = Mock(side_effect=[SimpleNamespace(code=200, data={"idMessage":"ack"}),
                             SimpleNamespace(code=403, data=None),
                             SimpleNamespace(code=200, data={}),
                             TimeoutError("private URL")])
    notice = Mock(return_value={"idMessage":"notice"})
    bridge._greenapi = SimpleNamespace(sending=SimpleNamespace(sendFileByUpload=send, sendMessage=notice))
    outcome = await bridge.dispatch_turn("123@c.us", "session", "question", context=wa_context())
    assert send.call_count == 4
    assert (outcome.accepted, outcome.failed, outcome.unconfirmed) == (1, 2, 2)
    notice.assert_called_once()
    assert "unconfirmed" in notice.call_args.args[1].lower()
    assert "private" not in notice.call_args.args[1] and "item-" not in notice.call_args.args[1]
    assert all(not path.exists() for path in paths)
    await bridge.stop()


@pytest.mark.asyncio
async def test_whatsapp_ack_required_and_destination_checked(tmp_path):
    path = tmp_path / "file.bin"
    path.write_bytes(b"original")
    bridge = WhatsAppBridge("instance", "unused", transport=Host([file(path)]), binding_id="binding", live=False)
    send = Mock(return_value={"idMessage":"ack"})
    notice = Mock()
    bridge._greenapi = SimpleNamespace(sending=SimpleNamespace(sendFileByUpload=send, sendMessage=notice))
    outcome = await bridge.dispatch_turn("123@c.us", "session", "question", context=wa_context())
    assert (outcome.accepted, outcome.failed, outcome.unconfirmed) == (1, 0, 0)
    with pytest.raises(PermissionError):
        await bridge.dispatch_turn("456@c.us", "session", "question", context=wa_context())
    send.assert_called_once()
    notice.assert_not_called()
    await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("animation_support", [True, False])
async def test_telegram_gif_animation_or_original_document_and_photo(tmp_path, animation_support):
    gif, jpeg = tmp_path / "opaque", tmp_path / "still.jpg"
    gif.write_bytes(b"GIF89a" + b"data")
    jpeg.write_bytes(b"\xff\xd8\xff")
    host = Host([file(gif, "image", "image/gif"), file(jpeg, "image", "image/jpeg")])
    bridge = TelegramBridge("unused", transport=host, binding_id="binding", live=False)
    bridge._context_bot = SimpleNamespace(id=1, get_chat=AsyncMock(return_value=SimpleNamespace(id=2, type="private")))
    bridge.post_status = AsyncMock(return_value=None)
    bridge.native_typing = lambda target, context: None
    ctx = BridgeContext("binding", "telegram", "1", "2", "2", "event", conversation_kind="direct")
    sent = []
    async def send(**kw):
        key = next(iter(kw))
        sent.append((key, kw[key].read()))
    target = SimpleNamespace(chat_id=2, reply_photo=send, reply_document=send)
    if animation_support:
        target.reply_animation = send
    outcome = await bridge.dispatch_turn(target, "session", "question", context=ctx)
    assert sent == [("animation" if animation_support else "document", gif.read_bytes()),
                    ("photo", jpeg.read_bytes())]
    assert outcome.accepted == 2
    await bridge.stop()


@pytest.mark.asyncio
async def test_telegram_uncertain_animation_is_not_uploaded_twice(tmp_path):
    gif = tmp_path / "animated.gif"
    gif.write_bytes(b"GIF87a" + b"data")
    bridge = TelegramBridge("unused", transport=Host([file(gif, "image", "image/gif", owned=True)]),
                            binding_id="binding", live=False)
    bridge._context_bot = SimpleNamespace(id=1, get_chat=AsyncMock(return_value=SimpleNamespace(id=2, type="private")))
    bridge.post_status = AsyncMock(return_value=None)
    bridge.native_typing = lambda target, context: None
    ctx = BridgeContext("binding", "telegram", "1", "2", "2", "event", conversation_kind="direct")
    target = SimpleNamespace(chat_id=2, reply_animation=AsyncMock(side_effect=TimeoutError()),
                             reply_document=AsyncMock(), reply_text=AsyncMock())
    outcome = await bridge.dispatch_turn(target, "session", "question", context=ctx)
    assert (outcome.accepted, outcome.failed, outcome.unconfirmed) == (0, 0, 1)
    target.reply_animation.assert_awaited_once()
    target.reply_document.assert_not_awaited()
    target.reply_text.assert_awaited_once()
    assert not gif.exists()
    await bridge.stop()
