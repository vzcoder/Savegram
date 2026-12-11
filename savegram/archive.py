"""Local dialog catalog and durable, Obsidian-readable pages."""
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote


def safe_name(value, fallback="Без названия", limit=64):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f#\[\]^]', " ", value)
    value = " ".join(value.split()).strip(" .")
    value = value.encode("utf-16-le")[:limit * 2].decode("utf-16-le", "ignore").rstrip(" .")
    if re.fullmatch(r"(con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])(?:\..*)?", value, re.I):
        value = "_" + value
    return value or fallback


def atomic_text(path, content):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


@dataclass(frozen=True)
class Entry:
    id: int
    date: datetime
    sender: str
    text: str
    attachment: str = ""
    key: str = ""
    size: int = 0


class Archive:
    def __init__(self, root):
        self.vault = Path(root) / "Vault"
        self.state = Path(root) / ".savegram"
        self.vault.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.state / "catalog.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS chats (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
                protected INTEGER NOT NULL, position INTEGER, folder TEXT UNIQUE COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS notes (
                chat INTEGER, id INTEGER, date TEXT, sender TEXT, body TEXT,
                filename TEXT, asset TEXT, size INTEGER, ready INTEGER,
                PRIMARY KEY(chat, id));
        """)

    def bind_account(self, account_id):
        row = self.db.execute("SELECT id FROM account").fetchone()
        if row and row["id"] != account_id:
            raise ValueError("Это хранилище принадлежит другому аккаунту. Для нового аккаунта используйте отдельную папку Savegram.")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO account VALUES (?)", (account_id,))

    def replace_dialogs(self, dialogs):
        with self.db:
            self.db.execute("UPDATE chats SET position=NULL")
            self.db.executemany("""
                INSERT INTO chats(id,title,kind,protected,position) VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, kind=excluded.kind,
                    protected=excluded.protected, position=excluded.position
            """, ((*d, i) for i, d in enumerate(dialogs)))

    def chats(self):
        return self.db.execute("""SELECT * FROM chats WHERE position IS NOT NULL OR folder IS NOT NULL
                               ORDER BY position IS NULL, position, title""").fetchall()

    def chat(self, chat_id):
        return self.db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()

    def activate(self, chat_id):
        chat = self.chat(chat_id)
        if chat["protected"]:
            raise ValueError("В этом диалоге включена защита содержимого.")
        if chat["folder"]:
            return
        base = safe_name(chat["title"])
        candidate = self.vault / base
        suffix = 0
        while candidate.exists() or self.db.execute("SELECT 1 FROM chats WHERE folder=? COLLATE NOCASE", (candidate.name,)).fetchone():
            suffix += 1
            candidate = self.vault / (f"{base} ({chat_id})" if suffix == 1 else f"{base} ({chat_id}-{suffix})")
        candidate.mkdir()
        with self.db:
            self.db.execute("UPDATE chats SET folder=? WHERE id=?", (candidate.name, chat_id))

    def folder(self, chat_id):
        chat = self.chat(chat_id)
        if not chat or not chat["folder"]:
            raise ValueError("Сначала активируйте чтение диалога.")
        return self.vault / chat["folder"]

    def rows(self, chat_id, limit):
        return self.db.execute("SELECT * FROM notes WHERE chat=? ORDER BY id DESC LIMIT ?", (chat_id, limit)).fetchall()

    def note(self, chat_id, msg_id):
        return self.db.execute("SELECT * FROM notes WHERE chat=? AND id=?", (chat_id, msg_id)).fetchone()

    def pending(self, chat_id):
        return [r[0] for r in self.db.execute("SELECT id FROM notes WHERE chat=? AND asset!='' AND ready=0 ORDER BY id DESC", (chat_id,))]

    def save(self, chat_id, entry):
        folder = self.folder(chat_id)
        folder.mkdir(exist_ok=True)
        old = self.note(chat_id, entry.id)
        date = entry.date.astimezone()
        snippet = safe_name(" ".join((entry.text or entry.attachment).split()[:8]), "Сообщение")
        name = old["filename"] if old else f"{date:%Y-%m-%d %H-%M-%S} {snippet} — {entry.id}.md"
        asset = ""
        if entry.attachment:
            original = Path(safe_name(entry.attachment, "Файл", 100))
            asset = f"{entry.id}-{entry.key}-{safe_name(original.stem, 'Файл', 52)}{original.suffix[:12]}"
        target = folder / "media" / asset
        ready = bool(asset and target.is_file() and (not entry.size or target.stat().st_size == entry.size))
        values = (chat_id, entry.id, date.isoformat(), entry.sender, entry.text, name, asset, entry.size, ready)
        if old and tuple(old) == values and (folder / name).is_file():
            return old
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?,?,?,?)", values)
            row = self.note(chat_id, entry.id)
            self.write_note(row)
        return row

    def write_note(self, row):
        # Quote strings using JSON, a valid YAML scalar representation.
        sender = json.dumps(row["sender"], ensure_ascii=False)
        front = f'---\ntelegram_chat_id: "{row["chat"]}"\ntelegram_message_id: {row["id"]}\ndate: {row["date"]}\nauthor: {sender}\n---\n\n'
        # Telegram text is plain input. Literal HTML or embeds must stay text in Obsidian.
        body = escape(row["body"], quote=False).replace("\\", "\\\\").replace("[", "\\[")
        if row["asset"]:
            if row["ready"]:
                prefix = "!" if Path(row["asset"]).suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mp3", ".ogg", ".pdf"} else ""
                body += f'\n\n{prefix}[Вложение](media/{quote(row["asset"], safe=".-_")})'
            else:
                body += "\n\n*Оригинал вложения ожидает загрузки.*"
        atomic_text(self.folder(row["chat"]) / row["filename"], front + body.strip() + "\n")

    def finish_asset(self, row, temporary):
        current = self.note(row["chat"], row["id"])
        if not current or current["asset"] != row["asset"]:
            return
        if not temporary.is_file() or (row["size"] and temporary.stat().st_size != row["size"]):
            raise OSError("Telegram передал неполный файл.")
        destination = self.folder(row["chat"]) / "media" / row["asset"]
        destination.parent.mkdir(exist_ok=True)
        temporary.replace(destination)
        with self.db:
            self.db.execute("UPDATE notes SET ready=1 WHERE chat=? AND id=?", (row["chat"], row["id"]))
            self.write_note(self.note(row["chat"], row["id"]))
