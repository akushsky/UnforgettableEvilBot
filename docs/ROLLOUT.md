# Runbook: переход шлюза на Baileys 7.1.x (фазы 0 и 4)

Документ описывает шаги на продакшене, которые нельзя выполнить из репозитория.
Код и миграции — в фазах 1–3 и 5–6 плана; здесь только эксплуатация.

- Прод: `https://relay.jroots.co/`, Coolify на Hetzner, один контейнер `whatsapp-digest-app` (мост и API под управлением `docker/start.sh`).
- Том `whatsapp-sessions` смонтирован в `/app/whatsapp_sessions`; логи моста — `/app/logs/bridge.log` и stdout контейнера.
- Секреты задаются в Coolify UI, не в репозитории.
- Новый мост требует заголовок `X-Bridge-Secret` на всех маршрутах, кроме `GET /health`.

## Предусловия

1. Доступ по SSH к Coolify-хосту.
2. Согласованное окно обслуживания (даунтайм допустим).
3. Новый образ моста собран и проверен на стейджинге (шаги 4.1–4.2).
4. Старый тег образа сохранён для отката.

## Подготовка окружения в shell

```bash
CID=$(docker ps --filter "name=whatsapp-digest" -q | head -1)
B=~/ueb-backup/$(date +%F-%H%M); mkdir -p "$B"

# Вызов API моста внутри контейнера; секрет берётся из окружения контейнера.
bridge() {
  docker exec "$CID" sh -c 'if [ -n "$BRIDGE_WEBHOOK_SECRET" ]; then
      curl -s -H "X-Bridge-Secret: $BRIDGE_WEBHOOK_SECRET" "$@"
    else
      curl -s "$@"
    fi' sh "$@"
}
```

---

## Фаза 0. Снять факты и обезопасить

### 0.1. Бэкап (обязательно до любых изменений)

```bash
# сессии и состояние моста
docker exec "$CID" tar -C /app -czf - whatsapp_sessions > "$B/whatsapp_sessions.tgz"
shasum -a 256 "$B/whatsapp_sessions.tgz" | tee "$B/whatsapp_sessions.sha256"
docker exec "$CID" cat /app/whatsapp_sessions/client_states.json > "$B/client_states.json" 2>/dev/null
docker exec "$CID" sh -c 'ls -la /app/whatsapp_sessions; ls -la /app/whatsapp_sessions/failed_forwards 2>/dev/null; ls -la /app/whatsapp_sessions/outbox 2>/dev/null' > "$B/sessions-listing.txt"

# логи моста и контейнера
docker cp "$CID":/app/logs/bridge.log "$B/bridge.log" 2>/dev/null
docker logs "$CID" --since 30d > "$B/container-stdout.log" 2>&1

# база данных
pg_dump "$DATABASE_URL" > "$B/db.sql"      # либо: docker exec <postgres> pg_dump -U <user> <db> > "$B/db.sql"
shasum -a 256 "$B/db.sql" | tee "$B/db.sha256"
```

Проверка: `tar -tzf "$B/whatsapp_sessions.tgz" | head` показывает каталоги `session-*`; контрольные суммы записаны.

### 0.2. Инвентаризация

```bash
docker exec "$CID" sh -c 'for d in /app/whatsapp_sessions/session-*; do
  printf "%s " "$d"
  python3 - "$d/creds.json" <<PY
import json,sys
try:
    c=json.load(open(sys.argv[1]))
    print({"me": (c.get("me") or {}).get("id"), "registered": c.get("registered"),
           "account": c.get("account") is not None, "platform": c.get("platform")})
except Exception as e:
    print("creds unreadable:", e)
PY
done'
```

`platform: "android"` — личный аккаунт, `"smba"` — WhatsApp Business. Сессия считается привязанной, если есть `me.id` и (`registered == true` или `account`).

В базе:

```sql
SELECT count(*) AS users, count(*) FILTER (WHERE is_active) AS active,
       count(*) FILTER (WHERE whatsapp_connected) AS wa_connected FROM users;
SELECT count(*) AS monitored_chats FROM monitored_chats;
SELECT max(timestamp) AS last_message FROM whatsapp_messages;
SELECT user_id, count(*) FROM monitored_chats GROUP BY user_id ORDER BY 2 DESC;
```

