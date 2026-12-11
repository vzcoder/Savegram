"""Network operations. Only the catalog can be fetched without activation."""
from datetime import datetime
from tempfile import NamedTemporaryFile
from pathlib import Path

from telethon import functions, types, utils
from telethon.tl.custom.file import File

from .archive import Entry

PAGE = 30


def message_topic(msg):
    if isinstance(msg.action, types.MessageActionTopicCreate):
        return msg.id
    reply = msg.reply_to
    if getattr(reply, "forum_topic", False):
        return reply.reply_to_top_id or reply.reply_to_msg_id
    return 1


def describe(msg, title):
    media = msg.media
    if (getattr(msg, "noforwards", False) or getattr(msg, "ttl_period", None)
            or getattr(media, "ttl_seconds", None) or not isinstance(msg.date, datetime)):
        return None
    text = msg.raw_text or ""
    extra = []
    for entity in msg.entities or []:
        if isinstance(entity, types.MessageEntityTextUrl) and entity.url not in text and entity.url not in extra:
            extra.append(entity.url)
    if isinstance(media, types.MessageMediaPoll):
        extra += [media.poll.question.text, *(f"• {answer.text.text}" for answer in media.poll.answers)]
    elif isinstance(media, types.MessageMediaContact):
        extra.append(f"{media.first_name} {media.last_name} · {media.phone_number}".strip())
    elif isinstance(getattr(media, "geo", None), types.GeoPoint):
        extra.append(f'{getattr(media, "title", "")} {media.geo.lat}, {media.geo.long}'.strip())
    elif isinstance(media, types.MessageMediaDice):
        extra.append(f"{media.emoticon} {media.value}")
    web = msg.web_preview
    if web:
        extra += [v for v in (web.title, web.description, web.url) if v and v not in text]
    text = "\n".join(v for v in (text, *extra) if v)
    sender = getattr(msg, "post_author", None) or (utils.get_display_name(msg.sender) if msg.sender else "")
    sender = sender or (str(msg.sender_id) if msg.sender_id and not getattr(msg, "post", False) else title)
    source = msg.document or msg.photo
    if source:
        file = File(source)
        name = file.name or ("Фото" if msg.photo else "Файл") + (file.ext or ".bin")
        size = file.size or 0
        if isinstance(source, types.Photo) and source.video_sizes:
            name, size = "Анимация.mp4", 0
        return Entry(msg.id, msg.date, sender, text, name, str(source.id), size)
    if isinstance(media, types.MessageMediaContact):
        return Entry(msg.id, msg.date, sender, text, "Контакт.vcf", str(media.user_id))
    if msg.action and not text:
        text = "Событие чата · " + type(msg.action).__name__.removeprefix("MessageAction")
    if media and not text:
        text = "Вложение Telegram · " + type(media).__name__.removeprefix("MessageMedia")
    return Entry(msg.id, msg.date, sender, text)


class Reader:
    def __init__(self, archive, client):
        self.archive = archive
        self.client = client

    async def catalog(self):
        dialogs = []
        async for d in self.client.iter_dialogs(ignore_migrated=True):
            kind = "Канал" if getattr(d.entity, "broadcast", False) else "Группа" if d.is_group else "Бот" if getattr(d.entity, "bot", False) else "Чат"
            if getattr(d.entity, "forum", False):
                kind = "Форум"
            dialogs.append((d.id, d.name or str(d.id), kind, bool(getattr(d.entity, "noforwards", False))))
        self.archive.replace_dialogs(dialogs)

    def allowed(self, chat_id):
        self.archive.folder(chat_id)
        chat = self.archive.chat(chat_id)
        if chat["protected"] or chat["position"] is None:
            raise ValueError("Для этого диалога доступна только локальная история.")
        return chat

    def record(self, chat_id, messages):
        chat = self.allowed(chat_id)
        assets = []
        for msg in messages:
            if not msg or not getattr(msg, "date", None):
                continue
            entry = describe(msg, chat["title"])
            if entry is not None:
                topic = message_topic(msg) if chat["kind"] == "Форум" else None
                row = self.archive.save(chat_id, entry, topic)
                if row["asset"] and not row["ready"]:
                    assets.append((msg, row))
        return assets

    async def prepare_forum(self, chat_id):
        if self.allowed(chat_id)["kind"] != "Форум":
            return
        offset_date, offset_id, offset_topic = None, 0, 0
        seen = set()
        while True:
            result = await self.client(functions.messages.GetForumTopicsRequest(
                chat_id, offset_date, offset_id, offset_topic, 100))
            topics = [t for t in result.topics if isinstance(t, types.ForumTopic)]
            if not any(t.id not in seen for t in topics):
                break
            for t in topics:
                self.archive.store_topic(chat_id, t.id, t.title)
                seen.add(t.id)
            if len(seen) >= result.count:
                break
            tail = topics[-1]
            dates = {m.id: m.date for m in result.messages if getattr(m, "date", None)}
            offset_date = tail.date if result.order_by_create_date else dates.get(tail.top_message, tail.date)
            offset_id, offset_topic = tail.top_message, tail.id
        # Old archives stored no topic identifiers. Resolve only the IDs already on disk.
        ids = self.archive.unclassified(chat_id)
        for start in range(0, len(ids), 100):
            batch = await self.client.get_messages(chat_id, ids=ids[start:start + 100])
            for msg in batch:
                if msg and getattr(msg, "date", None):
                    topic = message_topic(msg)
                    if topic is not None:
                        self.archive.assign_topic(chat_id, msg.id, topic)

    async def page(self, chat_id, before=0, topic=None):
        self.allowed(chat_id)
        options = {"reply_to": topic} if topic is not None else {}
        messages = await self.client.get_messages(chat_id, limit=PAGE, offset_id=before, **options)
        assets = self.record(chat_id, messages)
        return [m.id for m in messages if m], assets

    async def download(self, chat_id, msg, row):
        self.allowed(chat_id)
        with NamedTemporaryFile(dir=self.archive.state, prefix="download-", suffix=".part", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            # Pass the message for Telethon's expired file-reference recovery.
            result = await self.client.download_media(msg, file=str(temporary))
            empty_document = msg.document is not None and msg.document.size == 0
            if not result or (not temporary.stat().st_size and not empty_document):
                raise OSError("Telegram не вернул данные вложения.")
            self.archive.finish_asset(row, temporary)
        finally:
            temporary.unlink(missing_ok=True)

    async def retry(self, chat_id, exclude=()):
        self.allowed(chat_id)
        ids = [i for i in self.archive.pending(chat_id) if i not in exclude]
        for offset in range(0, len(ids), PAGE):
            messages = await self.client.get_messages(chat_id, ids=ids[offset:offset + PAGE])
            for asset in self.record(chat_id, messages):
                yield asset
