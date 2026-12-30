"""Russian texts of the tui area: {English text: Russian text}. See the package docstring (live_recorder/i18n/__init__.py).

The Russian is word for word what the console said before it was translated. The markup of the texts ([b], [dim], [#ffb454]) is
part of them: keep it as it is."""
from __future__ import annotations

TEXTS: dict[str, str] = {
    # --- the keys in the footer and the buttons of the toolbar (tui/app.py) ---
    "automatic broadcast recording": "автоматическая запись эфиров",
    "Add": "Добавить",
    "Start": "Старт",
    "Stop": "Стоп",
    "Browser": "Браузер",
    "Dashboard": "Сайт",
    "Check": "Проверить",
    "Remove": "Удалить",
    "Import": "Импорт",
    "Recordings": "Записи",
    "Backlog": "Накопленное",
    "Pause rec.": "Пауза",
    "Quit": "Выход",
    # --- the top of the screen, the summary line ---
    "Broadcasts are found and recorded automatically": "Эфиры находятся и записываются автоматически",
    "Broadcasts are found and recorded automatically · dashboard {url}  (W to open)": (
        "Эфиры находятся и записываются автоматически · сайт {url}  (W — открыть)"
    ),
    "Monitoring is starting…": "Мониторинг запускается…",
    "Recording [b #ff4f87]{recording}[/]   Online [b #ffb454]{online}[/]   Rooms [b #d7e1ea]{rooms}[/]{parked}{holds}": (
        "[b #ff4f87]{recording}[/]  запись   [b #ffb454]{online}[/]  онлайн   [b #d7e1ea]{rooms}[/]  комнат{parked}{holds}"
    ),
    "   Off [b #6f7f91]{off}[/]": "   [b #6f7f91]{off}[/]  выкл",
    "   [b #ffb454]recording paused[/]": "   [b #ffb454]пауза записи[/]",
    "   [b #ff6b6b]low disk space: recording suspended[/]": "   [b #ff6b6b]мало места: запись приостановлена[/]",
    "   [b #ffb454]low disk space: recording favorites only[/]": "   [b #ffb454]мало места: пишутся избранные[/]",
    # --- the notes about the services and the notifications of the console (tui/app.py) ---
    "The dashboard is not running: the ports are in use (details are in the log)": (
        "Сайт управления не запущен: порты заняты (подробности в журнале)"
    ),
    "Telegram bot is off: {note}": "Telegram-бот выключен: {note}",
    "Telegram bot: {text}": "Telegram-бот: {text}",
    "The dashboard is off or not running": "Сайт управления выключен или не запущен",
    "Could not open the browser. Dashboard address: {url}": "Не удалось открыть браузер. Адрес сайта: {url}",
    "The room list is empty": "Список комнат пуст",
    "This room has already been removed from the list": "Эта комната уже удалена из списка",
    "Room ready": "Комната готова",
    "Looking up the streamer on Tango…": "Ищу стримера в Tango…",
    "Adding": "Добавление",
    "Could not add: {error}": "Не удалось добавить: {error}",
    "{name} removed from the list": "{name} удалена из списка",
    "Monitoring is off: press “Start” ({name})": "Мониторинг выключен: нажмите «Старт» ({name})",
    "Status update": "Обновление статуса",
    "{name} opened in the browser": "{name} открыта в браузере",
    "Broadcast": "Эфир",
    "Could not open the browser. Link: {url}": "Не удалось открыть браузер. Ссылка: {url}",
    "Monitoring is already on: {name}": "Мониторинг уже включён: {name}",
    "Monitoring on: {name} (starts once the previous recording is closed)": (
        "Мониторинг включён: {name} (начнётся, как только закроется прошлая запись)"
    ),
    "Monitoring on: {name}": "Мониторинг включён: {name}",
    "Monitoring is already off: {name}": "Мониторинг уже выключен: {name}",
    "Recording pause": "Пауза записи",
    "Import finished": "Импорт завершён",
    "Could not open the folder": "Не удалось открыть папку",
    # --- the questions (tui/app.py, tui/backlog.py) ---
    "Remove room?": "Удалить комнату?",
    "{name}\n\nRecorded videos stay on disk.": "{name}\n\nЗаписанные видео останутся на диске.",
    "Stop recording?": "Остановить запись?",
    "{name}\n\nRecording is in progress. The current part will be closed properly and uploaded to Telegram as usual. "
    "Until you press “Start”, this room will not be recorded.": (
        "{name}\n\nИдёт запись. Текущая часть будет корректно закрыта и уйдёт в Telegram как обычно. "
        "Пока вы не нажмёте «Старт», эта комната записываться не будет."
    ),
    "Stop recording": "Остановить",
    "Pause recording?": "Приостановить запись?",
    "Recording now: {recording}.\nThe parts will be closed properly and uploaded to Telegram. New recordings will not "
    "start until you press “Pause” again; uploading to Telegram continues.": (
        "Сейчас идёт запись: {recording}.\nЧасти будут корректно закрыты и уйдут в Telegram. Новые записи не начнутся, "
        "пока вы не нажмёте «Пауза» снова; отправка в Telegram продолжается."
    ),
    "Pause recording": "Приостановить",
    "Shut down": "Завершить",
    "Quit Live Recorder?": "Завершить Live Recorder?",
    "Recording now: {recording}.\nThe files will be closed properly — usually within a few seconds, at most {timeout} s. "
    "The progress is shown on the screen.": (
        "Сейчас идёт запись: {recording}.\nФайлы будут корректно закрыты — обычно за несколько секунд, не дольше {timeout} с; "
        "прогресс покажу на экране."
    ),
    "No active recordings, quitting will take a couple of seconds.": "Активных записей нет, выход займёт пару секунд.",
    # --- the "backlog" dialog (tui/backlog.py) ---
    "Telegram upload is off or not configured": "Отправка в Telegram выключена или не настроена",
    "Could not read the backlog (details are in the log)": "Не удалось прочитать накопленные записи (подробности в журнале)",
    "No backlogged or failed recordings": "Накопленных и неудавшихся записей нет",
    "Nothing to upload": "Нечего отправлять",
    "Recordings closed more than an hour before the first upload started: [b]{count}[/b], {size}.": (
        "Записи, закрытые раньше, чем за час до первого запуска отправки: [b]{count}[/b] шт., {size}."
    ),
    "Upload failed after all attempts: [b]{count}[/b], {size}.": "Отправка не удалась после всех попыток: [b]{count}[/b] шт., {size}.",
    "They will be uploaded to Telegram after the fresh recordings.": "Они уйдут в Telegram после свежих записей.",
    "[b]Each file will be permanently deleted from disk once its upload is confirmed[/b] (not to the recycle bin).": (
        "[b]Каждый файл после подтверждённой отправки будет безвозвратно удалён с диска[/b] (не в корзину)."
    ),
    "The files stay on disk.": "Файлы на диске остаются.",
    "Upload the backlog?": "Отправить накопленные записи?",
    "Upload": "Отправить",
    "Could not add the recordings to the upload queue (details are in the log)": (
        "Не удалось добавить записи в очередь отправки (подробности в журнале)"
    ),
    "Added to the upload queue: {count}": "В очередь отправки добавлено: {count}",
    # --- the dialogs (tui/screens.py) ---
    "Cancel": "Отмена",
    "Confirm": "Подтвердить",
    "Add room": "Добавить комнату",
    "bigo.tv / tango.me link or ID": "Ссылка bigo.tv / tango.me или ID",
    "https://www.bigo.tv/…  or  tango.me/name": "https://www.bigo.tv/…  или  tango.me/имя",
    "Folder name · optional": "Имя для папки · необязательно",
    "For example, Bravo": "Например, Bravo",
    "Restarting…": "Перезапуск…",
    "Shutting down…": "Завершаю работу…",
    "Waiting for ffmpeg to close the current MP4 files properly. This usually takes a few seconds.\n"
    "Do not close the window. Pressing Q or Ctrl+C again stops waiting for the upload to Telegram.": (
        "Дожидаюсь, пока ffmpeg корректно закроет текущие MP4-файлы. Обычно это несколько секунд.\n"
        "Не закрывайте окно. Повторное Q или Ctrl+C — не ждать отправку в Telegram."
    ),
    "Stop waiting for uploads": "Не ждать отправку",
    "Closing the Telegram connection…": "Закрываю соединение с Telegram…",
    "Rooms closed: [b]{done}[/b] of {total}": "Закрыто комнат: [b]{done}[/b] из {total}",
    "Recordings closed": "Записи закрыты",
    " · waiting for the upload: [b]{count}[/b] file(s)": " · дожидаюсь отправки: [b]{count}[/b] файл(ов)",
    "{head}{tail}  ·  {elapsed:.0f} s elapsed": "{head}{tail}  ·  прошло {elapsed:.0f} с",
    "[dim]… and {more} more[/dim]": "[dim]… и ещё {more}[/dim]",
    "[dim]•[/dim] {name} — {percent:.0f}% ({sent:.0f} of {total:.0f} MB) · up to {left:.0f} s": (
        "[dim]•[/dim] {name} — {percent:.0f}% ({sent:.0f} из {total:.0f} МБ) · до {left:.0f} с"
    ),
    # --- the Telegram panel and the sizes (tui/formats.py) ---
    "GB": "ГБ",
    "MB": "МБ",
    "Telegram: upload is off{note}. Recordings pile up on disk.": "Telegram: отправка выключена{note}. Записи копятся на диске.",
    "Telegram × not configured{note}. Recordings pile up on disk.": "Telegram × не настроен{note}. Записи копятся на диске.",
    "Telegram × not signed in to the account. Restart the program and sign in with the QR code.": (
        "Telegram × нет входа в аккаунт. Перезапустите программу и войдите по QR-коду."
    ),
    "Telegram × {note}": "Telegram × {note}",
    "Telegram … connecting": "Telegram … подключаюсь",
    "Telegram … no connection, reconnecting… {note}": "Telegram … нет связи, переподключаюсь… {note}",
    "Telegram: stopped": "Telegram: остановлен",
    " → “{group}”": " → «{group}»",
    "  [#ffb454]· files are deleted from disk after upload[/]": "  [#ffb454]· после отправки файлы удаляются с диска[/]",
    "to upload {count}": "к отправке {count}",
    "uploaded {count}": "отправлено {count}",
    "deleted from disk {count}": "удалено с диска {count}",
    "[#ffb454]unconfirmed {count}[/]": "[#ffb454]не подтверждено {count}[/]",
    "[#ff6b6b]errors {count}[/]": "[#ff6b6b]ошибок {count}[/]",
    "[dim]cut off {count}[/dim]": "[dim]оборвано {count}[/dim]",
    "[#6cc8ff]backlog {count} (U)[/]": "[#6cc8ff]накоплено {count} (U)[/]",
    " {speed:.1f} MB/s": " {speed:.1f} МБ/с",
    "  [dim]+ {more} more[/dim]": "  [dim]+ ещё {more}[/dim]",
    "[b]Uploading[/b] {name} {bar} {percent:.0f}%{speed}{more}": "[b]Отправка[/b] {name} {bar} {percent:.0f}%{speed}{more}",
}