### 0.3. Живость шлюза

```bash
docker exec "$CID" curl -s localhost:3000/health
for id in <id1> <id2>; do bridge "localhost:3000/status/$id"; echo; done
docker exec "$CID" curl -s localhost:9876/health | head -c 400
```

Зафиксировать: `clients`, `connected`, `state`, `disconnectStatusCode`, `lastSeen`.

### 0.4. Проба привязки (на тестовых номерах, не на пользовательских)

Цель — узнать, работает ли привязка для личного и для Business-аккаунта и не упирается ли она в passkey или ошибку 516.

```bash
bridge -X POST localhost:3000/initialize/<test-user-id>
bridge localhost:3000/qr/<test-user-id>                       # qrCode -> data-URL
bridge -X POST -H 'Content-Type: application/json' \
  -d '{"phone":"<digits>"}' localhost:3000/pair-code/<test-user-id>
bridge localhost:3000/status/<test-user-id>
```

Записать: код ответа, `statusCode`, `pairingBlocked`, `pairingBlockReason`.
Если привязка не проходит — см. раздел «Если привязка упёрлась в passkey или 516».

### 0.5. Заморозить опасные операции

До конца работ не выполнять на старом мосте:

- `POST /cleanup-stale-state`
- `POST /reconnect/:userId`
- suspend/resume пользователя в админке

Все три пути на старом мосту удаляют каталог сессии, а перепривязка может оказаться невозможной.

### 0.6. Ротация секретов

```bash
python3 -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
python3 -c "import secrets; print('ADMIN_PASSWORD=' + secrets.token_urlsafe(24))"
python3 -c "import secrets; print('BRIDGE_WEBHOOK_SECRET=' + secrets.token_urlsafe(32))"
```

Значения задаются в Coolify UI. `BRIDGE_WEBHOOK_SECRET` меняется одновременно для моста и API (один контейнер, один рестарт). После рестарта проверить `/health` моста (200, не 503) и `/status` каждого пользователя.

**Приёмка фазы 0:** бэкап сессий и БД с контрольными суммами; ответ «жив ли шлюз, работает ли привязка и для каких типов аккаунтов»; секреты ротированы; опасные операции заморожены.

---

## Фаза 4. Раскатка с откатом

### 4.1. Стейджинг

Отдельный стенд (локальный compose или второй Coolify-ресурс) с тестовым WhatsApp-аккаунтом и **копией** прод-сессий из бэкапа фазы 0. Проверить: сессии восстанавливаются на 7.x без перепривязки, сообщения доходят до БД, `/chats` отвечает из кэша.

### 4.2. Soak 24–48 часов

```bash
bridge localhost:3000/metrics
docker exec "$CID" curl -s localhost:3000/health
docker logs "$CID" --since 1h | grep -E '"level":(50|60)' | tail -20
```

Критерии: 0 падений процесса моста; `outbox_pending` не растёт; `reconnects_total` растёт только на реальных разрывах; `/chats` p95 < 1 с; в логах нет текста сообщений и номеров.

### 4.3. Окно обслуживания в проде

1. Остановить мост (или весь контейнер) — даунтайм согласован.
2. Снять свежий бэкап `whatsapp_sessions` и БД (шаг 0.1).
3. Выкатить новый образ.
4. Поднять и проверить:

```bash
docker exec "$CID" curl -s localhost:3000/health
for id in <все id>; do bridge "localhost:3000/status/$id"; echo; done
```

5. Убедиться, что сообщения пошли: `SELECT max(timestamp) FROM whatsapp_messages;` и счётчик пересланных сообщений в `/metrics`.
6. Проверить `outbox_pending` — он должен дренироваться, если бэкенд был недоступен во время рестарта.

### 4.4. Запасной путь: перепривязка

Если сессия пользователя не восстановилась на 7.x (состояние `degraded` или `logged_out`), перепривязка выполняется в том же окне: `bridge -X POST localhost:3000/initialize/<id>`, пользователь сканирует QR.

