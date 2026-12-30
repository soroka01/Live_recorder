"""The page of the dashboard in two languages: the dictionary covers the page, `plural` and the formatters of the page say the same in
Russian as before and the English in English, the banners, the dialogs and the panels have no Russian in English.

The page is run by node (when it is installed) with a small fake page: the modules are the real ones. The page starts in English (the
program's language) and is switched with `setLang` as the viewer does. The other suites do not look at this: they run the program in
Russian and compare its Russian words, which proves the Russian output is what it was."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness as h

SANDBOX = h.build_sandbox()
from live_recorder.i18n import __main__ as checker  # noqa: E402

STATIC = SANDBOX / "live_recorder" / "web" / "static"
CYRILLIC = re.compile("[А-Яа-яЁё]")

# A page for node: a program in English, a viewer who has saved nothing, and elements made on demand (by id, or by createElement).
PAGE = """
const store = {};
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } } });
const els = {};
const make = (id) => ({ id, textContent: '', title: '', className: '', hidden: false, dataset: {}, style: {}, children: [], attrs: {},
  classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k] ?? null; }, removeAttribute() {},
  append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; }, addEventListener() {}, querySelector() { return null; }, focus() {} });
globalThis.document = {
  querySelector: (s) => ({ content: s.includes('lang') ? 'en' : 'token' }), querySelectorAll: () => [], documentElement: { lang: '' }, title: '', hidden: false,
  getElementById: (id) => (els[id] ??= make(id)), createElement: (tag) => Object.assign(make(''), { tag }),
};
const BASE = %s;
const load = (name) => import(BASE + name);
const i18n = await load('i18n.js');
const both = async (fn) => { const en = await fn(); i18n.setLang('ru'); const ru = await fn(); i18n.setLang('en'); return { en, ru }; };
"""


class PageTests(unittest.TestCase):
    def node(self, script: str):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        full = (PAGE % json.dumps((STATIC / "js").as_uri() + "/")) + script
        done = subprocess.run([node, "--input-type=module", "-e", full], capture_output=True, text=True, timeout=60, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    # --- the dictionary and the sources ------------------------------------------------------------------------
    def test_the_dictionary_covers_the_page_and_nothing_is_left_over(self) -> None:
        scan = checker.Scan()
        scan.page(STATIC)
        self.assertEqual(scan.problems, [], "no Russian outside the dictionary, in the markup or in the scripts")
        dictionary = checker.page_dictionary(STATIC)["ru"]
        self.assertEqual(sorted(set(scan.page_texts) - set(dictionary)), [], "every text of the page has its Russian")
        self.assertEqual(sorted(set(dictionary) - set(scan.page_texts)), [], "and the dictionary has no text that nobody says")
        for text, russian in dictionary.items():
            self.assertEqual(checker.placeholders(text), checker.placeholders(russian), text)

    def test_the_markup_has_no_russian_and_marks_what_the_language_changes(self) -> None:
        markup = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(CYRILLIC.search(markup))
        for needle in ('id="btnWall" type="button" data-i-title="All broadcasts that are on air, at once" data-i>All broadcasts<', 'data-i>Add room<',
                       'data-i-placeholder="Search by name or ID"', 'data-i>Start all<', 'data-i>Stop all<', '<option value="ERROR" data-i>Errors only<',
                       '<h3 id="wallTitle" data-i>All broadcasts</h3>', 'data-i hidden>Nothing here yet.'):
            self.assertIn(needle, markup)
        self.assertEqual(len(re.findall(r'data-i[ >]', markup)) > 40, True, "the static texts are marked")

    def test_a_language_change_redraws_everything_the_page_keeps_drawn(self) -> None:
        poll = (STATIC / "js" / "poll.js").read_text(encoding="utf-8")
        listener = poll.split("onLangChange(")[1].split("document.addEventListener")[0]
        for call in ("resetBanners()", "resetChips()", "resetTiles()", "resetEvents()", "resetTelegram()", "resetDrawer()", "resetFavDialog()", "renderTitle()", "render()", "poll()"):
            self.assertIn(call, listener)
        self.assertIn("renderTitle();\n  onLangChange", poll.replace("\r\n", "\n"), "the title of the tab is written in the language at the start too")

    # --- plural ------------------------------------------------------------------------------------------------
    def test_plural_in_english_and_in_russian(self) -> None:
        counts = [1, 2, 5, 11, 21, 22]
        script = (
            f"const counts = {json.dumps(counts)}; const words = (forms) => counts.map((n) => i18n.plural(n, forms));"
            " const all = () => ({ rooms: words('room|rooms'), of: words('room|rooms|rooms'), parts: words('part|parts'), was: words('was|were'), times: words('time|times') });"
            " const out = await both(all); console.log(JSON.stringify(out));"
        )
        out = self.node(script)
        self.assertEqual(out["en"]["rooms"], ["room", "rooms", "rooms", "rooms", "rooms", "rooms"])
        self.assertEqual(out["en"]["of"], out["en"]["rooms"], "English says the same words after the preposition")
        self.assertEqual(out["en"]["parts"], ["part", "parts", "parts", "parts", "parts", "parts"])
        self.assertEqual(out["en"]["was"], ["was", "were", "were", "were", "were", "were"])
        self.assertEqual(out["ru"]["rooms"], ["комната", "комнаты", "комнат", "комнат", "комната", "комнаты"])
        self.assertEqual(out["ru"]["of"], ["комнаты", "комнат", "комнат", "комнат", "комнаты", "комнат"], "the genitive after «у»")
        self.assertEqual(out["ru"]["parts"], ["часть", "части", "частей", "частей", "часть", "части"])
        self.assertEqual(out["ru"]["was"], ["набиралась", "набирались", "набирались", "набирались", "набиралась", "набирались"])
        self.assertEqual(out["ru"]["times"], ["раз", "раза", "раз", "раз", "раз", "раза"])

    # --- numbers, sizes, times ---------------------------------------------------------------------------------
    def test_the_formatters_say_the_old_russian_and_plain_english(self) -> None:
        script = (
            "const f = await load('format.js'); const s = await load('store.js'); s.S.skew = 0; const ago = (sec) => Date.now() / 1000 - sec;"
            " const all = () => ({"
            "  size: [0, 5e6, 123e6, 2.5e9].map(f.fmtSize), ago: [30, 300, 3 * 3600, 2 * 86400].map((sec) => f.fmtAgo(ago(sec))),"
            "  uptime: [30, 3700, 90000].map(f.fmtUptime), eta: [30, 200, 5400, 7200, 1e6].map(f.fmtEta), pct: [3.1, 14.6, null].map(f.fmtPct),"
            "  ms: [2.4, 41.2].map(f.fmtMs), slow: [1, 3, 5, 21].map(f.slowPartsText), rooms: [1, 2, 5].map(f.roomsWord), of: [1, 2, 5].map(f.roomsOfWord),"
            "  dur: [65, 3725].map(f.fmtDur) });"
            " console.log(JSON.stringify(await both(all)));"
        )
        out = self.node(script)
        self.assertEqual(out["ru"], {
            "size": ["0 МБ", "5.0 МБ", "123 МБ", "2.5 ГБ"], "ago": ["только что", "5 мин назад", "3 ч назад", "2 дн назад"],
            "uptime": ["0 мин", "1 ч 1 мин", "1 д 1 ч"], "eta": ["30 с", "3 мин", "1 ч 30 мин", "2 ч", ""], "pct": ["3,1%", "15%", "—"],
            "ms": ["2,4 мс", "41 мс"],
            "slow": ["1 часть за сутки набиралась дольше нормы — возможны пропуски", "3 части за сутки набирались дольше нормы — возможны пропуски",
                     "5 частей за сутки набирались дольше нормы — возможны пропуски", "21 часть за сутки набиралась дольше нормы — возможны пропуски"],
            "rooms": ["1 комната", "2 комнаты", "5 комнат"], "of": ["1 комнаты", "2 комнат", "5 комнат"], "dur": ["1:05", "1:02:05"],
        })
        self.assertEqual(out["en"], {
            "size": ["0 MB", "5.0 MB", "123 MB", "2.5 GB"], "ago": ["just now", "5 min ago", "3 h ago", "2 d ago"],
            "uptime": ["0 min", "1 h 1 min", "1 d 1 h"], "eta": ["30 s", "3 min", "1 h 30 min", "2 h", ""], "pct": ["3.1%", "15%", "—"],
            "ms": ["2.4 ms", "41 ms"],
            "slow": ["1 part in the last 24 hours was filled for longer than normal — gaps are possible",
                     "3 parts in the last 24 hours were filled for longer than normal — gaps are possible",
                     "5 parts in the last 24 hours were filled for longer than normal — gaps are possible",
                     "21 parts in the last 24 hours were filled for longer than normal — gaps are possible"],
            "rooms": ["1 room", "2 rooms", "5 rooms"], "of": ["1 room", "2 rooms", "5 rooms"], "dur": ["1:05", "1:02:05"],
        })

    # --- the dialog «★ Действия» -------------------------------------------------------------------------------
    def test_the_favorites_dialog_in_both_languages(self) -> None:
        script = (
            "const s = await load('store.js'); const fav = await load('favorites.js');"
            " const room = (key, kind, enabled, favorite) => ({ key, kind, enabled, favorite, name: key, id: key, topic: '', nick: '' });"
            " s.S.state = { rooms: [room('f1', 'off', false, true), room('f2', 'recording', true, true), room('o1', 'recording', true, false),"
            " room('o2', 'offline', true, false), room('o3', 'off', false, false)] };"
            " const all = () => fav.favActions().map((a) => a.sect ? { sect: a.sect } : { title: a.title, off: a.off, text: a.text });"
            " const first = await both(all);"
            " s.S.state = { rooms: [room('f1', 'off', false, true)] };"  # one room, a favorite, switched off: the singular forms
            " const second = await both(all);"
            " s.S.state = { rooms: [room('a', 'offline', true, false)] };"  # no favorites at all
            " const third = await both(all);"
            " console.log(JSON.stringify({ first, second, third }));"
        )
        out = self.node(script)
        ru_first = out["first"]["ru"]
        self.assertEqual([a.get("sect") for a in ru_first if "sect" in a], ["Мониторинг", "Отметки", "Мониторинг видимых"])
        texts = {a["title"]: a["text"] for a in ru_first if "title" in a}
        self.assertEqual(texts, {
            "Включить избранные": "Мониторинг включится у 1 комната из 2. Остальных не трогаем.",
            "Только избранные": "Включить избранные (1) и выключить остальные: 2. Идущих записей будет закрыто: 1.",
            "Выключить не избранные": "Мониторинг выключится у 2 комнаты, избранные не трогаем. Идущих записей будет закрыто: 1.",
            "Отметить все видимые": "Видимых сейчас по фильтру и поиску: 5. В избранное попадёт 3 комнаты.",
            "Снять отметку со всех видимых": "Из избранного уйдёт 2 комнаты из 5 видимых.",
            "Включить мониторинг у видимых": "Мониторинг включится у 2 комнат из 5 видимых (по фильтрам и поиску). Остальных не трогаем.",
            "Выключить мониторинг у видимых": "Мониторинг выключится у 3 комнат из 5 видимых (по фильтрам и поиску). Идущих записей будет закрыто: 2. Остальных не трогаем.",
        })
        self.assertEqual({a["title"]: a["text"] for a in out["second"]["ru"] if "title" in a}["Включить мониторинг у видимых"],
                         "Мониторинг включится у 1 комнаты из 1 видимых (по фильтрам и поиску). Остальных не трогаем.", "«у 1 комнаты»")
        self.assertEqual({a["title"]: a["off"] for a in out["third"]["ru"] if "title" in a}["Включить избранные"], "Сначала отметьте избранные комнаты звёздочкой")
        english = out["first"]["en"]
        self.assertEqual([a.get("sect") for a in english if "sect" in a], ["Monitoring", "Marks", "Monitoring of the visible rooms"])
        by_title = {a["title"]: a["text"] for a in english if "title" in a}
        self.assertEqual(by_title["Turn on the favorites"], "Monitoring will be turned on for 1 room of 2. The others are not changed.")
        self.assertEqual(by_title["Favorites only"], "Turn on the favorites (1) and turn off the others: 2. Recordings in progress to be closed: 1.")
        self.assertEqual(by_title["Turn on monitoring for the visible rooms"],
                         "Monitoring will be turned on for 2 rooms of 5 visible (by filters and search). The others are not changed.")
        self.assertEqual(by_title["Turn off monitoring for the visible rooms"],
                         "Monitoring will be turned off for 3 rooms of 5 visible (by filters and search). Recordings in progress to be closed: 2. The others are not changed.")
        for name in ("first", "second", "third"):
            self.assertIsNone(CYRILLIC.search(json.dumps(out[name]["en"], ensure_ascii=False)), name)

    # --- the bar, the banners, the process panel ---------------------------------------------------------------
    def test_the_banners_say_the_old_russian_and_plain_english(self) -> None:
        script = (
            "const s = await load('store.js'); const sum = await load('summary.js');"
            " const base = { summary: {}, rooms: [], uploads: { state: 'error' }, hold: {}, throttled: {}, disk: {} };"
            " const banners = (state, failures = 0) => () => { s.S.state = { ...base, ...state }; s.S.failures = failures; sum.resetBanners(); sum.renderBanners();"
            "   return els.banners.children.map((c) => [c.className, c.textContent]); };"
            " const disk = { total: 500e9, free: 1.5e9, warn_below: 20e9, reserve: 10e9, resume: 20e9, favorites_only_resume: 30e9 };"
            " const out = {"
            "  hold: await both(banners({ shutting_down: true, disk, hold: { disk_low: true, paused: true }, throttled: { bigo: 3, tango: 21 } }, 2)),"
            "  early: await both(banners({ disk: { ...disk, favorites_only: true, stale: true }, uploads: { state: 'ready', delete_mode: false } })),"
            "  old: await both(banners({ disk: { total: 500e9, free: 5e9, warn_below: 20e9 } })),"
            " }; console.log(JSON.stringify(out));"
        )
        out = self.node(script)
        self.assertEqual(out["hold"]["ru"], [
            ["banner info", "Программа завершает работу: записи закрываются, изменения сейчас не принимаются."],
            ["banner bad", "Мало места на диске: свободно 1.5 ГБ (резерв 10.0 ГБ). Идущие записи закрыты, новые приостановлены. Продолжатся, когда свободно будет 20.0 ГБ."
                           " Отправка в Telegram не работает, поэтому место само не освободится."],
            ["banner info", "Запись приостановлена вручную: идущие записи закрыты, новые не начнутся. Отправка в Telegram продолжается."],
            ["banner warn", "Bigo ограничил запросы: 3 раза за последний час. Комнаты этого сайта проверяются реже обычного, начало эфира может быть замечено с опозданием."],
            ["banner warn", "Tango ограничил запросы: 21 раз за последний час. Комнаты этого сайта проверяются реже обычного, начало эфира может быть замечено с опозданием."],
            ["banner bad", "Нет связи с программой. Возможно, она остановлена или зависла; страница переподключится сама."],
        ])
        self.assertEqual(out["hold"]["en"], [
            ["banner info", "The program is shutting down: recordings are being closed and changes are not being accepted."],
            ["banner bad", "Low disk space: 1.5 GB free (reserve 10.0 GB). Recordings in progress are closed, new ones are on hold. Recording will continue when 20.0 GB is free."
                           " Uploading to Telegram is not working, so the space will not be freed on its own."],
            ["banner info", "Recording is paused manually: recordings in progress are closed, new ones will not start. Uploading to Telegram continues."],
            ["banner warn", "Bigo limited requests 3 times in the last hour. Its rooms are checked less often than usual, so the start of a broadcast may be noticed late."],
            ["banner warn", "Tango limited requests 21 times in the last hour. Its rooms are checked less often than usual, so the start of a broadcast may be noticed late."],
            ["banner bad", "No connection to the program. It may be stopped or frozen; the page will reconnect automatically."],
        ])
        self.assertEqual(out["early"]["ru"], [["banner warn", "Мало места: пишутся только избранные комнаты. Остальные ждут, пока свободно не станет больше 30.0 ГБ."
                                                             " Отправленные файлы остаются на диске (удаление после отправки выключено): освободите место."
                                                             " Место сейчас не удаётся измерить: решение прежнее."]])
        self.assertEqual(out["early"]["en"], [["banner warn", "Low space: only the favorite rooms are recorded. The others wait until more than 30.0 GB is free."
                                                             " Uploaded files stay on disk (deleting after upload is off): free some space."
                                                             " Free space cannot be measured right now: the previous decision stays in effect."]])
        self.assertEqual(out["old"]["ru"], [["banner bad", "Мало места на диске: свободно 5.0 ГБ. Записи могут оборваться, когда оно кончится."]])
        self.assertEqual(out["old"]["en"], [["banner bad", "Low disk space: 5.0 GB free. Recordings may be cut off when it runs out."]])

    def test_the_numbers_at_the_top_and_the_process_panel(self) -> None:
        script = (
            "const s = await load('store.js'); const sum = await load('summary.js'); s.S.skew = 0;"
            " s.S.state = { started: Date.now() / 1000 - 3720, cookies: '', summary: { recording: 2, online: 3, total: 9, off: 1, slow_parts: 3 },"
            "  disk: { total: 500e9, free: 150e9, warn_below: 20e9 }, process: { cpu: 14.2, cpu_ffmpeg: 6.1, memory: 420e6, lag_ms: 250, lag_max_ms: 41 } };"
            " const all = () => { sum.renderSummary(); sum.renderProcess();"
            "  const text = (id) => els[id].textContent;"
            "  return { slow: text('tSlow'), slowTitle: els.tSlow.title, diskLabel: text('tDiskLbl'), disk: text('tDisk'), bar: text('barMeta'), title: document.title,"
            "   cpu: text('pCpu'), mem: text('pMem'), lag: text('pLag'), lagHint: els.pLag.title.slice(0, 40), up: text('pUp') }; };"
            " console.log(JSON.stringify(await both(all)));"
        )
        out = self.node(script)
        self.assertEqual(out["ru"], {
            "slow": "⚠ медленных частей: 3", "slowTitle": "3 части за сутки набирались дольше нормы — возможны пропуски. Комнаты с такими частями отмечены значком ⚠.",
            "diskLabel": "свободно из 500.0 ГБ", "disk": "150.0 ГБ", "bar": "Работает 1 ч 2 мин", "title": "● 2 · Live Recorder — панель",
            "cpu": "14% (ffmpeg 6,1%)", "mem": "420 МБ", "lag": "⚠ 250 мс (макс. 41 мс)", "lagHint": "Насколько позже срока просыпаются потоки", "up": "1 ч 2 мин",
        })
        self.assertEqual(out["en"], {
            "slow": "⚠ slow parts: 3", "slowTitle": "3 parts in the last 24 hours were filled for longer than normal — gaps are possible. Rooms with such parts are marked with the ⚠ icon.",
            "diskLabel": "free of 500.0 GB", "disk": "150.0 GB", "bar": "Running 1 h 2 min", "title": "● 2 · Live Recorder — dashboard",
            "cpu": "14% (ffmpeg 6.1%)", "mem": "420 MB", "lag": "⚠ 250 ms (max. 41 ms)", "lagHint": "How late the program's threads wake up c", "up": "1 h 2 min",
        })

    # --- the labels the page keeps in tables --------------------------------------------------------------------
    def test_the_labels_of_the_files_and_the_filters(self) -> None:
        script = (
            "const s = await load('store.js'); const all = () => Object.fromEntries(Object.entries(s.FILE_STATE).map(([k, v]) => [k, v[0]()]));"
            " console.log(JSON.stringify(await both(all)));"
        )
        out = self.node(script)
        self.assertEqual(out["ru"], {
            "backlog": "накоплено, ждёт вашей команды", "pending": "ждёт отправки", "uploading": "отправляется", "uploaded": "отправлено",
            "uncertain": "не подтверждено: Telegram мог принять", "failed": "отправка не удалась", "skipped_small": "слишком маленький, не отправлен",
            "skipped_short": "слишком короткий, не отправлен", "skipped_large": "слишком большой для Telegram", "skipped_invalid": "оборван, не отправлен",
            "missing": "файл пропал до отправки",
        })
        self.assertIsNone(CYRILLIC.search(json.dumps(out["en"], ensure_ascii=False)))
        self.assertEqual(out["en"]["pending"], "waiting to upload")
        self.assertEqual(out["en"]["failed"], "upload failed")

    def test_a_confirmation_that_is_asked_later_is_written_in_the_language_of_that_moment(self) -> None:
        script = (
            "const dialogs = await load('dialogs.js');"
            " const dlg = Object.assign(els.dlgConfirm ??= make('dlgConfirm'), { open: false, showModal() {}, addEventListener(name, fn) {}, returnValue: '' });"
            " dialogs.askConfirm({ title: 'T', text: 'x' }); const label = els.cOk.textContent;"
            " dlg.open = false; i18n.setLang('ru'); dialogs.askConfirm({ title: 'T', text: 'x' }); const ru = els.cOk.textContent;"
            " console.log(JSON.stringify({ en: label, ru }));"
        )
        self.assertEqual(self.node(script), {"en": "Yes", "ru": "Да"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
