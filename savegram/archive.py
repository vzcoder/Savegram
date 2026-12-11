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
            CREATE TABLE IF NOT EXISTS topics (
                chat INTEGER, id INTEGER, title TEXT, folder TEXT,
                PRIMARY KEY(chat, id));
        """)
        if "topic" not in {r["name"] for r in self.db.execute("PRAGMA table_info(notes)")}:
            self.db.execute("ALTER TABLE notes ADD COLUMN topic INTEGER")
            self.db.commit()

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

    def rows(self, chat_id, limit, topic=None):
        if topic is not None:
            return self.db.execute("""SELECT * FROM notes WHERE chat=? AND COALESCE(topic,-1)=?
                                   ORDER BY id DESC LIMIT ?""", (chat_id, topic, limit)).fetchall()
        return self.db.execute("SELECT * FROM notes WHERE chat=? ORDER BY id DESC LIMIT ?", (chat_id, limit)).fetchall()

    def topics(self, chat_id):
        return self.db.execute("SELECT * FROM topics WHERE chat=? ORDER BY id!=1, title COLLATE NOCASE", (chat_id,)).fetchall()

    def store_topic(self, chat_id, topic, title):
        folder = f"Темы/{safe_name(title, 'Тема', 45)} — {topic}"
        with self.db:
            self.db.execute("""INSERT INTO topics VALUES (?,?,?,?) ON CONFLICT(chat,id)
                            DO UPDATE SET title=excluded.title""", (chat_id, topic, title, folder))

    def topic_folder(self, chat_id, topic):
        row = self.db.execute("SELECT folder FROM topics WHERE chat=? AND id=?", (chat_id, topic)).fetchone()
        if row:
            return row[0]
        title = "Общая" if topic == 1 else f"Тема {topic}"
        self.store_topic(chat_id, topic, title)
        return self.topic_folder(chat_id, topic)

    def unclassified(self, chat_id):
        return [r[0] for r in self.db.execute("SELECT id FROM notes WHERE chat=? AND topic IS NULL", (chat_id,))]

    def assign_topic(self, chat_id, msg_id, topic):
        row = self.note(chat_id, msg_id)
        if not row or row["topic"] == topic:
            return
        root = self.folder(chat_id)
        old = root / row["filename"]
        relative = Path(self.topic_folder(chat_id, topic)) / old.name
        new = root / relative
        new.parent.mkdir(parents=True, exist_ok=True)
        # If interrupted after rename, resume from the new path on the next pass.
        if old != new and old.exists():
            if new.exists():
                raise FileExistsError(f"Файл темы уже существует: {new.name}")
            old.rename(new)
        if not new.is_file():
            raise FileNotFoundError(f"Не найдена сохранённая заметка {old.name}")
        if row["asset"]:
            data = new.read_bytes()
            old_link = self.asset_link(row["filename"], row["asset"])
            new_link = self.asset_link(relative, row["asset"])
            changed = data.replace(f"[Вложение]({old_link})".encode(), f"[Вложение]({new_link})".encode())
            if changed != data:
                tmp = new.with_suffix(".md.tmp")
                tmp.write_bytes(changed)
                tmp.replace(new)
        with self.db:
            self.db.execute("UPDATE notes SET filename=?, topic=? WHERE chat=? AND id=?",
                            (relative.as_posix(), topic, chat_id, msg_id))

    @staticmethod
    def asset_link(filename, asset):
        prefix = "../" * (len(Path(filename).parts) - 1)
        return prefix + "media/" + quote(asset, safe=".-_")

    def note(self, chat_id, msg_id):
        return self.db.execute("SELECT * FROM notes WHERE chat=? AND id=?", (chat_id, msg_id)).fetchone()

    def pending(self, chat_id):
        return [r[0] for r in self.db.execute("SELECT id FROM notes WHERE chat=? AND asset!='' AND ready=0 ORDER BY id DESC", (chat_id,))]

    def save(self, chat_id, entry, topic=None):
        folder = self.folder(chat_id)
        folder.mkdir(exist_ok=True)
        if topic is not None:
            self.assign_topic(chat_id, entry.id, topic)
        old = self.note(chat_id, entry.id)
        date = entry.date.astimezone()
        snippet = safe_name(" ".join((entry.text or entry.attachment).split()[:8]), "Сообщение")
        name = old["filename"] if old else f"{date:%Y-%m-%d %H-%M-%S} {snippet} — {entry.id}.md"
        if not old and topic is not None:
            name = f"{self.topic_folder(chat_id, topic)}/{name}"
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
        asset = ""
        if entry.attachment:
            original = Path(safe_name(entry.attachment, "Файл", 100))
            asset = f"{entry.id}-{entry.key}-{safe_name(original.stem, 'Файл', 52)}{original.suffix[:12]}"
        target = folder / "media" / asset
        ready = bool(asset and target.is_file() and (not entry.size or target.stat().st_size == entry.size))
        values = (chat_id, entry.id, date.isoformat(), entry.sender, entry.text, name, asset, entry.size, ready,
                  topic if topic is not None or not old else old["topic"])
        if old and tuple(old) == values and (folder / name).is_file():
            return old
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?,?,?,?,?)", values)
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
                body += f'\n\n{prefix}[Вложение]({self.asset_link(row["filename"], row["asset"])})'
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
