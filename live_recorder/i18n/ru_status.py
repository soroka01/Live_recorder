"""Russian texts of the core of the mechanism: the statuses of a room and their holds, the console table, the first lines of the bot,
the refusals of the backend and the language setting. The Russian is word for word what the program said before it was translated.

The English texts of the statuses (`STATUS_*` in streaming/monitor.py) are the TEMPLATES that identify a status: change one and the
program's logic changes with it (the answers of `classify`, the bot's notifications). Keep them short: the status column of the
console is 26 characters wide."""
from __future__ import annotations

TEXTS: dict[str, str] = {
    # --- the status of a room (streaming/monitor.py) ---
    "starting": "запуск",
    "checking": "проверка",
    "offline": "оффлайн",
    "ONLINE, no stream available": "ОНЛАЙН — поток недоступен",
    "PRIVATE": "PRIVATE",
    "RECORDING": "ЗАПИСЬ",
    "broadcast ended": "эфир завершён",
    "closing the recording…": "закрываю запись…",
    "stopped": "остановлена",
    "error: {reason}": "ошибка: {reason}",
    "paused: {reasons}": "пауза: {reasons}",
    "not started": "не запущена",
    "Tango is off in config.json (tango.enabled)": "Tango выключен в config.json (tango.enabled)",
    # --- the reasons that hold recording back (named after "paused: ") ---
    "low disk space": "мало места",
    "manually": "вручную",
    "favorites only": "только избранные",
    # --- the table of rooms of the console (tui/formats.py, tui/room_table.py) ---
    "closing recording": "закрываю запись",
    "ONLINE · NO HLS": "ОНЛАЙН · HLS НЕДОСТУПЕН",
    "checking…": "проверка…",
    "switched off": "выключен",
    "STATUS": "СТАТУС",
    "ROOM": "КОМНАТА",
    "UPDATED": "ОБНОВЛЕНО",
    # --- the notifications of the bot (bot/notifications.py) ---
    "recording started": "запись началась",
    "… and {more} more": "… и ещё {more}",
    # --- what the backend refuses or answers (backend.py) ---
    "There is no such room in the list": "Такой комнаты нет в списке",
    "This room is already in the list": "Эта комната уже есть в списке",
    "All these rooms are already in the list": "Все эти комнаты уже есть в списке",
    "Monitoring is off: press “Start” first": "Мониторинг выключен: сначала нажмите «Старт»",
    "The program is shutting down: changes are not being accepted": "Программа завершает работу: изменения сейчас не принимаются",
    "Unknown action": "Неизвестное действие",
    "Added: {name}": "Добавлено: {name}",
    "Monitoring off: {name}": "Мониторинг выключен: {name}",
    # --- config.json (core/settings.py) ---
    '{name}: language must be "en" or "ru": English is used': '{name}: language должен быть "en" или "ru": взят английский',
}
