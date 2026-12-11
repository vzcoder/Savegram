from datetime import datetime
from html import escape
from pathlib import Path
import re

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImageReader, QTextDocument
from PySide6.QtWidgets import QTextBrowser


def linked_text(text):
    parts = re.split(r'(https?://[^\s<>"\[\]]+)', text)
    return "".join(f'<a href="{escape(part, quote=True)}">{escape(part)}</a>'
                   if i % 2 else escape(part) for i, part in enumerate(parts)).replace("\n", "<br>")


class Feed(QTextBrowser):
    earlier = Signal()

    def __init__(self, archive):
        super().__init__()
        self.archive = archive
        self.chat_id = None
        self.setOpenLinks(False)
        self.anchorClicked.connect(self.open_local)
        self.setObjectName("feed")
        self.document().setDocumentMargin(22)
        self.setPlaceholderText("Сохранённые сообщения появятся здесь.")

    def wheelEvent(self, event):
        at_top = self.verticalScrollBar().value() == 0
        super().wheelEvent(event)
        if at_top and event.angleDelta().y() > 0:
            self.earlier.emit()

    def open_local(self, url):
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)
            return
        if self.chat_id is None or url.scheme() not in ("note", "asset"):
            return
        row = self.archive.note(self.chat_id, int(url.path()))
        if not row:
            return
        folder = self.archive.folder(self.chat_id)
        if url.scheme() == "note":
            path = folder / row["filename"]
            QDesktopServices.openUrl(QUrl("obsidian://open?path=" + bytes(QUrl.toPercentEncoding(str(path))).decode()))
        elif row["ready"]:
            path = folder / "media" / row["asset"]
            allowed = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".mp3", ".ogg", ".wav", ".pdf"}
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path if path.suffix.lower() in allowed else path.parent)))

    def show_rows(self, chat_id, rows, position="keep"):
        scroll = self.verticalScrollBar()
        old_value, old_max = scroll.value(), scroll.maximum()
        self.chat_id = chat_id
        folder = self.archive.folder(chat_id)
        parts = []
        previous_day = None
        for row in reversed(rows):
            date = datetime.fromisoformat(row["date"])
            if date.date() != previous_day:
                parts.append(f'<p align="center" style="color:#647675"><b>{date:%d.%m.%Y}</b></p>')
                previous_day = date.date()
            body = linked_text(row["body"])
            media = ""
            if row["asset"]:
                path = folder / "media" / row["asset"]
                if row["ready"] and path.is_file():
                    preview = ""
                    if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                        resource = QUrl(f'preview:{chat_id}/{row["asset"]}')
                        existing = self.document().resource(QTextDocument.ResourceType.ImageResource, resource)
                        if existing is None:
                            reader = QImageReader(str(path))
                            size = reader.size()
                            if size.isValid():
                                reader.setScaledSize(size.scaled(320, 190, Qt.AspectRatioMode.KeepAspectRatio))
                                image = reader.read()
                                if not image.isNull():
                                    self.document().addResource(QTextDocument.ResourceType.ImageResource, resource, image)
                                    existing = image
                        if existing is not None:
                            preview = f'<img src="{escape(resource.toString(), quote=True)}"><br>'
                    label = escape(row["asset"].split("-", 2)[-1])
                    media = f'<p>{preview}<a href="asset:{row["id"]}">{label}</a></p>'
                else:
                    media = '<p style="color:#85622c">Оригинал ещё не сохранён</p>'
            sender = escape(row["sender"])
            parts.append(f'<table width="100%" cellspacing="0" cellpadding="12"><tr><td bgcolor="#ffffff">'
                         f'<b style="color:#21645e">{sender}</b> &nbsp; '
                         f'<a style="color:#6d7f7d" href="note:{row["id"]}">{date:%H:%M}</a>'
                         f'<p>{body}</p>{media}</td></tr></table><br>')
        self.setHtml("".join(parts))
        if position == "bottom" or (old_max == old_value and position == "keep"):
            scroll.setValue(scroll.maximum())
        elif position == "prepend":
            scroll.setValue(old_value + max(0, scroll.maximum() - old_max))
        else:
            scroll.setValue(old_value)
