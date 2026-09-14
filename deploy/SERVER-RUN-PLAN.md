# План серверного прогона и отката

**Коммит:** `bb18163c5a882903f741fcc693e7c87b642a45f8` (голова #13) либо новая
голова, названная явно перед началом. Разворачивается SHA, не ветка.

**Статус:** #12 и #13 не приняты. Прогон выполняется, чтобы получить недостающее
доказательство, и сам по себе приёмкой не является.

Ниже — что именно происходит на машине, в порядке выполнения, с указанием
обратимости каждого шага. Разведка идёт первой и **только чтением**.

## Кто выполняет команды

Команды выполняет Кирилл через консоль провайдера; агент разбирает вывод и
ведёт по шагам. Причина — SSH из среды агента установить не удалось.

Что именно **наблюдалось** (эфемерный контейнер агента, 11 сентября 2026):

- `ssh`, `ssh-keygen`, `sshpass`, пакет `openssh-client` в среде отсутствуют;
- прямое TCP-подключение на `167.233.113.20:22` не завершилось за 12 секунд
  (выход `124`, таймаут);
- запрос `CONNECT` к тому же адресу и порту через настроенный HTTP-прокси
  вернул `curl: (35) Recv failure: Connection reset by peer`.

Что из этого **не следует**: причина. Наблюдения показывают, что соединение не
установилось, и не различают, чем именно оно прервано — политикой прокси,
сетевым фильтром на пути, конфигурацией `sshd` или фильтрацией на стороне
сервера. Ранее сформулированный вывод «порт 22 не пропускается политикой
прокси» был предположением, выданным за измерение, и здесь отзывается.
Отличить варианты можно только проверкой со стороны сервера (слушает ли `sshd`,
что в его журнале, что в правилах хоста) — она входит в разведку ниже.

## Фаза 0. Разведка (только чтение, ничего не меняет)

Выполняется до любых изменений; результат определяет значения в `.env`.

```bash
# Порты: заняты ли 5433 и 8000 на петле
ss -lntp | grep -E '127\.0\.0\.1:(5433|8000)\b' || echo "порты свободны"

# Существующие compose-проекты, контейнеры, тома, сети
docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
docker volume ls --format '{{.Name}}'
docker network ls --format '{{.Name}}\t{{.Driver}}\t{{.Scope}}'
docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'

# Занятые подсети хоста целиком — чтобы выбрать непересекающуюся
ip -o route | awk '{print $1}' | sort -u
ip -o addr show | awk '{print $2, $4}'

# Конфигурация Docker: iptables и цепочка DOCKER-USER
docker info --format 'storage={{.Driver}} cgroup={{.CgroupDriver}} rootless={{.SecurityOptions}}'
cat /etc/docker/daemon.json 2>/dev/null || echo "daemon.json отсутствует (значения по умолчанию)"
sudo iptables -S DOCKER-USER 2>/dev/null || echo "цепочки DOCKER-USER нет"
sudo iptables -S | head -20
command -v nft && sudo nft list tables 2>/dev/null | head

# Службы и место
systemctl list-units --type=service --state=running --no-pager
df -h /var/lib/docker /var/backups 2>/dev/null
docker --version; docker compose version
```

Что из этого следует:

| Находка | Что делаю |
|---|---|
| Порт 5433 или 8000 занят | меняю `PLS_DB_PORT` / `PLS_WEB_PORT` в `.env` |
| Подсеть `172.31.240.0/24` пересекается с существующей | выбираю свободную, правлю `PLS_TEST_SUBNET`; подсеть выбираю **я по факту**, а не угадываю заранее |
| Нет цепочки `DOCKER-USER` или Docker работает rootless / на `nftables` | egress-скрипт **не применяю**, докладываю: правила рассчитаны на `iptables` + `DOCKER-USER`. Прогон либо идёт без ограничения egress с явной пометкой, либо ждёт переписанного правила — решает Кирилл |
| Есть чужой compose-проект с именем `pls-test` или том `pls-test-pgdata` | останавливаюсь и докладываю: ничего не перезаписываю |

Снимок «до» для последующей сверки:

```bash
docker ps --format '{{.Names}}' | sort > ~/pls-before-containers.txt
systemctl list-units --type=service --state=running --no-pager > ~/pls-before-services.txt
sudo iptables -S DOCKER-USER > ~/pls-before-dockeruser.txt 2>/dev/null || true
```

## Фаза 1. Установка (нужна сеть)

| Шаг | Что меняет | Откат |
|---|---|---|
| `git clone` в `/opt/pls`, `checkout <SHA>` | новый каталог | `rm -rf /opt/pls` |
| `.env` из примера, пароль БД `openssl rand`, `chmod 600` | файл в `/opt/pls/deploy` | удаляется вместе с каталогом |
| `./scripts/release.sh <SHA>` | локальный образ `pls:<SHA>` | `docker image rm` |
| `docker pull postgres:17-alpine` | образ в кэше | `docker image rm` |

Секретов, дающих доступ куда-либо, не создаётся: пароль БД локальный и слушает
только петлю, токен Telegram синтетический.

## Фаза 2. Ограничение egress (сеть уже не нужна)

```bash
sudo ./scripts/egress-lockdown.sh apply
```

Правила ставятся в `DOCKER-USER` и матчатся по подсети проекта. Хостовой трафик,
включая SSH, идёт через `INPUT`/`OUTPUT` и не затрагивается. Откат — `remove`.

**Пересборка образа при действующем ограничении невозможна, и снимать
ограничение с работающего приложения нельзя.** Если во время прогона понадобится
новый образ, порядок такой: `compose stop web worker scheduler` → `remove` →
сборка → `apply` → `compose start`. Приложение при снятом ограничении не
работает ни секунды.

## Фаза 3. Запуск и проверки

```bash
docker compose -f compose.deploy.yaml --env-file .env up -d --wait
docker compose exec -T postgres postgres --version | tee ~/pls-pgversion.txt
./scripts/healthcheck.sh                 | tee ~/pls-health.txt
sudo ./scripts/egress-lockdown.sh verify | tee ~/pls-egress.txt
./scripts/smoke.sh                       | tee ~/pls-smoke.txt
```

`smoke.sh` — это и есть требуемый полный прогон: команда через `execute_trigger`,
сохранённый outcome, перезапуск контейнеров, повтор с тем же ключом, сверка
исхода и эффектов, конкурентный повтор, резервная копия, восстановление в
соседнюю базу.

Автозапуск ставится **только если фаза 3 прошла целиком**:

```bash
sudo cp pls-test.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now pls-test
```

## Фаза 4. Сверка, что чужое не тронуто

```bash
diff <(docker ps --format '{{.Names}}' | grep -v '^pls-test' | sort) ~/pls-before-containers.txt
systemctl list-units --type=service --state=running --no-pager | diff - ~/pls-before-services.txt || true
sudo iptables -S DOCKER-USER | grep -v pls-test-egress | diff - ~/pls-before-dockeruser.txt || true
```

## Откат прогона целиком

Выполняется в этом порядке; каждая строка безопасна при повторе:

```bash
sudo systemctl disable --now pls-test 2>/dev/null || true
sudo rm -f /etc/systemd/system/pls-test.service && sudo systemctl daemon-reload
sudo /opt/pls/deploy/scripts/egress-lockdown.sh remove
cd /opt/pls/deploy && docker compose -f compose.deploy.yaml --env-file .env down --volumes
docker volume rm pls-test-pgdata 2>/dev/null || true
docker network rm pls-test 2>/dev/null || true
docker image rm "pls:<SHA>" 2>/dev/null || true
sudo rm -rf /opt/pls
```

После отката повторить фазу 4: состояние машины должно совпасть со снимком «до».

## Что предъявляется как результат прогона

Фактический вывод: `~/pls-pgversion.txt`, `~/pls-health.txt`, `~/pls-egress.txt`,
`~/pls-smoke.txt`, результат фазы 4, SHA развёрнутого коммита и голова миграций.
Без полного вывода прогон не считается выполненным.
