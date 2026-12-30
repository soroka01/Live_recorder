"""Russian texts of the bot area: {English text: Russian text}. See the package docstring (live_recorder/i18n/__init__.py).

The owner reads the bot in the language of the program (config.json), so these are the words of the messages, the buttons and
the answers of the Telegram bot (bot/bot.py, bot/screens.py). The Russian is word for word what the bot said before it was
translated."""
from __future__ import annotations

TEXTS: dict[str, str] = {
    # --- the commands the bot registers with Telegram (setMyCommands) ---
    "Control panel": "Панель управления",
    "List of rooms": "Список комнат",
    "Add a room": "Добавить комнату",
    "Turn notifications off": "Выключить уведомления",
    "Turn notifications on": "Включить уведомления",
    "Help": "Справка",
    # --- the state of the bot (what the console shows) and what it tells about itself ---
    "running": "работает",
    "running: @{username}": "работает: @{username}",
    "the token is invalid: the bot is off": "токен недействителен: бот выключен",
    "another program is already using this bot (409): waiting": "этот бот уже читает другая программа (409): жду",
    "Telegram does not allow the bot to message the owner: open the chat with the bot and press /start":
        "Telegram не даёт писать владельцу: откройте чат с ботом и нажмите /start",
    # --- the messages to the owner ---
    "🔄 Live Recorder is restarting…": "🔄 Live Recorder перезапускается…",
    "⏹ Live Recorder is stopping…": "⏹ Live Recorder останавливается…",
    "▶️ <b>Live Recorder started</b> · rooms {total}{paused}{low}\nOpen the panel: /panel":
        "▶️ <b>Live Recorder запущен</b> · комнат {total}{paused}{low}\nОткройте панель: /panel",
    "⏸ Recording is paused manually (it was left that way): resume it in /panel":
        "⏸ Запись приостановлена вручную (так было оставлено): возобновить можно в /panel",
    ": {size} free": ": свободно {size}",
    ", recording is paused until {size} is free": ", запись приостановлена до {size}",
    ", recording is paused": ", запись приостановлена",
    "⚠️ Low disk space{free}{until}": "⚠️ Мало места на диске{free}{until}",
    "⚠️ Low disk space{free}, only favorite rooms are recorded": "⚠️ Мало места на диске{free}, пишутся только избранные комнаты",
    "🔕 Notifications are off. Turn them on: /unmute": "🔕 Уведомления выключены. Включить: /unmute",
    "🔔 Notifications are on.": "🔔 Уведомления включены.",
    "Usage: /add <i>bigo.tv / tango.me link or ID</i> [name]\nTango: a profile link (tango.me/name) or tango:name":
        "Использование: /add <i>ссылка bigo.tv / tango.me или ID</i> [имя]\nTango: ссылка на профиль (tango.me/имя) или tango:имя",
    "⏳ Looking for the streamer on Tango, this may take up to a minute…": "⏳ Ищу стримера в Tango, это может занять до минуты…",
    "⚠️ Could not add the room: details are in the log": "⚠️ Не удалось добавить комнату: подробности в журнале",
    (
        "<b>Live Recorder — bot</b>\n\n"
        "/panel — control panel (one message with buttons)\n"
        "/rooms — list of rooms\n"
        "/add <i>bigo.tv / tango.me link or ID</i> [name] — add a room "
        "(Tango: a profile link tango.me/name or tango:name; a link to the broadcast itself stops working when the broadcast ends)\n"
        "/mute and /unmute — turn notifications off and on\n\n"
        "The bot replies to the owner only."
    ): (
        "<b>Live Recorder — бот</b>\n\n"
        "/panel — панель управления (одно сообщение с кнопками)\n"
        "/rooms — список комнат\n"
        "/add <i>ссылка bigo.tv / tango.me или ID</i> [имя] — добавить комнату "
        "(Tango: ссылка на профиль tango.me/имя или tango:имя; ссылка на сам эфир перестаёт работать, когда эфир закончится)\n"
        "/mute и /unmute — выключить и включить уведомления\n\n"
        "Бот отвечает только владельцу."
    ),
    # --- the answers to the buttons ---
    "That room no longer exists": "Такой комнаты уже нет",
    "There is no thumbnail yet": "Миниатюры пока нет",
    "Notifications are on": "Уведомления включены",
    "Notifications are off": "Уведомления выключены",
    "No backlogged or failed recordings": "Накопленных и неудавшихся записей нет",
    "The confirmation has expired, press the button again": "Подтверждение устарело, нажмите кнопку ещё раз",
    "The program is restarting…": "Программа перезапускается…",
    "The program is stopping…": "Программа останавливается…",
    # --- units ---
    "GB": "ГБ",
    "MB": "МБ",
    # --- the words of a room's kind and of the filters of the list ---
    "recording in progress": "идёт запись",
    "online, no stream available": "онлайн, поток недоступен",
    "error": "ошибка",
    "monitoring off": "мониторинг выключен",
    "on air, recording paused": "в эфире, запись приостановлена",
    "All": "Все",
    "Recording": "Запись",
    "Online": "Онлайн",
    "Off": "Выключены",
    "Errors": "Ошибки",
    # --- the line about the uploads to Telegram ---
    "upload off": "отправка выключена",
    "not configured": "не настроена",
    "connecting…": "подключаюсь…",
    "no connection": "нет связи",
    "not signed in": "нет входа в аккаунт",
    "📤 Telegram: {state}": "📤 Telegram: {state}",
    " → “{group}”": " → «{group}»",
    "to upload {count}": "к отправке {count}",
    "uploaded {count}": "отправлено {count}",
    "unconfirmed {count}": "не подтверждено {count}",
    "errors {count}": "ошибок {count}",
    # --- the home screen ---
    " · ⏹ shutting down": " · ⏹ завершает работу",
    "🔴 recording <b>{recording}</b> · online <b>{online}</b> · rooms <b>{total}</b>":
        "🔴 запись <b>{recording}</b> · онлайн <b>{online}</b> · комнат <b>{total}</b>",
    " · off <b>{off}</b>": " · выкл <b>{off}</b>",
    "💾 {size} free": "💾 свободно {size}",
    ", it will continue when {size} is free": ", продолжится, когда свободно будет {size}",
    "⚠️ Low disk space: recording is paused{goes_on}": "⚠️ Мало места на диске: запись приостановлена{goes_on}",
    ", the others will continue when {size} is free": ", остальные продолжатся, когда свободно будет {size}",
    "⚠️ Low disk space: only favorite rooms are recorded{goes_on}": "⚠️ Мало места на диске: пишутся только избранные комнаты{goes_on}",
    "⏸ Recording is paused manually (uploading to Telegram continues)": "⏸ Запись приостановлена вручную (отправка в Telegram идёт)",
    "⏸ on air but not recorded: <b>{count}</b>": "⏸ в эфире, но не пишутся: <b>{count}</b>",
    " · part {size}": " · часть {size}",
    " · no stream available": " · поток недоступен",
    "<i>updated {time}</i>": "<i>обновлено {time}</i>",
    "Rooms": "Комнаты",
    "Refresh": "Обновить",
    "📦 Backlog ({count})": "📦 Накопленное ({count})",
    "🔔 Notifications: on": "🔔 Уведомления: вкл",
    "🔔 Notifications: off": "🔔 Уведомления: выкл",
    "▶ Start all": "▶ Старт всех",
    "⏹ Stop all": "⏹ Стоп всех",
    "▶ Resume recording": "▶ Возобновить запись",
    "⏸ Pause recording": "⏸ Пауза записи",
    "Restart": "Перезапуск",
    "Quit program": "Остановить программу",
    # --- the list of rooms ---
    "<b>Rooms</b> · {filter}: {count}": "<b>Комнаты</b> · {filter}: {count}",
    " · page {page}/{pages}": " · стр. {page}/{pages}",
    "Nothing matches this filter.": "Под этот фильтр ничего не подходит.",
    "Filter: {current} → {next}": "Фильтр: {current} → {next}",
    "← Home": "← Домой",
    # --- the card of a room ---
    "Status: {status}": "Статус: {status}",
    "Reason: {reason}": "Причина: {reason}",
    "Broadcast: {topic}": "Эфир: {topic}",
    "Recording in progress: {duration}": "Запись идёт: {duration}",
    "Current part: {size} (parts: {parts})": "Текущая часть: {size} (частей: {parts})",
    "Since {time}": "С {time}",
    "Monitoring: on": "Мониторинг: включён",
    "Monitoring: off": "Мониторинг: выключен",
    "⏹ Stop": "⏹ Стоп",
    "▶ Start": "▶ Старт",
    "Check": "Проверить",
    "📷 Thumbnail": "📷 Миниатюра",
    "Broadcast ↗": "Эфир ↗",
    "🗑 Remove": "🗑 Удалить",
    "← Rooms": "← Комнаты",
    # --- the questions before an action ---
    "Cancel": "Отмена",
    "Stop recording?": "Остановить запись?",
    "Recording is in progress. The part will be closed properly and uploaded to Telegram as usual. The room will not be recorded until you press “Start”.":
        "Идёт запись. Часть будет корректно закрыта и уйдёт в Telegram как обычно. Пока вы не нажмёте «Старт», комната записываться не будет.",
    "Stop recording": "Остановить",
    "Remove the room?": "Удалить комнату?",
    "The room will be removed from the list; the recordings on disk will stay.": "Из списка комната уйдёт, записи на диске останутся.",
    "Remove": "Удалить",
    "Recordings closed earlier: {count}, {size} in total.": "Закрытые раньше записи: {count} шт., {size}.",
    "Upload failed after all attempts: {count}, {size} in total.": "Отправка не удалась после всех попыток: {count} шт., {size}.",
    "They will be uploaded to Telegram after the fresh recordings.": "Они уйдут в Telegram после свежих записей.",
    "<b>Each file will be permanently deleted from disk (not to the recycle bin) once its upload is confirmed</b>.":
        "<b>Каждый файл после подтверждённой отправки будет безвозвратно удалён с диска</b> (не в корзину).",
    "The files stay on disk.": "Файлы на диске остаются.",
    "Upload the backlog?": "Отправить накопленные записи?",
    "Upload": "Отправить",
    "Turn on monitoring for all rooms?": "Включить мониторинг у всех комнат?",
    "All rooms that are off will start being checked.": "Все выключенные комнаты начнут опрашиваться.",
    "Turn on": "Включить",
    "Recording now: {count}. The parts will be closed properly and uploaded to Telegram.":
        "Сейчас идёт запись: {count}. Части будут корректно закрыты и уйдут в Telegram.",
    "Until you turn the rooms on again, they will not be recorded.": "Пока вы не включите комнаты снова, они записываться не будут.",
    "Turn off monitoring for all rooms?": "Выключить мониторинг у всех комнат?",
    "Turn off": "Выключить",
    "No new recordings will start until you resume recording; uploading to Telegram continues.":
        "Новые записи не начнутся, пока вы не возобновите запись; отправка в Telegram продолжается.",
    "Pause recording?": "Приостановить запись?",
    "Pause": "Приостановить",
    "Restart the program?": "Перезапустить программу?",
    "The recordings will be closed properly and the program will start again in the same window.":
        "Записи будут корректно закрыты, программа запустится заново в том же окне.",
    "Restart now": "Перезапустить",
    "Quit the program?": "Остановить программу?",
    "The recordings will be closed properly and the program will exit. It can only be started again on the PC (start.bat).":
        "Записи будут корректно закрыты, программа завершится. Запустить её снова можно только на ПК (start.bat).",
    "Quit now": "Остановить",
}
