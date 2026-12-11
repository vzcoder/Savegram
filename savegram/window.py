import asyncio
import time
from html import escape

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QPushButton, QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)
from telethon import errors, functions

from .feed import Feed
from .login import connect
from .reader import PAGE, Reader


STYLE = """
QWidget {font: 10pt 'Segoe UI'; color: #203936;}
QMainWindow, QWidget#main {background: #f3f5f2;}
QWidget#rail {background: #203b38;}
#rail QLabel {color: #eef5f0;}
QLabel#brand {font-size: 21pt; font-weight: 700;}
QLabel#title {font-size: 16pt; font-weight: 650;}
QLabel#gate {font-size: 17pt; font-weight: 600;}
QLabel#muted {color: #5a6f6c;}
QPushButton {background: #ffffff; border: 1px solid #aabbb5; border-radius: 6px; padding: 6px 12px;}
QPushButton:hover {background: #e1ede6;}
QPushButton:disabled {color: #93a19d;}
QPushButton#primary {background: #176456; color: white; border: 0; padding: 10px 20px;}
QPushButton#primary:hover {background: #207663;}
QLineEdit {padding: 7px; border: 1px solid #aebfba; border-radius: 6px; background:white;}
QListWidget {background: #203b38; border: none; outline: none;}
QListWidget::item {padding: 10px 6px; border-bottom: 1px solid #35514d;}
QListWidget::item:selected {background: #385e58; border-radius: 4px;}
QTextBrowser#feed {background:#edf1ed; border:0; selection-background-color:#83bbb0;}
QStatusBar {background:#e5ece6; color:#435c55;}
"""


def button(label, handler, primary=False):
    widget = QPushButton(label)
    widget.clicked.connect(handler)
    if primary:
        widget.setObjectName("primary")
    return widget


