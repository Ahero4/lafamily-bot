# Архитектура LaFamily Bot

Discord-бот на Python 3.12 и discord.py. Он ведёт запись на семейные мероприятия, отчёты, баллы и статистику. Также бот обслуживает сад, коровник, подписки скупщика, заявки на роли и семейное меню. Данные бота хранятся в SQLite.

## Управление с портала

В [пакете обмена](lafamily/portal/) [PortalControl](lafamily/portal/portal_control.py) запускается рядом с обычным обменом в `portal_sync.py`. Тот же HTTPS origin, ID сервера и Bearer-секрет, отдельный маршрут `/api/integrations/family-bot/control` и независимый повтор при сбое. Редиректы запрещены. Если старый сайт отвечает 404 или 405, управление ждёт минуту. Самозапись не принимает эти команды. При восстановлении SQLite выполнение приостанавливается.

Входные данные ограничены схемой версии 1. `control_common.py` описывает поля и ревизию. `control_events.py` обрабатывает МП и премии, `control_admin.py` — каналы, роли руководства, скупщика и коровник, `control_roles.py` и `control_announcements.py` — заявки и анонсы. Запись проходит через обычное хранилище и службы Discord. В `portal_store.py` фиксируются ID, отпечаток, результат и его подтверждение. До трёх действий за запрос. Если выполнение прервано, бот отвечает `uncertain`. Обновление формы не отправляет предыдущую команду.

## Запуск и границы модулей

[main.py](main.py) загружает настройки через [config.py](lafamily/config.py) и открывает `DatabaseWorker` и `FamilyBot`. [bot.py](lafamily/bot.py) связывает сервисы, регистрирует команды на настроенном сервере и восстанавливает обработчики постоянных кнопок. Фоновые службы запускаются после готовности Discord-клиента.

| Область | Входные точки | Данные и правила |
| --- | --- | --- |
| Мероприятия | [Команды, сценарии и карточки МП](lafamily/modules/events/), [планирование и запись](lafamily/modules/planning.py) | [Настройки и ставки](lafamily/storage/event_settings_store.py), [отчёты и начисления](lafamily/storage/report_store.py), [записи и состав](lafamily/storage/planning_store.py). Подтверждение отчёта начисляет баллы. |
| Профиль, рейтинг и ведомости | [Профиль и история баллов](lafamily/modules/insights.py), [коровник](lafamily/modules/barn.py) | [Статистика](lafamily/storage/insights_store.py), [ведомости](lafamily/storage/ranked_payouts_store.py), [награда за сбор](lafamily/storage/barn_store.py). Баланс, участие и состояние выплаты учитываются отдельно. |
| Семейное меню, памятка и заявки | [Меню](lafamily/modules/menu.py), [памятка](lafamily/modules/family_guide.py), [заявки](lafamily/modules/onboarding.py) | [Заявки и состояния уведомлений](lafamily/storage/onboarding_store.py). [Права](lafamily/permissions.py) проверяются при действии, в том числе в ранее открытых карточках. |
| Сад | [Команды, карточки и напоминания](lafamily/modules/garden.py) | [Посадки, обработка, удобрение и цели напоминаний](lafamily/storage/garden_store.py). |
| Скупщик | [Парсер, публикация, подписки и очередь](lafamily/modules/prices/) | [Публикации и подписки](lafamily/storage/price_store.py), [доставка](lafamily/storage/price_delivery_store.py) и [личные рассылки](lafamily/storage/price_dm_store.py). |
| Сообщения и реакции | [Анонсы](lafamily/modules/announcements.py), [обновления](lafamily/modules/release_updates.py), [роли](lafamily/modules/reaction_roles.py) | [Расписания и попытки доставки](lafamily/storage/announcement_store.py), [публикация выпусков](lafamily/storage/release_store.py), [реакции](lafamily/storage/reaction_store.py). |
| Бэкапы | [Публикация и восстановление](lafamily/modules/database_backups.py) | [Архивы SQLite](lafamily/storage/database_archives.py). При замене БД старое соединение закрывается, затем `main.py` создаёт новый worker и клиент. |

[DatabaseWorker](lafamily/storage/async_database.py) выполняет операции над [Store](lafamily/storage/database.py) последовательно в отдельном потоке. Специализированные классы [storage](lafamily/storage/) предоставляют методы одного `Store`. Они используют его соединение, транзакции и журнал. Изменения одной операции следует выполнять одной транзакцией, включая необходимые записи о доставке и результате. Долгие запросы Discord выполняются асинхронно.

## Обмен с семейным порталом

- **Мероприятия и статистика.** Бот хранит состав своих мероприятий, отчёты и начисления. [PortalSync](lafamily/portal/portal_sync.py) отправляет снимки записей, открытых черновиков и профилей. [PortalStore](lafamily/storage/portal_store.py) сохраняет ревизии и состояние доставки. [Маршрут обмена портала](https://github.com/banhanman/la-family/blob/main/src/app/api/integrations/family-bot/route.ts) хранит полученные данные и ожидающие команды в PostgreSQL.
- **Выбор участника на сайте.** Портал передаёт боту ID команды, мероприятия, Discord ID участника, выбор и срок действия. Бот проверяет сервер, доступ к каналу и актуальность записи, применяет выбор и возвращает результат. SQLite хранит результаты по ID команды для повторной доставки. Снимки подтверждаются после успешного ответа портала и отправляются снова при сбое.
- **Розыгрыши портала.** [Команда и кнопки в Discord](lafamily/modules/raffles.py) вызывают [отдельный маршрут портала](https://github.com/banhanman/la-family/blob/main/src/app/api/integrations/family-bot/raffles/route.ts). Портал хранит список розыгрышей, заявки и их статусы, проверяя дубли по Discord ID. Бот показывает ответ нажавшему участнику.

У сервисов раздельные базы и независимая выкладка. Обмен идёт через исходящий HTTPS-запрос бота с общим секретом и проверкой ID сервера. При изменении формата синхронизации сверяйте оба репозитория, учитывайте разновременное обновление, старые ревизии, повторную доставку и сбой связи. Параметры подключения описаны в [README](README.md#связь-с-семейным-порталом).

## Проверки и документация

- [Запуск тестов и отчёт](docs/TESTING.md). Профильные проверки интеграции находятся в [tests/portal](tests/portal/), [test_raffles.py](tests/modules/test_raffles.py) и [family-bot-sync.test.ts](https://github.com/banhanman/la-family/blob/main/tests/family-bot/family-bot-sync.test.ts) в репозитории портала.
- [Память проекта](PROJECT_MEMORY.md) хранит подробные решения и причины их выбора. [Трекер задач](TASK-TRACKER.md) показывает текущие открытые и выполненные задачи. [Журнал изменений](CHANGELOG.md) описывает версии.
