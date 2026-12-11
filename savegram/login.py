import asyncio
import json
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit
from telethon import TelegramClient, errors

from .archive import atomic_text


async def form(parent, title, hint, fields):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(390)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    layout = QFormLayout(dialog)
    info = QLabel(hint)
    info.setWordWrap(True)
    info.setOpenExternalLinks(True)
    layout.addRow(info)
    inputs = []
    for caption, secret in fields:
        field = QLineEdit()
        if secret:
            field.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addRow(caption, field)
        inputs.append(field)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Продолжить")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)
    done = asyncio.get_running_loop().create_future()
    dialog.finished.connect(lambda result: None if done.done() else done.set_result(result))
    dialog.open()
    try:
        if await done != QDialog.DialogCode.Accepted:
            raise asyncio.CancelledError
        return [field.text() for field in inputs]
    finally:
        dialog.close()
        dialog.deleteLater()


async def connect(parent, archive, interactive):
    config = archive.state / "api.json"
    if config.exists():
        credentials = json.loads(config.read_text("utf-8"))
    elif interactive:
        api_id, api_hash = await form(parent, "Подключение к Telegram",
            'Создайте приложение в разделе <a href="https://my.telegram.org/apps">API development tools</a>. Введите его ключи один раз на этом компьютере.',
            [("API ID", False), ("API hash", True)])
        if not api_id.strip().isdigit() or not re.fullmatch("[0-9a-fA-F]{32}", api_hash.strip()):
            raise ValueError("Проверьте API ID и API hash приложения.")
        credentials = {"api_id": int(api_id), "api_hash": api_hash.strip()}
    else:
        return None

    client = TelegramClient(str(archive.state / "telegram"), **credentials, receive_updates=False,
                            device_model="Savegram Desktop", app_version="0.1.0",
                            connection_retries=1, request_retries=1, flood_sleep_threshold=0, timeout=10)
    try:
        await asyncio.wait_for(client.connect(), 25)
        if not await client.is_user_authorized():
            if not interactive:
                await client.disconnect()
                return None
            phone, = await form(parent, "Вход в Telegram", "Введите номер своего аккаунта с кодом страны.",
                                [("Номер телефона", False)])
            sent = await client.send_code_request(phone.strip())
            hint = "Введите код входа, который прислал Telegram."
            while True:
                code, = await form(parent, "Код Telegram", hint, [("Код", False)])
                try:
                    await client.sign_in(phone.strip(), code.strip(), phone_code_hash=sent.phone_code_hash)
                    break
                except errors.PhoneCodeInvalidError:
                    hint = "Код не подошёл. Проверьте последнее сообщение от Telegram."
                except errors.SessionPasswordNeededError:
                    hint = "Для аккаунта включена двухэтапная проверка."
                    while True:
                        password, = await form(parent, "Облачный пароль", hint, [("Пароль", True)])
                        try:
                            await client.sign_in(password=password)
                            break
                        except errors.PasswordHashInvalidError:
                            hint = "Пароль не подошёл. Введите облачный пароль Telegram."
                    break
        account = await client.get_me()
        archive.bind_account(account.id)
        atomic_text(config, json.dumps(credentials))
        return client
    except BaseException:
        await client.disconnect()
        raise
