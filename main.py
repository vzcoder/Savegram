import asyncio
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QMessageBox
from qasync import QEventLoop

from savegram.archive import Archive
from savegram.window import Window


async def run(app, root):
    archive = Archive(root)
    lock = QLockFile(str(archive.state / "app.lock"))
    if not lock.tryLock(0):
        QMessageBox.information(None, "Savegram", "Это хранилище уже открыто в другом окне Savegram.")
        archive.db.close()
        return
    # A killed process can leave its unpublished downloads in private storage.
    for part in archive.state.glob("download-*.part"):
        part.unlink(missing_ok=True)
    closed = asyncio.Event()
    app.lastWindowClosed.connect(closed.set)
    window = Window(archive)
    window.show()
    try:
        if (archive.state / "api.json").is_file():
            window.start_connect(False)
        await closed.wait()
    finally:
        tasks = list(window.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if window.reader:
            await window.reader.client.disconnect()
        archive.db.close()
        lock.unlock()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName("Savegram")
    app.setQuitOnLastWindowClosed(False)
    with QEventLoop(app) as loop:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(run(app, Path(__file__).resolve().parent))
