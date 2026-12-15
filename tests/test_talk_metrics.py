import ast
from datetime import datetime
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import types
import unittest

PLUGIN_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "talk_metrics.plugin")
)


def load_plugin_module():
    os.environ["TALK_METRICS_TEST_MODE"] = "1"
    loader = importlib.machinery.SourceFileLoader("talk_metrics_mod", PLUGIN_PATH)
    spec = importlib.util.spec_from_loader("talk_metrics_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def install_ui_stubs(mod):
    """Подставляет лёгкие заглушки UI-классов для проверки генерации всех экранов настроек."""
    class _Item:
        def __init__(self, kind, **kwargs):
            self.kind = kind
            self.kwargs = kwargs

    for name in ("Header", "Divider", "Switch", "Selector", "Input", "Text", "Custom"):
        setattr(mod, name, lambda _n=name, **kw: _Item(_n, **kw))


class FakeAttr:
    def __init__(self, cls_name, **kwargs):
        self._cls_name = cls_name
        for k, v in kwargs.items():
            setattr(self, k, v)

    def getClass(self):
        name = self._cls_name
        return types.SimpleNamespace(getSimpleName=lambda: name)


class FakeList(list):
    def size(self):
        return len(self)

    def get(self, idx):
        return self[idx]


class TestTalkMetricsPlugin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_plugin_module()

    def test_ast_metadata_constants(self):
        with open(PLUGIN_PATH, "r", encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src, filename=PLUGIN_PATH)
        found = {}
        plugin_classes = []
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name.startswith("__") and name.endswith("__"):
                    val = ast.literal_eval(node.value)
                    found[name] = val
            elif isinstance(node, ast.ClassDef):
                for b in node.bases:
                    if isinstance(b, ast.Name) and b.id == "BasePlugin":
                        plugin_classes.append(node.name)

        self.assertEqual(found["__id__"], "talk_metrics")
        self.assertEqual(found["__name__"], "TalkMetrics")
        self.assertEqual(found["__author__"], "@mqzxcsss")
        self.assertEqual(found["__min_version__"], "13.1.1")
        self.assertEqual(found["__app_version__"], ">=13.1.1")
        self.assertEqual(found["__sdk_version__"], ">=1.4.5.0")
        self.assertIsInstance(found["__requirements__"], list)
        self.assertEqual(plugin_classes, ["TalkMetricsPlugin"])

    def test_jcolor_signed_32bit_range(self):
        for col in (0xFFFFFFFF, 0xFF3390EC, 0x80000000, 0x00FFFFFF, 0x1F000000):
            jc = self.mod._jcolor(col)
            self.assertGreaterEqual(jc, -0x80000000)
            self.assertLessEqual(jc, 0x7FFFFFFF)

    def test_extract_message_record_variants(self):
        # 1. Системное сервисное событие должно пропускаться
        sys_msg = types.SimpleNamespace(
            id=10,
            date=1700000000,
            action=FakeAttr("TL_messageActionChatEditTitle"),
            message="",
            out=False,
            media=None,
            from_id=None,
            peer_id=None,
            reply_to=None,
            fwd_from=None,
        )
        self.assertIsNone(self.mod.extract_message_record(sys_msg, self_user_id=100))

        # 2. Звонок должен сохраняться как 'call' с длительностью
        call_msg = types.SimpleNamespace(
            id=11,
            date=1700000100,
            action=FakeAttr("TL_messageActionPhoneCall", duration=185),
            message="",
            out=True,
            media=None,
            from_id=None,
            peer_id=None,
            reply_to=None,
            fwd_from=None,
        )
        rec_call = self.mod.extract_message_record(call_msg, self_user_id=100)
        self.assertIsNotNone(rec_call)
        self.assertEqual(rec_call["media_type"], "call")
        self.assertEqual(rec_call["media_duration"], 185)
        self.assertEqual(rec_call["is_out"], 1)

        # 3. Голосовое сообщение + reply
        voice_doc = types.SimpleNamespace(
            attributes=FakeList([FakeAttr("TL_documentAttributeAudio", voice=True, duration=42.4)])
        )
        voice_media = FakeAttr("TL_messageMediaDocument", document=voice_doc, voice=True, round=False, video=False)
        voice_msg = types.SimpleNamespace(
            id=12,
            date=1700000200,
            action=None,
            message="",
            out=False,
            media=voice_media,
            from_id=types.SimpleNamespace(user_id=200),
            peer_id=types.SimpleNamespace(user_id=200),
            reply_to=object(),
            fwd_from=None,
        )
        rec_voice = self.mod.extract_message_record(voice_msg, self_user_id=100)
        self.assertEqual(rec_voice["media_type"], "voice")
        self.assertEqual(rec_voice["media_duration"], 42)
        self.assertEqual(rec_voice["is_reply"], 1)
        self.assertEqual(rec_voice["is_out"], 0)

        # 4. Текст с вопросом и ссылкой
        text_msg = types.SimpleNamespace(
            id=13,
            date=1700000300,
            action=None,
            message="Глянь это https://t.me/exteraPlugins норм?",
            out=True,
            media=None,
            from_id=None,
            peer_id=types.SimpleNamespace(user_id=200),
            reply_to=None,
            fwd_from=object(),
        )
        rec_txt = self.mod.extract_message_record(text_msg, self_user_id=100)
        self.assertEqual(rec_txt["media_type"], "text")
        self.assertEqual(rec_txt["word_len"], 4)
        self.assertEqual(rec_txt["has_question"], 1)
        self.assertEqual(rec_txt["has_link"], 1)
        self.assertEqual(rec_txt["is_forward"], 1)

    def test_classify_dialog_kinds(self):
        u_human = types.SimpleNamespace(first_name="Анна", last_name="И.", username="anna", bot=False, support=False, deleted=False)
        u_bot = types.SimpleNamespace(first_name="Bot", last_name="", username="mybot", bot=True, support=False, deleted=False)
        c_group = types.SimpleNamespace(title="Флудилка", username="", broadcast=False, megagroup=True)
        c_chan = types.SimpleNamespace(title="Новости", username="news", broadcast=True, megagroup=False)

        self.assertEqual(self.mod.classify_dialog_info(200, user=u_human, self_user_id=100)["kind"], "user")
        self.assertEqual(self.mod.classify_dialog_info(100, user=u_human, self_user_id=100)["kind"], "saved")
        self.assertEqual(self.mod.classify_dialog_info(777000, user=u_human, self_user_id=100)["kind"], "system")
        self.assertEqual(self.mod.classify_dialog_info(300, user=u_bot, self_user_id=100)["kind"], "bot")
        self.assertEqual(self.mod.classify_dialog_info(-1001, chat=c_group, self_user_id=100)["kind"], "group")
        self.assertEqual(self.mod.classify_dialog_info(-1002, chat=c_chan, self_user_id=100)["kind"], "channel")
        enc_did = 0x4000000000000000 | 55
        self.assertEqual(self.mod.classify_dialog_info(enc_did, user=u_human, self_user_id=100)["kind"], "secret")

    def test_database_and_stats_math(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.mod.StatsDatabase(os.path.join(tmp, "stats.db"))
            try:
                base_day = int(datetime(2026, 12, 10, 14, 0, 0).timestamp())
                db.upsert_dialog(
                    0,
                    {
                        "dialog_id": 200,
                        "title": "Алиса",
                        "username": "alice",
                        "kind": "user",
                        "is_archived": 0,
                        "is_muted": 0,
                        "unread_count": 0,
                        "last_message_date": base_day + 2 * 86400,
                        "server_total_count": 48000,
                        "server_30d_count": 48000,
                        "scan_depth": "hybrid",
                    },
                )
                db.upsert_dialog(
                    0,
                    {
                        "dialog_id": 300,
                        "title": "Бот",
                        "kind": "bot",
                        "is_archived": 0,
                        "last_message_date": base_day,
                    },
                )
                # Проверяем фильтрацию: только user, без bot
                user_dlgs = db.get_dialogs(0, allowed_kinds=["user"], include_archived=False)
                self.assertEqual([d["dialog_id"] for d in user_dlgs], [200])

                # День 1: партнёр начинает (14:00), я отвечаю серией из 2 сообщений (14:05 и 14:05:30 -> склейка!)
                # День 2: пауза > 6 часов -> я начинаю диалог (10:00), партнёр отвечает через 10 мин (10:10)
                msgs = [
                    {"msg_id": 1, "date_ts": base_day, "is_out": 0, "char_len": 12, "word_len": 2, "media_type": "text"},
                    {"msg_id": 2, "date_ts": base_day + 300, "is_out": 1, "char_len": 10, "word_len": 2, "media_type": "text"},
                    {"msg_id": 3, "date_ts": base_day + 330, "is_out": 1, "char_len": 20, "word_len": 4, "media_type": "text", "has_question": 1},
                    {"msg_id": 4, "date_ts": base_day + 20 * 3600, "is_out": 1, "char_len": 40, "word_len": 7, "media_type": "text"},
                    {"msg_id": 5, "date_ts": base_day + 20 * 3600 + 600, "is_out": 0, "char_len": 18, "word_len": 3, "media_type": "voice", "media_duration": 15},
                ]
                inserted = db.upsert_messages(0, 200, msgs, source="scan")
                self.assertEqual(inserted, 5)
                # Повторная вставка тех же msg_id не плодит дубликаты
                db.upsert_messages(0, 200, msgs, source="realtime")
                loaded = db.get_dialog_messages(0, 200)
                self.assertEqual(len(loaded), 5)

                # Календарная частота НЕ верит багованному server_30d_count (48000), а считает по реальному покрытию (5 сообщ. за 3 дн.)
                bounds = db.get_dialog_cache_bounds(0, 200)
                st = self.mod.compute_dialog_stats(
                    user_dlgs[0],
                    loaded,
                    now_ts=base_day + 3 * 86400,
                    period_days=30,
                    cache_min_date=bounds["min_ts"],
                    cache_count=bounds["count"],
                )
                self.assertEqual(st["analyzed_count"], 5)
                self.assertEqual(st["me_count"], 3)
                self.assertEqual(st["other_count"], 2)
                self.assertTrue(st["period_is_partial"])
                # Серии: у меня 2 хода ("10+20=30" и "40") -> среднее 35.0 симв., 6.5 слов, 1.5 сообщ./ход!
                self.assertAlmostEqual(st["avg_turn_chars_me"], 35.0, places=2)
                self.assertAlmostEqual(st["msgs_per_turn_me"], 1.5, places=2)
                # Инициатор: день 1 партнёр (0), день 2 я (1) -> 50%
                self.assertAlmostEqual(st["initiated_me_pct"], 50.0, places=2)
                # Скорость ответа: я 300с (5 мин), партнёр 600с (10 мин)
                self.assertAlmostEqual(st["med_reply_sec_me"], 300.0, places=1)
                self.assertAlmostEqual(st["med_reply_sec_other"], 600.0, places=1)
                self.assertAlmostEqual(st["calendar_msgs_per_day"], 5.0 / 3.0, places=2)
                self.assertEqual(st["longest_streak"], 2)
                self.assertEqual(st["voice_sec_other"], 15)

                # Проверка портфеля Топ-N
                portfolio = self.mod.compute_portfolio_stats([st], top_n=6, sort_mode=0)
                self.assertEqual(portfolio["top_n_used"], 1)
                self.assertAlmostEqual(portfolio["avg_cal_per_day_per_dialog"], 5.0 / 3.0, places=2)
                self.assertAlmostEqual(portfolio["avg_turn_chars_me"], 35.0, places=2)

                # Проверка UI-билдеров на реальной БД без Android
                install_ui_stubs(self.mod)
                plugin = self.mod.TalkMetricsPlugin()
                plugin.db = db
                plugin._selected_dialog_id = 200
                plugin._selected_dialog_account = 0
                self.assertTrue(len(plugin.create_settings()) > 5)
                self.assertTrue(len(plugin._build_dialogs_list_settings()) >= 2)
                self.assertTrue(len(plugin._build_portfolio_comparison_settings()) >= 5)
                self.assertTrue(len(plugin._build_selected_chat_settings()) >= 6)
                self.assertTrue(len(plugin._build_preferences_settings()) >= 15)

                # Проверка очистки
                db.clear_account(0)
                self.assertEqual(db.get_cache_summary(0)["messages_count"], 0)
            finally:
                db.close()

    def test_edge_cases_and_multi_account_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.mod.StatsDatabase(os.path.join(tmp, "edge.db"))
            try:
                now = int(datetime(2026, 12, 15, 12, 0, 0).timestamp())
                # Пустой диалог (без сообщений в окне)
                empty_dlg = {
                    "dialog_id": 111,
                    "title": "Пустой",
                    "kind": "user",
                    "is_archived": 0,
                    "last_message_date": 0,
                    "server_total_count": 0,
                    "server_30d_count": 0,
                }
                st_empty = self.mod.compute_dialog_stats(empty_dlg, [], now_ts=now, period_days=30)
                self.assertEqual(st_empty["analyzed_count"], 0)
                self.assertEqual(st_empty["avg_turn_chars_me"], 0.0)
                self.assertEqual(st_empty["med_reply_sec_me"], -1.0)
                self.assertEqual(st_empty["calendar_msgs_per_day"], 0.0)

                # Только медиа (без текста)
                media_msgs = [
                    {"msg_id": 1, "date_ts": now - 500, "is_out": 1, "char_len": 0, "word_len": 0, "media_type": "sticker"},
                    {"msg_id": 2, "date_ts": now - 300, "is_out": 0, "char_len": 0, "word_len": 0, "media_type": "round", "media_duration": 22},
                ]
                st_media = self.mod.compute_dialog_stats(
                    {"dialog_id": 222, "title": "Стикеры", "kind": "user", "server_total_count": 2, "server_30d_count": -1},
                    media_msgs,
                    now_ts=now,
                    period_days=30,
                )
                self.assertEqual(st_media["analyzed_count"], 2)
                self.assertEqual(st_media["avg_chars_me"], 0.0)
                self.assertEqual(st_media["round_sec_other"], 22)
                self.assertAlmostEqual(st_media["med_reply_sec_other"], 200.0, places=1)

                # Мультиаккаунт-изоляция для одинакового dialog_id и msg_id
                db.upsert_dialog(0, {"dialog_id": 500, "title": "Acc0", "kind": "user"})
                db.upsert_dialog(1, {"dialog_id": 500, "title": "Acc1", "kind": "user"})
                db.upsert_messages(0, 500, [{"msg_id": 1, "date_ts": now, "is_out": 1, "char_len": 10, "word_len": 2}])
                db.upsert_messages(1, 500, [{"msg_id": 1, "date_ts": now, "is_out": 0, "char_len": 50, "word_len": 9}])
                self.assertEqual(db.get_dialog_messages(0, 500)[0]["char_len"], 10)
                self.assertEqual(db.get_dialog_messages(1, 500)[0]["char_len"], 50)
                db.clear_account(0)
                self.assertEqual(len(db.get_dialog_messages(1, 500)), 1)

                # Проверка пресетов и кастомного Top-N
                plugin = self.mod.TalkMetricsPlugin()
                fake_settings = {"top_n_preset": 5, "top_n_custom": "999"}
                plugin.get_setting = lambda k, d=None: fake_settings.get(k, d)
                self.assertEqual(plugin._get_top_n(), 100)
                fake_settings["top_n_custom"] = "abc"
                self.assertEqual(plugin._get_top_n(), 6)
                fake_settings["top_n_preset"] = 0
                self.assertEqual(plugin._get_top_n(), 6)

                # Проверка хронотипов и стрика
                owl_hours = [0] * 24
                owl_hours[22] = 40
                owl_hours[23] = 30
                self.assertEqual(self.mod.chronotype_label(owl_hours), ("Сова", 22))
                lark_hours = [0] * 24
                lark_hours[8] = 50
                self.assertEqual(self.mod.chronotype_label(lark_hours), ("Жаворонок", 8))
                self.assertEqual(
                    self.mod.compute_longest_streak(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-05"]),
                    3,
                )

                # Проверка сортировок портфеля
                p_empty = self.mod.compute_portfolio_stats([], top_n=6)
                self.assertEqual(p_empty["total_analyzed"], 0)
            finally:
                db.close()

    def test_collector_local_fallback_when_get_dialogs_empty(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            db = self.mod.StatsDatabase(os.path.join(tmp, "col.db"))
            try:
                fake_user = types.SimpleNamespace(
                    id=200, first_name="Алиса", last_name="", username="alice", bot=False, support=False, deleted=False, access_hash=1
                )
                fake_dlg = types.SimpleNamespace(id=200, folder_id=0, unread_count=0, last_message_date=1700000500)
                fake_mc = types.SimpleNamespace(
                    getAllDialogs=lambda: FakeList([fake_dlg]),
                    getUser=lambda uid: fake_user if int(uid) == 200 else None,
                    getChat=lambda cid: None,
                    getEncryptedChat=lambda eid: None,
                    isDialogMuted=lambda did, tid: False,
                    getInputPeer=lambda did: types.SimpleNamespace(user_id=200),
                )
                fake_uc = types.SimpleNamespace(getClientUserId=lambda: 100, getCurrentUser=lambda: None)

                self.mod.get_messages_controller = lambda acc=0: fake_mc
                self.mod.get_messages_storage = lambda acc=0: None
                self.mod.get_user_config = lambda acc=0: fake_uc
                self.mod.JLong = int
                self.mod.JInteger = int
                self.mod.DialogObject = types.SimpleNamespace(
                    isFolderDialogId=lambda did: False,
                    isEncryptedDialog=lambda did: False,
                    getEncryptedChatId=lambda did: 0,
                    initDialog=lambda d: None,
                )

                class _DummyReq:
                    pass

                self.mod.TLRPC = types.SimpleNamespace(
                    TL_messages_getDialogs=_DummyReq,
                    TL_messages_getHistory=_DummyReq,
                    TL_messages_search=_DummyReq,
                    TL_inputPeerEmpty=_DummyReq,
                    TL_inputMessagesFilterEmpty=_DummyReq,
                    TL_inputMessagesFilterVoice=_DummyReq,
                    TL_inputMessagesFilterRoundVideo=_DummyReq,
                    TL_inputMessagesFilterPhotos=_DummyReq,
                    TL_inputMessagesFilterVideo=_DummyReq,
                    TL_inputMessagesFilterDocument=_DummyReq,
                    TL_inputMessagesFilterUrl=_DummyReq,
                    TL_inputPeerSelf=_DummyReq,
                )

                def fake_send_request(req, cb, account=0):
                    # Симулируем ситуацию: getDialogs/search пустой или ошибка, но getHistory отдаёт сообщение
                    if isinstance(req, _DummyReq) and hasattr(req, "offset_peer"):
                        cb(None, "FAKE_GETDIALOGS_ERR")
                    elif hasattr(req, "q"):
                        cb(types.SimpleNamespace(count=15, messages=FakeList([])), None)
                    elif getattr(req, "limit", 0) == 1:
                        cb(types.SimpleNamespace(count=25, messages=FakeList([])), None)
                    else:
                        m1 = types.SimpleNamespace(
                            id=10, date=1700000100, action=None, message="привет как ты?",
                            out=False, media=None, from_id=types.SimpleNamespace(user_id=200),
                            peer_id=types.SimpleNamespace(user_id=200), reply_to=None, fwd_from=None,
                        )
                        cb(types.SimpleNamespace(count=25, messages=FakeList([m1])), None)

                self.mod.send_request = fake_send_request
                diags = []
                col = self.mod.TelegramStatsCollector(db, diag_fn=diags.append)
                ok, msg = col.run_portfolio_scan(
                    account=0,
                    scan_mode=self.mod.SCAN_MODE_HYBRID,
                    allowed_kinds=["user"],
                    include_archived=False,
                    top_n=6,
                    window_days=30,
                    window_max_msgs=300,
                    fetch_media_counts=False,
                    cancel_event=threading.Event(),
                )
                self.assertTrue(ok)
                self.assertIn("1/1 чатов", msg)
                dlgs = db.get_dialogs(0, allowed_kinds=["user"])
                self.assertEqual(len(dlgs), 1)
                self.assertEqual(dlgs[0]["title"], "Алиса")
                self.assertEqual(len(db.get_dialog_messages(0, 200)), 1)
            finally:
                db.close()

    def test_reply_latency_filters_live_chatter_and_aggregates_unanswered(self):
        t0 = 1_765_000_000
        dlg = {"dialog_id": 777, "title": "Тест скорости", "kind": "user", "server_total_count": 100}
        msgs = []
        mid = 1
        # Сценарий 1: собеседник пишет, потом через 2 мин догоняет ("ну ты где?"), я отвечаю через 20 мин от первого сообщения
        msgs.append({"msg_id": mid, "date_ts": t0, "is_out": 0, "char_len": 15, "word_len": 3}); mid += 1
        msgs.append({"msg_id": mid, "date_ts": t0 + 120, "is_out": 0, "char_len": 10, "word_len": 2}); mid += 1
        msgs.append({"msg_id": mid, "date_ts": t0 + 1200, "is_out": 1, "char_len": 20, "word_len": 4}); mid += 1

        # Затем 10 быстрых пинг-понг сообщений раз в 12 секунд (живой чат в моменте — не должно превращать ответ в 12 сек!)
        cur = t0 + 1212
        for i in range(10):
            msgs.append({"msg_id": mid, "date_ts": cur, "is_out": 0 if i % 2 == 0 else 1, "char_len": 8, "word_len": 2})
            mid += 1
            cur += 12

        # Позже новая пауза в рамках сессии (через 2 часа собеседник пишет, я отвечаю через 30 мин)
        cur += 7200
        msgs.append({"msg_id": mid, "date_ts": cur, "is_out": 0, "char_len": 25, "word_len": 5}); mid += 1
        msgs.append({"msg_id": mid, "date_ts": cur + 1800, "is_out": 1, "char_len": 30, "word_len": 6}); mid += 1

        st = self.mod.compute_dialog_stats(dlg, msgs, now_ts=cur + 3600, period_days=30)
        self.assertEqual(st["reply_mode_me"], "paused")
        # Медиана из [1200с (20 мин), 1800с (30 мин)] = 1500с (25 мин), а не ~12 сек!
        self.assertAlmostEqual(st["med_reply_sec_me"], 1500.0, places=1)

        # Сценарий 2: чат, где вообще нет пауз >= 2 мин — корректный фолбэк в live-режим
        live_msgs = [
            {"msg_id": 1, "date_ts": t0, "is_out": 0, "char_len": 10, "word_len": 2},
            {"msg_id": 2, "date_ts": t0 + 15, "is_out": 1, "char_len": 10, "word_len": 2},
            {"msg_id": 3, "date_ts": t0 + 30, "is_out": 0, "char_len": 10, "word_len": 2},
        ]
        st_live = self.mod.compute_dialog_stats(dlg, live_msgs, now_ts=t0 + 60, period_days=7)
        self.assertEqual(st_live["reply_mode_me"], "live")
        self.assertAlmostEqual(st_live["med_reply_sec_me"], 15.0, places=1)

    def test_backward_backfill_and_v102_migration(self):
        import sqlite3
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy_v102.db")
            # Создаём БД старой схемы v1.0.2 с фейковым server_30d_count=48000 и без history_complete
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE dialogs (
                    account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL,
                    title TEXT NOT NULL, username TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
                    is_archived INTEGER NOT NULL DEFAULT 0, is_muted INTEGER NOT NULL DEFAULT 0,
                    unread_count INTEGER NOT NULL DEFAULT 0, last_message_date INTEGER NOT NULL DEFAULT 0,
                    server_total_count INTEGER NOT NULL DEFAULT -1, server_30d_count INTEGER NOT NULL DEFAULT -1,
                    server_me_count INTEGER NOT NULL DEFAULT -1, server_media_json TEXT NOT NULL DEFAULT '{}',
                    first_msg_date INTEGER NOT NULL DEFAULT 0, window_min_msg_id INTEGER NOT NULL DEFAULT 0,
                    window_max_msg_id INTEGER NOT NULL DEFAULT 0, last_scanned_at INTEGER NOT NULL DEFAULT 0,
                    scan_depth TEXT NOT NULL DEFAULT 'none',
                    PRIMARY KEY (account_id, dialog_id)
                )
                """
            )
            conn.execute(
                "INSERT INTO dialogs(account_id, dialog_id, title, kind, server_total_count, server_30d_count, scan_depth, window_min_msg_id, window_max_msg_id) "
                "VALUES (0, 200, 'Алиса', 'user', 6, 48000, 'local', 1, 6)"
            )
            conn.commit()
            conn.close()

            db = self.mod.StatsDatabase(db_path)
            try:
                migrated = db.get_dialog(0, 200)
                self.assertEqual(migrated["server_30d_count"], -1)
                self.assertEqual(migrated["window_min_msg_id"], 0)
                self.assertEqual(migrated["history_complete"], 0)

                now_ts = 1_765_000_000
                # 120 сообщений: id 120..21 (последние 5 дней), id 20..6 (20..25 дней назад), id 5..1 (50 дней назад)
                all_history = []
                for mid in range(120, 20, -1):
                    day_off = 1 + ((120 - mid) % 5)
                    all_history.append((mid, now_ts - day_off * 86400, mid % 2, f"recent {mid}"))
                for mid in range(20, 5, -1):
                    day_off = 18 + (20 - mid) // 2
                    all_history.append((mid, now_ts - day_off * 86400, mid % 2, f"mid {mid}"))
                for mid in range(5, 0, -1):
                    all_history.append((mid, now_ts - 50 * 86400, mid % 2, f"old {mid}"))

                fake_user = types.SimpleNamespace(
                    id=200, first_name="Алиса", last_name="", username="alice", bot=False, support=False, deleted=False, access_hash=1
                )
                fake_mc = types.SimpleNamespace(
                    getAllDialogs=lambda: FakeList([]),
                    getUser=lambda uid: fake_user,
                    getChat=lambda cid: None,
                    getEncryptedChat=lambda eid: None,
                    isDialogMuted=lambda did, tid: False,
                    getInputPeer=lambda did: types.SimpleNamespace(user_id=200),
                )
                fake_uc = types.SimpleNamespace(getClientUserId=lambda: 100, getCurrentUser=lambda: None)
                self.mod.get_messages_controller = lambda acc=0: fake_mc
                self.mod.get_messages_storage = lambda acc=0: None
                self.mod.get_user_config = lambda acc=0: fake_uc
                self.mod.JLong = int
                self.mod.JInteger = int
                self.mod.DialogObject = types.SimpleNamespace(
                    isFolderDialogId=lambda did: False,
                    isEncryptedDialog=lambda did: False,
                    getEncryptedChatId=lambda did: 0,
                    initDialog=lambda d: None,
                )

                class _DummyReq:
                    pass

                self.mod.TLRPC = types.SimpleNamespace(
                    TL_messages_getHistory=_DummyReq,
                    TL_messages_search=_DummyReq,
                    TL_inputPeerEmpty=_DummyReq,
                    TL_inputPeerSelf=_DummyReq,
                )

                def _make_tl(tup):
                    mid, dt, is_o, txt = tup
                    return types.SimpleNamespace(
                        id=mid, date=dt, action=None, message=txt, out=bool(is_o),
                        media=None, from_id=None, peer_id=None, reply_to=None, fwd_from=None,
                    )

                def fake_send_request(req, cb, account=0):
                    if getattr(req, "offset_date", 0) == 1 and getattr(req, "limit", 0) == 1:
                        cb(types.SimpleNamespace(count=120, messages=FakeList([_make_tl(all_history[-1])])), None)
                        return
                    if getattr(req, "limit", 0) == 1:
                        cb(types.SimpleNamespace(count=120, messages=FakeList([_make_tl(all_history[0])])), None)
                        return
                    off = int(getattr(req, "offset_id", 0))
                    lim = int(getattr(req, "limit", 100))
                    slice_rows = [t for t in all_history if off == 0 or t[0] < off][:lim]
                    cb(types.SimpleNamespace(count=120, messages=FakeList([_make_tl(t) for t in slice_rows])), None)

                self.mod.send_request = fake_send_request
                col = self.mod.TelegramStatsCollector(db)

                # Шаг 1: скан лимитом 100 сообщений — загружает только id 120..21 (последние 5 дней)
                ok1, _ = col.scan_single_dialog(
                    account=0, dialog_id=200, max_messages=100,
                    min_date_cutoff=now_ts - 7 * 86400, fetch_media_counts=False, fetch_first_date=True,
                )
                self.assertTrue(ok1)
                bounds1 = db.get_dialog_cache_bounds(0, 200)
                self.assertEqual(bounds1["count"], 100)
                drow1 = db.get_dialog(0, 200)
                self.assertEqual(drow1["window_min_msg_id"], 21)
                self.assertEqual(drow1["history_complete"], 0)
                st_30_partial = self.mod.compute_dialog_stats(
                    drow1, db.get_dialog_messages(0, 200, now_ts - 30 * 86400),
                    now_ts=now_ts, period_days=30, cache_min_date=bounds1["min_ts"], cache_count=bounds1["count"],
                )
                self.assertTrue(st_30_partial["period_is_partial"])

                # Шаг 2: пользователь нажал "Догрузить за 90 дней" -> Фаза Б стартует от window_min_msg_id=21 и докачивает 20..1!
                ok2, _ = col.scan_single_dialog(
                    account=0, dialog_id=200, max_messages=500,
                    min_date_cutoff=now_ts - 90 * 86400, fetch_media_counts=False, fetch_first_date=True,
                )
                self.assertTrue(ok2)
                bounds2 = db.get_dialog_cache_bounds(0, 200)
                self.assertEqual(bounds2["count"], 120)
                drow2 = db.get_dialog(0, 200)
                self.assertEqual(drow2["history_complete"], 1)

                # Теперь 7д, 30д и 90д выдают РАЗНЫЕ объёмы сообщений (100 / 115 / 120) и корректное среднее/день!
                st_7 = self.mod.compute_dialog_stats(
                    drow2, db.get_dialog_messages(0, 200, now_ts - 7 * 86400),
                    now_ts=now_ts, period_days=7, cache_min_date=bounds2["min_ts"], cache_count=bounds2["count"], history_complete=True,
                )
                st_30 = self.mod.compute_dialog_stats(
                    drow2, db.get_dialog_messages(0, 200, now_ts - 30 * 86400),
                    now_ts=now_ts, period_days=30, cache_min_date=bounds2["min_ts"], cache_count=bounds2["count"], history_complete=True,
                )
                st_90 = self.mod.compute_dialog_stats(
                    drow2, db.get_dialog_messages(0, 200, now_ts - 90 * 86400),
                    now_ts=now_ts, period_days=90, cache_min_date=bounds2["min_ts"], cache_count=bounds2["count"], history_complete=True,
                )
                self.assertEqual(st_7["analyzed_count"], 100)
                self.assertEqual(st_30["analyzed_count"], 115)
                self.assertEqual(st_90["analyzed_count"], 120)
                self.assertFalse(st_90["period_is_partial"])
            finally:
                db.close()

    def test_heatmap_stickers_portfolio_filters_and_takeaway(self):
        # 1. Тепловая карта 7×24 + 3-часовые блоки + стикеры (ты / тебе)
        now_dt = datetime(2026, 12, 15, 22, 0, 0)  # Вт, 22:00 -> block 7 (21-00)
        ts_22 = int(now_dt.timestamp())
        ts_10 = int(datetime(2026, 12, 15, 10, 0, 0).timestamp())  # Вт, 10:00 -> block 3 (09-12)
        dlg = {"dialog_id": 888, "title": "Саша", "kind": "user", "server_total_count": 5}
        msgs = [
            {"msg_id": 1, "date_ts": ts_10, "is_out": 1, "char_len": 12, "word_len": 2, "media_type": "text"},
            {"msg_id": 2, "date_ts": ts_22, "is_out": 1, "char_len": 0, "word_len": 0, "media_type": "sticker"},
            {"msg_id": 3, "date_ts": ts_22 + 30, "is_out": 0, "char_len": 0, "word_len": 0, "media_type": "sticker"},
            {"msg_id": 4, "date_ts": ts_22 + 60, "is_out": 0, "char_len": 0, "word_len": 0, "media_type": "sticker"},
            {"msg_id": 5, "date_ts": ts_22 + 180, "is_out": 1, "char_len": 20, "word_len": 4, "media_type": "text"},
        ]
        st = self.mod.compute_dialog_stats(dlg, msgs, now_ts=ts_22 + 300, period_days=30)
        self.assertEqual(st["sticker_cnt_me"], 1)
        self.assertEqual(st["sticker_cnt_other"], 2)
        self.assertEqual(st["sticker_total"], 3)
        self.assertAlmostEqual(st["sticker_pct"], 60.0, places=1)
        self.assertEqual(st["heatmap_7x24"][now_dt.weekday()][22], 4)
        self.assertEqual(st["heatmap_7x24"][now_dt.weekday()][10], 1)
        self.assertEqual(st["time_blocks_3h"][7], 4)  # 21-00
        self.assertEqual(st["time_blocks_3h"][3], 1)  # 09-12
        self.assertEqual(st["heatmap_peak"], (now_dt.weekday(), 22, 4))

        # 2. Фильтры общей статистики (давность, минимум сообщений, mute, односторонние, blacklist)
        now_ts = ts_22 + 300
        cands = [
            {
                "dialog_id": 1, "title": "Активный", "kind": "user", "last_msg_date": now_ts - 86400,
                "analyzed_count": 50, "effective_total": 500, "me_count": 25, "other_count": 25,
                "me_pct": 50.0, "other_pct": 50.0, "initiated_me": 3, "initiated_other": 2,
                "calendar_msgs_per_day": 5.0, "active_msgs_per_day": 10.0, "active_days": 5,
                "voice_sec_me": 0, "voice_sec_other": 0, "round_sec_me": 0, "round_sec_other": 0,
                "sticker_total": 12, "is_muted": False, "period_days": 30, "total_text_chars": 1000,
                "med_reply_sec_me": 300.0, "avg_reply_sec_me": 300.0, "med_reply_sec_other": 600.0, "avg_reply_sec_other": 600.0,
                "hourly_me": [0] * 24, "hourly_other": [0] * 24, "hourly_total": [1] * 24,
                "weekday_total": [1] * 7, "daily_series": [], "media_counts": {"text": 38, "sticker": 12},
            },
            {
                "dialog_id": 2, "title": "Старый", "kind": "user", "last_msg_date": now_ts - 45 * 86400,
                "analyzed_count": 30, "effective_total": 30, "me_count": 15, "other_count": 15,
                "is_muted": False,
            },
            {
                "dialog_id": 3, "title": "Мелкий", "kind": "user", "last_msg_date": now_ts - 3600,
                "analyzed_count": 3, "effective_total": 3, "me_count": 2, "other_count": 1,
                "is_muted": False,
            },
            {
                "dialog_id": 4, "title": "Замьючен", "kind": "user", "last_msg_date": now_ts - 3600,
                "analyzed_count": 40, "effective_total": 40, "me_count": 20, "other_count": 20,
                "is_muted": True,
            },
            {
                "dialog_id": 5, "title": "Рассылка", "kind": "user", "last_msg_date": now_ts - 3600,
                "analyzed_count": 40, "effective_total": 40, "me_count": 0, "other_count": 40,
                "is_muted": False,
            },
            {
                "dialog_id": 6, "title": "Скрытый", "kind": "user", "last_msg_date": now_ts - 3600,
                "analyzed_count": 40, "effective_total": 40, "me_count": 20, "other_count": 20,
                "is_muted": False,
            },
        ]
        kept, fsum = self.mod.filter_portfolio_dialogs(
            cands,
            now_ts=now_ts,
            excluded_ids=[6],
            inactive_days_limit=30,
            min_messages=10,
            exclude_muted=True,
            exclude_one_way=True,
        )
        self.assertEqual([d["dialog_id"] for d in kept], [1])
        self.assertEqual(fsum["dropped_total"], 5)
        self.assertEqual(fsum["dropped_blacklist"], 1)
        self.assertEqual(fsum["dropped_inactive"], 1)
        self.assertEqual(fsum["dropped_low_volume"], 1)
        self.assertEqual(fsum["dropped_muted"], 1)
        self.assertEqual(fsum["dropped_one_way"], 1)

        port = self.mod.compute_portfolio_stats(kept, top_n=6, sort_mode=0, filter_summary=fsum)
        takeaway = self.mod.format_portfolio_takeaway(port, "30 дней")
        self.assertIn("Активный", takeaway)
        self.assertIn("Стикеров: 12", takeaway)

        # 3. Проверяем отсутствие удалённой строки "Детали" и наличие новых настроек в Settings
        install_ui_stubs(self.mod)
        plugin = self.mod.TalkMetricsPlugin()
        with tempfile.TemporaryDirectory() as tmp2:
            db = self.mod.StatsDatabase(os.path.join(tmp2, "ui.db"))
            try:
                db.upsert_dialog(0, {
                    "dialog_id": 888, "title": "Саша", "kind": "user", "last_message_date": ts_22, "server_total_count": 5,
                })
                db.upsert_messages(0, 888, msgs)
                plugin.db = db
                plugin._selected_dialog_id = 888
                plugin._selected_dialog_account = 0
                chat_rows = plugin._build_selected_chat_settings()
                titles = [r.kwargs.get("text", "") for r in chat_rows]
                self.assertFalse(any("Детали переписки" in t for t in titles))
                self.assertTrue(any("Стикеры" in t for t in titles))
                pref_rows = plugin._build_preferences_settings()
                pref_keys = [r.kwargs.get("key", "") for r in pref_rows]
                self.assertIn("inactive_days_preset", pref_keys)
                self.assertIn("min_msgs_preset", pref_keys)
                self.assertIn("exclude_muted", pref_keys)
                self.assertIn("exclude_one_way", pref_keys)
            finally:
                db.close()

    def test_word_balance_live_speed_and_dialog_takeaway(self):
        # Собеседник шлёт 1 длинный текст (40 слов), я отвечаю 3 короткими ("да", "ок", "понял" = 6 слов),
        # затем быстрый обмен в онлайне (20с) и отклик после 25 мин паузы
        t0 = 1_765_000_000
        dlg = {"dialog_id": 999, "title": "Собеседник", "kind": "user", "server_total_count": 6}
        msgs = [
            {"msg_id": 1, "date_ts": t0, "is_out": 0, "char_len": 240, "word_len": 40, "media_type": "text"},
            {"msg_id": 2, "date_ts": t0 + 1500, "is_out": 1, "char_len": 10, "word_len": 2, "media_type": "text"},
            {"msg_id": 3, "date_ts": t0 + 1520, "is_out": 1, "char_len": 10, "word_len": 2, "media_type": "text"},
            {"msg_id": 4, "date_ts": t0 + 1540, "is_out": 1, "char_len": 10, "word_len": 2, "media_type": "text"},
            {"msg_id": 5, "date_ts": t0 + 1560, "is_out": 0, "char_len": 20, "word_len": 4, "media_type": "text"},
            {"msg_id": 6, "date_ts": t0 + 1580, "is_out": 1, "char_len": 8, "word_len": 2, "media_type": "sticker"},
        ]
        st = self.mod.compute_dialog_stats(dlg, msgs, now_ts=t0 + 2000, period_days=30)
        # По сообщениям я 4/6 = 66.7%, а по словам 8/52 = 15.4%!
        self.assertGreater(st["me_pct"], 60.0)
        self.assertLess(st["words_pct_me"], 25.0)
        self.assertEqual(st["max_turn_msgs_me"], 3)
        # Реальный отклик = 1500с (25 мин), при этом живые 20с-обмены отделены в live_reply_sec_me
        self.assertAlmostEqual(st["med_reply_sec_me"], 1500.0, places=1)
        self.assertAlmostEqual(st["live_reply_sec_me"], 20.0, places=1)
        self.assertAlmostEqual(st["live_reply_pct_me"], 50.0, places=1)

        takeaway = self.mod.format_dialog_takeaway(st, "30 дней")
        self.assertIn("по объёму слов", takeaway)
        self.assertIn("Стикеров: 1", takeaway)

    def test_legacy_chat_stats_db_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = os.path.join(tmp, "chat_stats_data")
            os.makedirs(old_dir, exist_ok=True)
            old_db = os.path.join(old_dir, "chat_stats.db")
            db = self.mod.StatsDatabase(old_db)
            try:
                db.upsert_dialog(0, {"dialog_id": 42, "title": "Legacy", "kind": "user", "server_total_count": 3})
                db.upsert_messages(0, 42, [{"msg_id": 1, "date_ts": 1_765_000_000, "is_out": 1, "char_len": 5, "word_len": 1}])
            finally:
                db.close()

            new_path = self.mod.resolve_plugin_db_path(tmp)
            self.assertEqual(os.path.basename(new_path), "talk_metrics.db")
            self.assertTrue(os.path.exists(new_path))
            migrated = self.mod.StatsDatabase(new_path)
            try:
                dlg = migrated.get_dialog(0, 42)
                self.assertIsNotNone(dlg)
                self.assertEqual(dlg["title"], "Legacy")
                self.assertEqual(len(migrated.get_dialog_messages(0, 42)), 1)
            finally:
                migrated.close()


if __name__ == "__main__":
    unittest.main()
