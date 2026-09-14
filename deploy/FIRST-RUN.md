# Первый запуск на VPS — проверка непринятого развёртывания

Это **не** ввод в эксплуатацию. Ни `#12`, ни `#13` не приняты; цель прогона —
получить недостающее доказательство того, что Docker-путь работает, чтобы
принятие вообще стало возможным. Полный прогон и есть условие приёмки `#13`, и
выполняется он до неё, а не после.

Сервер: Ubuntu 24.04, `167.233.113.20`. Всё, что запускается, — синтетическое.

## Что даёт изоляцию от того, что уже есть на машине

| Ресурс | Как отделён |
|---|---|
| Compose-проект | имя `pls-test`; чужие контейнеры и тома не видит и не трогает |
| Том БД | `pls-test-pgdata`, отдельный |
| Сеть | `pls-test`, фиксированная подсеть `172.31.240.0/24` |
| Порты | `127.0.0.1:5433` (БД) и `127.0.0.1:8000` (web) — наружу ничего |
| Каталог | `/opt/pls` |
| Правила egress | только для подсети проекта, в цепочке `DOCKER-USER` |

Перед началом убедиться, что ничего из этого не занято:

```bash
ss -lntp | grep -E ':(5433|8000)\b' || echo "порты свободны"
docker ps -a --filter label=com.docker.compose.project --format '{{.Names}}'
docker volume ls --format '{{.Name}}' | grep -i pls || echo "томов pls нет"
ip route | grep -F 172.31.240 || echo "подсеть свободна"
```

Если занято — менять `PLS_DB_PORT`, `PLS_WEB_PORT`, `PLS_TEST_SUBNET` в `.env`,
**не** останавливая чужое.

## Шаги, которым нужна сеть, и шаги после ограничения

Сеть нужна ровно трём шагам, и все три идут до включения ограничений:

| Шаг | Нужна сеть | Куда ходит |
|---|---|---|
| 1. `git clone` | да | github.com |
| 2. `docker build` | да | registry базовых образов, PyPI через uv |
| 3. `docker pull postgres:17-alpine` | да | registry |
| 4. `egress-lockdown.sh apply` | нет | — |
| 5. `compose up`, миграции, readiness | нет | только сеть проекта |
| 6. `smoke.sh`, `backup.sh`, `restore.sh` | нет | только сеть проекта и диск |

После шага 4 пересборка образа работать не будет — это ожидаемо: сначала
`egress-lockdown.sh remove`, потом сборка, потом `apply` снова.

## Порядок

```bash
# 0. Зафиксировать, что уже работает на машине, чтобы потом сверить.
docker ps --format '{{.Names}}' | sort > /tmp/before-containers.txt
systemctl list-units --type=service --state=running --no-pager > /tmp/before-services.txt

# 1. Код. Конкретный коммит, не ветка.
sudo mkdir -p /opt/pls && sudo chown "$USER" /opt/pls
git clone https://github.com/vahovkirill2003-hub/personal-leverage-system /opt/pls
cd /opt/pls && git checkout <SHA головы #13>

# 2. Конфигурация. Секретов, дающих доступ куда-либо, здесь нет:
#    пароль БД локальный, токен Telegram синтетический.
cd /opt/pls/deploy
cp .env.example .env
sed -i "s|REPLACE_ME|$(openssl rand -base64 24 | tr -d '/+=')|g" .env
chmod 600 .env
$EDITOR .env          # сверить порты и PLS_TEST_SUBNET с занятыми на машине

# 3. Образ и базовый образ БД — пока сеть открыта.
./scripts/release.sh "$(git rev-parse HEAD)"
docker pull postgres:17-alpine

# 4. Ограничение исходящего доступа для контейнеров проекта.
sudo ./scripts/egress-lockdown.sh apply

# 5. Запуск. Миграции отдельным шагом до web.
docker compose -f compose.deploy.yaml --env-file .env up -d --wait

# 6. Проверки — с фиксацией фактического вывода каждой.
./scripts/healthcheck.sh                     | tee /tmp/pls-health.txt
sudo ./scripts/egress-lockdown.sh verify     | tee /tmp/pls-egress.txt
./scripts/smoke.sh                           | tee /tmp/pls-smoke.txt

# 7. Автозапуск — только если шаг 6 прошёл целиком.
sudo cp pls-test.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now pls-test

# 8. Сверка, что чужое не тронуто.
diff <(docker ps --format '{{.Names}}' | grep -v '^pls-test' | sort) /tmp/before-containers.txt
systemctl list-units --type=service --state=running --no-pager | diff - /tmp/before-services.txt || true
```

Шаг 6 — это и есть недостающее доказательство: сборка, миграции, readiness,
команда через `execute_trigger`, перезапуск, повтор с тем же ключом, конкурентный
повтор, резервная копия и восстановление.

## Откат прогона

Полностью убрать за собой, ничего чужого не затронув:

```bash
sudo systemctl disable --now pls-test 2>/dev/null || true
sudo rm -f /etc/systemd/system/pls-test.service && sudo systemctl daemon-reload
sudo /opt/pls/deploy/scripts/egress-lockdown.sh remove
cd /opt/pls/deploy && docker compose -f compose.deploy.yaml --env-file .env down --volumes
docker volume rm pls-test-pgdata 2>/dev/null || true
docker network rm pls-test 2>/dev/null || true
```

## Что зафиксировать в отчёте о прогоне

Фактический вывод шагов 5–6 целиком, версию PostgreSQL в контейнере
(`docker compose exec postgres postgres --version`), голову миграций и SHA
развёрнутого коммита. Без этого прогон не считается выполненным.