**Не сбрасывайте Signal-состояние (удаление `session-*`, `sender-key-*`, `pre-key-*`) без перепривязки.** 7 декабря 2026 это оставило на сервере pre-key'и, приватных половин которых у нас больше нет: `decryptPreKey failed: unknown prekey`, 122 потерянных сообщения в сутки. Симптомы и правильный порядок — в `WHATSAPP_BRIDGE_TROUBLESHOOTING.md`.

Перепривязка допустима только если проба 0.4 показала, что привязка работает для этого типа аккаунта.

### 4.5. Откат

Вернуть старый тег образа. Сессии совместимы между 6.7.24 и 7.x (формат хранения Signal-сессий тот же), поэтому откат не требует перепривязки — при условии, что миграция на SQLite auth state ещё не выполнялась.

### 4.6. После стабилизации (отдельными шагами, не в этом окне)

1. Разделение на два сервиса в `docker-compose.coolify.yml`: мост и API в общей сети, `PYTHON_BACKEND_URL=http://api:9876`, `WHATSAPP_BRIDGE_URL=http://bridge:3000`, `BRIDGE_BIND_ADDR=0.0.0.0` внутри сети, порт моста наружу не публикуется, у каждого сервиса свой healthcheck и restart policy.
2. Переход на `useSqliteAuthState` через `migrateAuthState`: бэкап, миграция на копии, проверка `verified`, только затем прод.

**Приёмка фазы 4:** за время soak потеряно 0 сообщений; падений процесса моста 0; откат проверен на стейджинге; после окна обслуживания все сессии в состоянии `open` или явно зафиксирована причина.

---

## Если привязка упёрлась в passkey или 516

Симптомы: `POST /initialize` или `/pair-code` возвращают 503; в `/status` видны `pairingBlocked: true` и `pairingBlockReason`; в логах моста — `statusCode=428` во время привязки или `516` после `pair-success`, затем 401 на сохранённых creds.

Что делать:

1. Не повторять попытку автоматически и не создавать новые QR-сокеты: каждая попытка расходует антиспам-бюджет WhatsApp.
2. Живую сессию пользователя не трогать — она продолжает работать, пока основной телефон активен (linked devices отключаются, если телефон не использовался 14 дней).
3. Зафиксировать тип аккаунта (`platform` в `creds.json`) и код отказа.
4. Если привязка нужна именно сейчас, вариантов два: дождаться исправления в апстриме Baileys (issue #2935) или перевести конкретный аккаунт на официальный Cloud API — это изменение продукта и отдельное решение.

## Переменные окружения нового моста

Сохраняются: `PYTHON_BACKEND_URL`, `BRIDGE_WEBHOOK_SECRET`, `WHATSAPP_SESSION_PATH`, `PORT`, `RESTORE_ON_START`, `INIT_TIMEOUT_MS`, `MAX_INIT_RETRIES`, `RESTORE_DELAY_MS`, `MESSAGE_POST_ATTEMPTS`, `MESSAGE_POST_BACKOFF_MS`, `MAX_PAIRING_QR_SESSIONS`, `RECONNECT_BASE_MS`, `RECONNECT_MAX_MS`.

Новые: `BRIDGE_BIND_ADDR` (по умолчанию `127.0.0.1`), `BRIDGE_API_SECRET` (по умолчанию равен `BRIDGE_WEBHOOK_SECRET`), `OFFLINE_WINDOW_HOURS` (12), `FORWARD_CONCURRENCY` (4), `MAX_RECONNECTS_PER_HOUR` (20), `SOCKET_CREATION_PER_MINUTE` (5), `COUNTRY_CODE` (`US`), `OUTBOX_RETENTION_DAYS` (7).

В односервисной схеме (мост и API в одном контейнере) значения по умолчанию подходят: мост слушает `127.0.0.1:3000`, API ходит на `http://127.0.0.1:3000`. `docker/start.sh` и `start_local.py` передают `X-Bridge-Secret` в `/restore-all`, если секрет задан.