def label(text="", name=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(name)
    return widget


class Window(QMainWindow):
    def __init__(self, archive):
        super().__init__()
        self.archive = archive
        self.reader = None
        self.current = None
        self.topic = None
        self.tasks = set()
        self.busy = set()
        self.queue = {}
        self.transferring = None
        self.media_task = None
        self.cursor = {}
        self.ended = set()
        self.limits = {}
        self.messages = {}
        self.ads = {}
        self.ad_seen = set()
        self.connecting = False
        self.setWindowTitle("Savegram")
        self.resize(1030, 740)
        self.setMinimumSize(700, 460)
        self.setStyleSheet(STYLE)

        split = QSplitter()
        self.setCentralWidget(split)
        rail = QWidget(objectName="rail")
        rail.setMinimumWidth(215)
        left = QVBoxLayout(rail)
        left.setContentsMargins(16, 20, 16, 12)
        left.addWidget(label("Savegram", "brand"))
        self.search = QLineEdit(placeholderText="Найти диалог")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter_list)
        left.addWidget(self.search)
        self.dialogs = QListWidget()
        self.dialogs.currentItemChanged.connect(self.select)
        left.addWidget(self.dialogs)
        self.connection = button("Войти в Telegram", lambda: self.start_connect(True))
        left.addWidget(self.connection)
        left.addWidget(button("Открыть хранилище", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(archive.vault)))))
        split.addWidget(rail)

        main = QWidget(objectName="main")
        right = QVBoxLayout(main)
        right.setContentsMargins(16, 16, 16, 8)
        head = QHBoxLayout()
        self.title = label("Диалоги", "title")
        self.title.setWordWrap(True)
        head.addWidget(self.title, 1)
        self.refresh = button("Обновить", lambda: self.load())
        head.addWidget(self.refresh)
        right.addLayout(head)
        self.topics = QComboBox()
        self.topics.setAccessibleName("Темы группы")
        self.topics.currentIndexChanged.connect(self.select_topic)
        right.addWidget(self.topics)
        self.stack = QStackedWidget()
        gate = QWidget()
        center = QVBoxLayout(gate)
        center.addStretch()
        self.gate_title = label("", "gate")
        self.gate_hint = label("", "muted")
        self.gate_hint.setWordWrap(True)
        for widget in (self.gate_title, self.gate_hint):
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            center.addWidget(widget)
        self.activate = button("Активировать чтение", self.activate_selected, True)
        center.addWidget(self.activate, alignment=Qt.AlignmentFlag.AlignHCenter)
        center.addStretch()
        self.stack.addWidget(gate)
        view = QWidget()
        thread = QVBoxLayout(view)
        thread.setContentsMargins(0, 0, 0, 0)
        self.older = button("Более ранние сообщения", lambda: self.load(True))
        thread.addWidget(self.older, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.ad = QLabel()
        self.ad.setWordWrap(True)
        self.ad.setFrameShape(QFrame.Shape.StyledPanel)
        self.ad.setMargin(7)
        self.ad.linkActivated.connect(self.open_ad)
        self.feed = Feed(archive)
        self.feed.earlier.connect(lambda: self.load(True))
        self.feed.verticalScrollBar().valueChanged.connect(self.show_ad)
        thread.addWidget(self.feed, 1)
        thread.addWidget(self.ad)
        self.ad.hide()
        self.stack.addWidget(view)
        right.addWidget(self.stack)
        split.addWidget(main)
        split.setStretchFactor(1, 1)
        split.setSizes([290, 740])
        self.populate()
        self.display()

    def launch(self, coroutine, chat_id=None):
        async def handle():
            try:
                await coroutine
            except errors.FloodWaitError as exc:
                self.status(f"Telegram просит подождать {exc.seconds} с.", chat_id)
            except (TimeoutError, ConnectionError, OSError) as exc:
                self.status(f"Операция прервана. Сохранённое доступно. {exc or 'Истекло время ожидания.'}", chat_id)
            except Exception as exc:
                self.status(f"Не удалось выполнить операцию. {exc}", chat_id)
        task = asyncio.create_task(handle())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def status(self, text, chat_id=None):
        if chat_id is not None:
            self.messages[chat_id] = text
        if chat_id is None or chat_id == self.current:
            self.statusBar().showMessage(text)

    def populate(self):
        self.dialogs.blockSignals(True)
        self.dialogs.clear()
        for chat in self.archive.chats():
            item = QListWidgetItem(chat["title"])
            item.setData(Qt.ItemDataRole.UserRole, chat["id"])
            item.setToolTip(chat["kind"] + (" · чтение активно" if chat["folder"] else " · чтение выключено"))
            item.setForeground(QColor("#eef6ed" if chat["folder"] else "#aebbb8"))
            font = item.font()
            font.setBold(bool(chat["folder"]))
            item.setFont(font)
            self.dialogs.addItem(item)
            if chat["id"] == self.current:
                self.dialogs.setCurrentItem(item)
        self.dialogs.blockSignals(False)
        self.filter_list()

    def filter_list(self):
        term = self.search.text().casefold()
        for i in range(self.dialogs.count()):
            item = self.dialogs.item(i)
            item.setHidden(term not in item.text().casefold())

    def select(self, item, previous=None):
        self.current = item.data(Qt.ItemDataRole.UserRole) if item else None
        self.topic = None
        self.display()
        if self.current is not None and self.archive.chat(self.current)["folder"] and self.reader:
            self.load()

    def display(self):
        chat = self.archive.chat(self.current)
        active = bool(chat and chat["folder"])
        self.populate_topics(chat)
        self.stack.setCurrentIndex(1 if active else 0)
        self.refresh.setVisible(active)
        self.title.setText(chat["title"] if chat else "Диалоги")
        self.activate.setVisible(bool(chat and not active and not chat["protected"]))
        if not active:
            self.feed.clear()
            self.feed.chat_id = None
            if chat:
                self.gate_title.setText("Чтение выключено")
                self.gate_hint.setText("Владелец запретил сохранение содержимого." if chat["protected"]
                                       else "После активации сообщения и вложения будут сохраняться при чтении.")
            else:
                self.gate_title.setText("Выберите диалог" if self.dialogs.count() else "Подключите Telegram")
                self.gate_hint.setText("" if self.dialogs.count() else "Войдите в аккаунт, чтобы выбрать чаты для офлайн-чтения.")
        else:
            self.draw(self.current, "bottom")
        self.ad.hide()
        self.controls()
        self.status(self.messages.get(self.current, "Локальное хранилище" if not self.reader else "Telegram подключён"))

    def draw(self, chat_id, position="keep"):
        if chat_id == self.current:
            key = (chat_id, self.topic)
            rows = [] if self.topic == 0 else self.archive.rows(chat_id, self.limits.get(key, PAGE), self.topic)
            self.feed.setPlaceholderText("Выберите тему группы." if self.topic == 0 else "Сохранённые сообщения появятся здесь.")
            self.feed.show_rows(chat_id, rows, position)
            QTimer.singleShot(0, self.show_ad)

    def populate_topics(self, chat):
        forum = bool(chat and chat["folder"] and chat["kind"] == "Форум")
        self.topics.setVisible(forum)
        self.topics.blockSignals(True)
        self.topics.clear()
        if forum:
            self.topics.addItem("Выберите тему группы", 0)
            for row in self.archive.topics(chat["id"]):
                self.topics.addItem(row["title"], row["id"])
            if self.archive.unclassified(chat["id"]):
                self.topics.addItem("Тема пока не определена", -1)
            self.topics.setCurrentIndex(max(0, self.topics.findData(self.topic)))
        self.topic = self.topics.currentData() if forum else None
        self.topics.blockSignals(False)
        self.older.setVisible(self.topic != 0)

    def select_topic(self):
        self.topic = self.topics.currentData()
        self.draw(self.current, "bottom")
        self.older.setVisible(self.topic != 0)
        self.controls()
        self.load()

    def controls(self):
        self.connection.setEnabled(not self.connecting)
        self.connection.setText("Подключение…" if self.connecting else "Обновить диалоги" if self.reader else "Войти в Telegram")
        self.refresh.setEnabled((self.current, self.topic) not in self.busy)
        self.older.setEnabled((self.current, self.topic) not in self.busy)

    def start_connect(self, interactive):
        if not self.connecting:
            self.connecting = True
            self.controls()
            self.launch(self.sync(interactive))

    async def sync(self, interactive):
        try:
            if not self.reader:
                client = await connect(self, self.archive, interactive)
                if client is None:
                    return
                self.reader = Reader(self.archive, client)
            elif not self.reader.client.is_connected():
                await self.reader.client.connect()
            self.status("Получаю список диалогов…")
            await self.reader.catalog()
            self.populate()
            self.display()
            self.status(f"Диалогов в списке · {self.dialogs.count()}")
            if self.current and self.archive.chat(self.current)["folder"]:
                self.load()
        finally:
            self.connecting = False
            self.controls()

    def activate_selected(self):
        if self.current is None:
            return
        try:
            self.archive.activate(self.current)
        except (ValueError, OSError) as exc:
            self.status(str(exc))
            return
        self.populate()
        self.display()
        self.load()

    def load(self, older=False):
        chat_id = self.current
        chat = self.archive.chat(chat_id)
        key = (chat_id, self.topic)
        if not chat or not chat["folder"] or key in self.busy:
            return
        if older:
            if self.topic == 0:
                return
            self.limits[key] = self.limits.get(key, PAGE) + PAGE
            self.draw(chat_id, "prepend")
        if self.topic == -1:
            self.status("Локальные заметки без подтверждённой темы.", chat_id)
            return
        if not self.reader or chat["protected"] or chat["position"] is None:
            self.status("Локальная история. Для получения новых сообщений подключитесь к Telegram.", chat_id)
            return
        if older and key in self.ended:
            self.status("Начало истории.", chat_id)
            return
        self.busy.add(key)
        self.controls()
        self.launch(self.fetch(chat_id, older, self.topic), chat_id)

    async def fetch(self, chat_id, older, topic):
        reader = self.reader
        key = (chat_id, topic)
        try:
            self.status("Загружаю историю…", chat_id)
            if not reader.client.is_connected():
                await reader.client.connect()
            if topic == 0:
                await reader.prepare_forum(chat_id)
                if self.current == chat_id:
                    self.populate_topics(self.archive.chat(chat_id))
                    self.draw(chat_id)
                    self.status("Выберите тему для чтения.", chat_id)
                return
            # The server cursor stays independent from cached pages, which may contain gaps.
            before = self.cursor.get(key, 0) if older else 0
            ids, assets = await reader.page(chat_id, before, topic)
            self.cursor[key] = min(ids, default=before)
            if len(ids) < PAGE:
                self.ended.add(key)
            else:
                self.ended.discard(key)
            if (self.current, self.topic) == key:
                self.draw(chat_id, "prepend" if older else "bottom")
            self.status("Страница сохранена" if ids else "Сообщений больше нет", chat_id)
            for msg, row in assets:
                self.enqueue(chat_id, msg, row)
            if not older:
                queued = {msg_id for peer, msg_id in self.queue if peer == chat_id}
                queued.update(msg.id for msg, _ in assets)
                if self.transferring and self.transferring[0] == chat_id:
                    queued.add(self.transferring[1])
                async for msg, row in reader.retry(chat_id, queued):
                    self.enqueue(chat_id, msg, row)
                if (self.current, self.topic) == key and ids:
                    if topic is None:
                        await reader.client.send_read_acknowledge(chat_id, max_id=max(ids))
                    else:
                        await reader.client(functions.messages.ReadDiscussionRequest(chat_id, topic, max(ids)))
                if self.current == chat_id:
                    await self.fetch_ad(chat_id)
        finally:
            self.busy.discard(key)
            self.controls()

    def enqueue(self, chat_id, msg, row):
        key = (chat_id, msg.id)
        if self.transferring != (*key, row["asset"]):
            self.queue[key] = (msg, row)
        if self.media_task is None or self.media_task.done():
            self.media_task = self.launch(self.download_queue())

    async def download_queue(self):
        try:
            while self.queue:
                key = next(iter(self.queue))
                chat_id, msg_id = key
                msg, row = self.queue.pop(key)
                self.transferring = (chat_id, msg_id, row["asset"])
                self.status(f"Сохраняю оригинал · {row['asset'].split('-', 2)[-1]}", chat_id)
                try:
                    await self.reader.download(chat_id, msg, row)
                except errors.FloodWaitError as exc:
                    self.queue.clear()
                    self.status(f"Telegram просит подождать {exc.seconds} с. Затем нажмите «Обновить».", chat_id)
                    break
                except (ConnectionError, TimeoutError) as exc:
                    self.queue.clear()
                    self.status(f"Связь прервана. Для повтора нажмите «Обновить». {exc}", chat_id)
                    break
                except (OSError, errors.RPCError, ValueError) as exc:
                    self.status(f"Оригинал не сохранён. {exc}", chat_id)
                    continue
                self.draw(chat_id)
                pending = self.archive.pending(chat_id)
                self.status(f"Ожидают оригинала · {len(pending)}" if pending else "Все оригиналы страницы сохранены", chat_id)
        finally:
            self.transferring = None
            self.media_task = None

    async def fetch_ad(self, chat_id):
        if self.archive.chat(chat_id)["kind"] not in ("Канал", "Бот"):
            return
        if self.ads.get(chat_id, (0,))[0] < time.monotonic():
            result = await self.reader.client(functions.messages.GetSponsoredMessagesRequest(peer=chat_id))
            ads = getattr(result, "messages", [])
            self.ads[chat_id] = time.monotonic() + 300, next(iter(ads), None)
        self.show_ad()

    def show_ad(self):
        chat_id = self.current
        expires, ad = self.ads.get(chat_id, (0, None))
        scroll = self.feed.verticalScrollBar()
        bot = bool(ad and self.archive.chat(chat_id)["kind"] == "Бот")
        edge = scroll.value() == (0 if bot else scroll.maximum())
        if not ad or not edge or expires < time.monotonic() or self.feed.chat_id != chat_id:
            self.ad.hide()
            return
        layout = self.stack.widget(1).layout()
        index = 1 if bot else layout.count() - 1
        if layout.indexOf(self.ad) != index:
            layout.insertWidget(index, self.ad)
        caption = "Рекомендовано" if ad.recommended else "Реклама"
        self.ad.setText(f'{caption} · <b>{escape(ad.title)}</b><br>{escape(ad.message)} '
                        f'<a href="sponsor">{escape(ad.button_text)}</a>')
        self.ad.show()
        if self.isActiveWindow() and ad.random_id not in self.ad_seen and self.ad.height() >= self.ad.heightForWidth(self.ad.width()):
            self.ad_seen.add(ad.random_id)
            self.launch(self.reader.client(functions.messages.ViewSponsoredMessageRequest(random_id=ad.random_id)), chat_id)

    def open_ad(self, _):
        _, ad = self.ads.get(self.current, (0, None))
        if not ad:
            return
        url = QUrl(ad.url)
        if url.scheme() not in ("https", "http", "tg"):
            return
        dialog = QMessageBox(QMessageBox.Icon.Question, "Переход по ссылке", url.toDisplayString(),
                             QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Cancel, self)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        def finish(result):
            if result == QMessageBox.StandardButton.Open:
                QDesktopServices.openUrl(url)
                self.launch(self.reader.client(functions.messages.ClickSponsoredMessageRequest(random_id=ad.random_id)))
            dialog.deleteLater()
        dialog.finished.connect(finish)
        dialog.open()
