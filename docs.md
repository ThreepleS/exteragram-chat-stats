# TalkMetrics — Документация для разработчика

## Файлы проекта
- `talk_metrics.plugin` — единый самодостаточный плагин для exteraGram (`__id__ = "talk_metrics"`, `__name__ = "TalkMetrics"`, `__sdk_version__ = ">=1.4.5.0"`, `__min_version__ = "13.1.1"`, `__app_version__ = ">=13.1.1"`, без внешних зависимостей).
- `tests/test_talk_metrics.py` — модульные тесты на Python 3.11 (проверка AST-метаданных, парсинга сообщений, SQLite-кэша и миграции со старого `chat_stats.db`, математики метрик, мультиаккаунт-изоляции и UI-билдеров).

## Архитектура
1. **Нормализация (`extract_message_record`, `classify_dialog_info`)**:
   - Работает с `MessageObject`, `TLRPC.Message` и тестовыми `dict`.
   - Исключает системные сервисные события (сохраняя `TL_messageActionPhoneCall`).
   - Отделяет живых пользователей (`user`) от ботов (`bot`), каналов (`channel`), групп (`group`), Избранного (`saved`), секретных (`secret`) и сервисных ID Telegram (`777000` и др.).
2. **Хранилище (`StatsDatabase`)**:
   - SQLite-база в `<plugins_dir>/talk_metrics_data/talk_metrics.db` в режиме `WAL` с `threading.RLock` (при переходе со старой версии кэш из `chat_stats_data/chat_stats.db` переносится автоматически).
   - Таблицы `dialogs`, `messages` (`PRIMARY KEY(account_id, dialog_id, msg_id)`), `meta`. Сырой текст сообщений не сохраняется.
3. **Аналитика (`compute_dialog_stats`, `compute_portfolio_stats`)**:
   - Группировка последовательных сообщений одного отправителя в логический ответ (`turn_gap_sec = 120`).
   - Расчёт средней и медианной длины ответа в символах и словах.
   - Расчёт времени ответа после реальной паузы (`120 <= gap <= session_gap_sec`, с фолбэком в live-режим только при отсутствии пауз >=2 мин), доли инициатора, матрицы активности `heatmap_7x24` / `time_blocks_3h` и учёта стикеров/медиа по сторонам.
   - Фильтрация общей выборки (`filter_portfolio_dialogs`): порог давности (`inactive_days_limit`), минимум сообщений (`min_messages`), `exclude_muted`, `exclude_one_way` и чёрный список чатов в таблице `meta`, плюс генерация текстового вывода (`format_portfolio_takeaway`).
   - Расчёт частоты сообщений в день строго по реально охваченному диапазону дат в SQLite (`period_is_partial`, `covered_since_ts`, `covered_days`).
4. **Сборщики (`TelegramStatsCollector`)**:
   - Локальный срез (`MessagesController` + `MessagesStorage.getDatabase()` строго через `storageQueue`).
   - Серверный гибрид/глубокое окно (`TL_messages_getDialogs`, `TL_messages_getHistory` с двусторонней инкрементальной догрузкой от `window_max_msg_id` и хвоста `window_min_msg_id`, обработкой `FLOOD_WAIT`).
   - Фоновый трекер (`NotificationCenterDelegate` на `NotificationCenter.didReceiveNewMessages`, выключен по умолчанию).
5. **Графики и UI (`ChartRenderer`, `TalkMetricsPlugin`)**:
   - Полноэкранный дашборд `android.app.Dialog` (`StatsWindow`) с живым прогресс-баром, кнопкой остановки, переключателями периодов `7 дн. / 30 дн. / 90 дн. / Всё` (с догрузкой истории) и нативными запасными полосами для графиков. Canvas использует `drawARGB` / `setARGB` во избежание перегрузки `ColorLong` на Android 10+.

