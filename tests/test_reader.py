import asyncio
import base64
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from qasync import QEventLoop
from telethon import TelegramClient, errors, types
from telethon.tl.patched import Message

from savegram.archive import Archive, safe_name
from savegram.login import connect
from savegram.reader import PAGE, Reader, message_topic
from savegram.window import Window


STAMP = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def message(i, text="Статья дня", file=False, **kwargs):
    media = None
    if file:
        doc = types.Document(123, 1, b"ref", STAMP, "application/pdf", 4, 2,
                             [types.DocumentAttributeFilename("План отчёта.pdf")])
        media = types.MessageMediaDocument(document=doc)
    return Message(id=i, peer_id=types.PeerChat(10), date=STAMP, message=text, media=media, **kwargs)


class Pipeline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.archive = Archive(self.tmp.name)
        self.addCleanup(self.archive.db.close)
        self.client = MagicMock()
        self.client.get_messages = AsyncMock()
        self.client.download_media = AsyncMock()
        self.reader = Reader(self.archive, self.client)

    async def test_forum_moves_old_note_without_redownloading_or_losing_edits(self):
        arc = self.archive
        arc.replace_dialogs([(10, "Проект", "Форум", False)])
        arc.activate(10)
        from savegram.archive import Entry
        entry = Entry(82, STAMP, "Автор", "Старая заметка", "План.pdf", "123", 4)
        old = arc.save(10, entry)
        part = arc.state / "test.part"
        part.write_bytes(b"data")
        arc.finish_asset(old, part)
        path = arc.folder(10) / old["filename"]
        with path.open("a", encoding="utf-8") as f:
            f.write("\nМоя аннотация\n")
        msg = message(82, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=70))
        self.client.get_messages = AsyncMock(return_value=[msg])
        network = AsyncMock(return_value=SimpleNamespace(topics=[],count=0))
        network.get_messages = self.client.get_messages
        reader = Reader(arc, network)
        arc.store_topic(10, 70, "Обсуждение")
        await reader.prepare_forum(10)
        await reader.prepare_forum(10)
        self.client.get_messages.assert_awaited_once_with(10, ids=[82])
        self.assertFalse(path.exists())
        [moved] = arc.rows(10, 10, 70)
        note = arc.folder(10) / moved["filename"]
        self.assertIn("Моя аннотация", note.read_text("utf-8"))
        self.assertIn("(../../media/", note.read_text("utf-8"))
        self.assertEqual((note.parent / "../../media" / moved["asset"]).read_bytes(), b"data")
        self.assertFalse(arc.rows(10, 10, 1))
        arc.store_topic(10, 70, "Новое имя")
        self.assertEqual(arc.topic_folder(10, 70), note.parent.relative_to(arc.folder(10)).as_posix())

    async def test_forum_routes_general_roots_direct_and_nested_replies(self):
        self.archive.replace_dialogs([(10, "Проект", "Форум", False)])
        self.archive.activate(10)
        direct = message(74, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=70))
        nested = message(75, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=74, reply_to_top_id=70))
        general = message(76, reply_to=types.MessageReplyHeader(reply_to_msg_id=33))
        created = message(70)
        created.action = types.MessageActionTopicCreate("Обсуждение", 0)
        self.assertEqual([message_topic(m) for m in (created, direct, nested, general)], [70, 70, 70, 1])
        self.client.get_messages.return_value = [nested, direct]
        await self.reader.page(10, 100, 70)
        self.client.get_messages.assert_awaited_once_with(10, limit=PAGE, offset_id=100, reply_to=70)
        self.assertEqual([r["id"] for r in self.archive.rows(10, 10, 70)], [75, 74])

    async def test_catalog_drops_top_messages_then_blocks_inactive_requests(self):
        async def dialogs(**kwargs):
            self.assertEqual(kwargs, {"ignore_migrated": True})
            for i in [10, 11]:
                yield SimpleNamespace(id=i, name="Архив" if i == 11 else "Новости", is_group=True,
                                      entity=types.PeerChat(i), message=message(999, "Секретное превью"))
        self.client.iter_dialogs = dialogs
        await self.reader.catalog()
        self.assertEqual(len(self.archive.chats()), 2)
        with self.assertRaises(ValueError):
            await self.reader.page(11)
        self.client.get_messages.assert_not_awaited()
        self.client.download_media.assert_not_awaited()
        self.assertEqual(list(self.archive.vault.iterdir()), [])
        self.assertNotIn("Секретное превью", "".join(self.archive.db.iterdump()))

    async def test_note_before_media_failure_retry_then_offline_reopen(self):
        arc = self.archive
        arc.replace_dialogs([(10, "Пресса", "Группа", False), (11, "Пресса", "Группа", False)])
        arc.activate(10)
        arc.activate(11)
        self.assertNotEqual(arc.folder(10), arc.folder(11))
        msg = message(82, "Первое сообщение для хранилища", file=True)
        self.client.get_messages.return_value = [msg, message(81, noforwards=True), message(80, ttl_period=10)]
        ids, assets = await self.reader.page(10)
        self.assertEqual(ids, [82, 81, 80])
        self.assertEqual(len(arc.rows(10, 10)), 1)
        row = assets[0][1]
        note = arc.folder(10) / row["filename"]
        self.assertIn("Первое сообщение", note.read_text("utf-8"))
        self.assertIn("ожидает", note.read_text("utf-8"))

        async def truncated(msg, file):
            Path(file).write_bytes(b"x")
            return file
        self.client.download_media.side_effect = truncated
        with self.assertRaises(OSError):
            await self.reader.download(10, *assets[0])
        self.assertEqual(arc.pending(10), [82])
        self.assertEqual(list(arc.state.glob("*.part")), [])
        self.assertFalse((arc.folder(10) / "media").exists())

        async def complete(msg, file):
            Path(file).write_bytes(b"data")
            return file
        self.client.get_messages.return_value = [msg]
        self.client.download_media.side_effect = complete
        async for saved in self.reader.retry(10):
            await self.reader.download(10, *saved)
        self.assertEqual(arc.pending(10), [])
        self.assertIn("(media/", note.read_text("utf-8"))
        self.assertEqual((arc.folder(10) / "media" / row["asset"]).read_bytes(), b"data")
        # Re-fetch and edit the same message. Keep the note's path and the original file.
        msg.message = "Обновлённая статья"
        self.assertEqual((await self.reader.page(10))[1], [])
        self.assertIn("Обновлённая статья", note.read_text("utf-8"))
        self.assertEqual(len(list(arc.folder(10).glob("*.md"))), 1)
        reopened = Archive(self.tmp.name)
        self.addCleanup(reopened.db.close)
        self.assertTrue(reopened.note(10, 82)["ready"])
        self.assertEqual(reopened.note(10, 82)["filename"], note.name)

    def test_safe_names_and_account_binding(self):
        self.assertEqual(safe_name("..\\CON./"), "_CON")
        self.assertLessEqual(len(safe_name("📚" * 200).encode("utf-16-le")), 128)
        self.archive.bind_account(20)
        self.archive.bind_account(20)
        with self.assertRaises(ValueError):
            self.archive.bind_account(21)
        self.archive.replace_dialogs([(1, "Защита", "Канал", True)])
        with self.assertRaises(ValueError):
            self.archive.activate(1)

    async def test_telethon_photo_download_without_network(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a2f8AAAAASUVORK5CYII=")
        photo = types.Photo(199, 12, b"ref", STAMP, [types.PhotoCachedSize("x", 1, 1, data)], 2)
        msg = Message(id=51, peer_id=types.PeerChat(10), date=STAMP, message="Фотография",
                      media=types.MessageMediaPhoto(photo=photo))
        self.archive.replace_dialogs([(10, "Фото", "Чат", False)])
        self.archive.activate(10)
        client = TelegramClient(None, 123, "0" * 32, receive_updates=False)
        reader = Reader(self.archive, client)
        [(saved, row)] = reader.record(10, [msg])
        await reader.download(10, saved, row)
        path = self.archive.folder(10) / "media" / row["asset"]
        self.assertEqual(path.read_bytes(), data)
        self.assertIn("![Вложение](media/", (self.archive.folder(10) / row["filename"]).read_text("utf-8"))

    async def test_phone_login_two_factor_and_session_reuse(self):
        self.client.connect = AsyncMock()
        self.client.disconnect = AsyncMock()
        self.client.is_user_authorized = AsyncMock(side_effect=[False, True])
        self.client.send_code_request = AsyncMock(return_value=SimpleNamespace(phone_code_hash="test"))
        self.client.sign_in = AsyncMock(side_effect=[errors.SessionPasswordNeededError(None), True])
        self.client.get_me = AsyncMock(return_value=SimpleNamespace(id=77))
        prompts = AsyncMock(side_effect=[["123", "a" * 32], ["+1000000"], ["00000"], ["test-password"]])
        with patch("savegram.login.TelegramClient", return_value=self.client) as constructor, patch("savegram.login.form", prompts):
            await connect(None, self.archive, True)
            await connect(None, self.archive, False)
        self.assertFalse(constructor.call_args.kwargs["receive_updates"])
        self.assertEqual(prompts.await_count, 4)
        self.client.send_code_request.assert_awaited_once()
        self.client.sign_in.assert_awaited_with(password="test-password")
        self.assertEqual(list(self.archive.vault.iterdir()), [])
        self.assertNotIn("test-password", (self.archive.state / "api.json").read_text())


class DesktopFlow(unittest.TestCase):
    def test_large_transfer_allows_paging_and_normal_offline_startup(self):
        from main import run
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        with QEventLoop(app) as loop, TemporaryDirectory() as tmp:
            asyncio.set_event_loop(loop)
            async def scenario():
                arc = Archive(tmp)
                arc.replace_dialogs([(10, "Новости", "Группа", False)])
                client = MagicMock()
                batch = [message(i, file=(i == 100)) for i in range(100, 100 - PAGE, -1)]
                client.get_messages = AsyncMock(side_effect=[batch, [message(70, "Первая запись")]])
                client.send_read_acknowledge = AsyncMock()
                started, release = asyncio.Event(), asyncio.Event()
                async def download(msg, file):
                    started.set()
                    await release.wait()
                    Path(file).write_bytes(b"data")
                    return file
                client.download_media.side_effect = download
                window = Window(arc)
                window.reader = Reader(arc, client)
                window.show()
                window.dialogs.setCurrentRow(0)
                window.activate.click()
                await asyncio.wait_for(started.wait(), 5)
                try:
                    self.assertTrue(window.older.isEnabled())
                    self.assertIn("ещё не сохранён", window.feed.toPlainText())
                    window.older.click()
                    while window.busy:
                        await asyncio.sleep(0.01)
                    self.assertIn("Первая запись", window.feed.toPlainText())
                finally:
                    release.set()
                    await asyncio.gather(*window.tasks)
                    window.close()
                self.assertTrue(arc.note(10, 100)["ready"])
                arc.db.close()

                # Exercise the actual entry point against the same vault without credentials or network.
                task = asyncio.create_task(run(app, Path(tmp)))
                await asyncio.sleep(0.05)
                live = next(w for w in app.topLevelWidgets() if isinstance(w, Window) and w.isVisible())
                try:
                    live.dialogs.setCurrentRow(0)
                    self.assertIn("План отчёта.pdf", live.feed.toPlainText())
                    self.assertIsNone(live.reader)
                finally:
                    live.close()
                    await asyncio.wait_for(task, 3)
            loop.run_until_complete(scenario())
        asyncio.set_event_loop(None)

    def test_selection_paging_and_offline(self):
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        with QEventLoop(app) as loop, TemporaryDirectory() as tmp:
            asyncio.set_event_loop(loop)
            async def scenario():
                arc = Archive(tmp)
                arc.replace_dialogs([(10, "Новости", "Группа", False), (11, "Ещё чат", "Чат", False)])
                window = Window(arc)
                window.show()
                client = MagicMock()
                client.get_messages = AsyncMock(side_effect=[
                    [message(i) for i in range(100, 100 - PAGE, -1)], [message(70, "Начало ленты")]])
                client.send_read_acknowledge = AsyncMock()
                window.reader = Reader(arc, client)
                try:
                    window.dialogs.setCurrentRow(0)
                    self.assertTrue(window.activate.isVisible())
                    self.assertFalse(window.feed.isVisible())
                    client.get_messages.assert_not_awaited()
                    window.activate.click()
                    await asyncio.gather(*window.tasks)
                    self.assertIn("Статья дня", window.feed.toPlainText())
                    self.assertEqual(len(list(arc.folder(10).glob("*.md"))), PAGE)
                    window.older.click()
                    await asyncio.gather(*window.tasks)
                    self.assertIn("Начало ленты", window.feed.toPlainText())
                    client.get_messages.assert_awaited_with(10, limit=PAGE, offset_id=71)
                    window.dialogs.setCurrentRow(1)
                    self.assertTrue(window.activate.isVisible())
                    self.assertEqual(client.get_messages.await_count, 2)
                    window.reader = None
                    window.dialogs.setCurrentRow(0)
                    self.assertIn("Начало ленты", window.feed.toPlainText())
                finally:
                    window.close()
                    arc.db.close()
            loop.run_until_complete(scenario())
        asyncio.set_event_loop(None)
