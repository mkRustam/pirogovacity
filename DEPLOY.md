# Развёртывание сервера с нуля

Инструкция для чистого Ubuntu 24.04 VPS. База создаётся заново, старые данные не переносятся.

Перед каждым блоком команд указано место запуска:

- **VPS** — SSH-сессия на сервере, в этой установке пользователь `root`
- **Компьютер** — ваш локальный терминал, не сервер

Команды для VPS рассчитаны на вход как `root`. Если вы заходите обычным пользователем, добавляйте `sudo`.

Подставьте свои значения:

| Что | Значение в этой установке |
|---|---|
| Репозиторий | `https://github.com/mkRustam/pirogovacity.git` |
| Каталог на сервере | `/opt/pirogovacity` |
| Домен | `pirogovacity.duckdns.org` |
| Публичный API | `https://pirogovacity.duckdns.org` |

Локальный `code/.env` с компьютера на сервер не копируйте. Заполненный серверный `.env` в Git и в чат не отправляйте.

## 1. Проверить сервер и DNS

**Где выполнять: VPS**

```bash
lsb_release -a
uname -m
free -h
df -h /
timedatectl
hostname -I
```

Ожидаемо:

- Ubuntu 24.04
- архитектура `x86_64`
- часы синхронизированы по NTP

**Где выполнять: компьютер**

```bash
dig +short pirogovacity.duckdns.org
```

Должен вернуться IP этого VPS.

## 2. Обновить систему и поставить базовые пакеты

**Где выполнять: VPS**

```bash
apt update
apt upgrade -y
apt install -y ca-certificates curl git ufw nginx
git --version
nginx -v
```

Ожидаемо: версии Git и Nginx без ошибки.

## 3. Поставить Docker Engine и Compose

Официальный способ: репозиторий Docker, не пакет Ubuntu `docker.io`.

**Где выполнять: VPS**

Удалить конфликтующие пакеты, если они есть:

```bash
apt remove $(dpkg --get-selections docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc | cut -f1)
```

Если `apt` напишет, что пакетов нет, это нормально.

Поставить Docker:

```bash
apt update
apt install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc

tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF

apt update
apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
```

Проверка:

```bash
docker --version
docker compose version
systemctl is-active docker
docker run --rm hello-world
```

Ожидаемо: Docker и Compose установлены, статус `active`, в конце `Hello from Docker!`.

## 4. Включить firewall

Сначала разрешите SSH, только потом включайте `ufw`. Иначе можно закрыть себе вход на сервер.

**Где выполнять: VPS**

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw enable
ufw status verbose
```

На вопрос `Proceed with operation (y|n)?` ответьте `y`.

Ожидаемо в статусе:

- `Status: active`
- разрешены `22`, `80`, `443`
- порта `8000` в списке нет

**Где выполнять: VPS**

```bash
ss -lntup
```

Ожидаемо: слушает SSH на `22`. Порт `8000` никто не слушает.

Снаружи `nc` может показывать ложное «порт открыт». Для проверки API позже используйте `curl` и `ss` на сервере.

## 5. Склонировать репозиторий

**Где выполнять: VPS**

```bash
mkdir -p /opt/pirogovacity
git clone https://github.com/mkRustam/pirogovacity.git /opt/pirogovacity
cd /opt/pirogovacity
git log -1 --oneline
ls
test ! -f /opt/pirogovacity/code/.env && echo "OK: .env is not in git"
curl -I http://127.0.0.1/
```

Ожидаемо:

- коммит сервера на месте
- есть каталоги `code` и `tests`
- строка `OK: .env is not in git`
- Nginx на localhost отвечает `200`

## 6. Создать серверный `.env`

**Где выполнять: VPS**

```bash
cd /opt/pirogovacity/code
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
openssl rand -hex 32
openssl rand -hex 32
```

Три строки `openssl` сохраните отдельно:

1. пароль Postgres
2. `JWT_SECRET`
3. `IIKO_WEBHOOK_TOKEN`

Пароль Postgres лучше оставить hex, без символов `@ : / # $`.

**Где выполнять: VPS**

```bash
nano /opt/pirogovacity/code/.env
```

Заполните так:

```env
IIKO_BASE_URL=https://api-ru.iiko.services
IIKO_APP_ID=ваш_iiko_app_id
IIKO_CLIENT_SECRET=ваш_iiko_client_secret
IIKO_API_KEY=ваш_iiko_api_key
IIKO_ORGANIZATION_ID=
IIKO_PRICE_CATEGORY_ID=
IIKO_TERMINAL_GROUP_ID=
POSTGRES_USER=pirogova
POSTGRES_PASSWORD=пароль_из_первого_openssl
POSTGRES_DB=pirogova
DATABASE_URL=postgresql+asyncpg://pirogova:пароль_из_первого_openssl@localhost:5432/pirogova
JWT_SECRET=строка_из_второго_openssl
SMSRU_API_ID=ваш_ключ_smsru
IIKO_WEBHOOK_TOKEN=строка_из_третьего_openssl
YOOKASSA_SHOP_ID=
YOOKASSA_SECRET_KEY=
YOOKASSA_RETURN_URL=
IIKO_ONLINE_PAYMENT_TYPE_ID=
```

Обязательно:

- `POSTGRES_PASSWORD` и пароль внутри `DATABASE_URL` совпадают
- `JWT_SECRET` не пустой
- `SMSRU_API_ID` заполнен, иначе код входа будет `0000`
- `POST /auth/call` возвращает `phone`, `method` и `code_length`. Имя сервиса доставки в ответ не входит
- `IIKO_WEBHOOK_TOKEN` заполнен, иначе `POST /iiko/webhook` ответит `503`

ЮKassa можно оставить пустой: онлайн-оплата тогда закрыта.

`DATABASE_URL` в `.env` может указывать на `localhost`. Compose для контейнера API сам подставит хост `postgres`.

**Где выполнять: VPS**

Проверка без показа секретов:

```bash
ls -l /opt/pirogovacity/code/.env
python3 - <<'PY'
from pathlib import Path
vals = {}
for line in Path("/opt/pirogovacity/code/.env").read_text().splitlines():
    if line and "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        vals[k] = v
required = [
    "IIKO_APP_ID", "IIKO_CLIENT_SECRET", "IIKO_API_KEY",
    "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
    "DATABASE_URL", "JWT_SECRET", "SMSRU_API_ID", "IIKO_WEBHOOK_TOKEN",
]
for key in required:
    value = vals.get(key, "")
    print(f"{key}: {'set' if value.strip() else 'EMPTY'}")
print("db_password_matches_url:", vals.get("POSTGRES_PASSWORD","") in vals.get("DATABASE_URL",""))
PY
```

Ожидаемо: права `-rw-------`, все обязательные поля `set`, `db_password_matches_url: True`.

## 7. Запустить API и Postgres

Первая сборка может занять несколько минут.

**Где выполнять: VPS**

```bash
cd /opt/pirogovacity/code
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 api
```

Ожидаемо:

- `pirogova-postgres` в статусе `healthy`
- `pirogova-api` запущен
- в логах есть миграции и старт Uvicorn

**Где выполнять: VPS**

```bash
curl -i http://127.0.0.1:8000/place
curl -i http://127.0.0.1:8000/services
ss -lntp | grep 8000
```

Ожидаемо:

- `/place` и `/services` отвечают `200` и JSON
- `8000` слушает `127.0.0.1:8000`

Эти `curl` к `127.0.0.1` запускайте только на VPS. С компьютера `127.0.0.1` — это ваш компьютер, не сервер.

## 8. Поставить Nginx перед API

**Где выполнять: VPS**

```bash
cat > /etc/nginx/sites-available/pirogovacity <<'EOF'
server {
    listen 80;
    server_name pirogovacity.duckdns.org;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 60s;
    }
}
EOF

ln -sfn /etc/nginx/sites-available/pirogovacity /etc/nginx/sites-enabled/pirogovacity
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl reload nginx
```

**Где выполнять: VPS**

```bash
curl -i http://pirogovacity.duckdns.org/place
curl -i http://pirogovacity.duckdns.org/services
```

Ожидаемо: `nginx -t` успешен, оба адреса отвечают `200` и JSON.

`curl -I` для `/place` даст `405`: `-I` отправляет `HEAD`, а `/place` принимает только `GET`. Для проверки используйте `curl -i`.

## 9. Включить HTTPS

Официальный способ Certbot для Linux — snap. Не ставьте одновременно snap и apt-пакет Certbot.

**Где выполнять: компьютер**

Сначала проверьте, что HTTP снаружи открывает API:

```bash
curl -i --max-time 10 http://pirogovacity.duckdns.org/services
```

Ожидаемо: `200` и JSON.

**Где выполнять: VPS**

```bash
snap install --classic certbot
ln -sfn /snap/bin/certbot /usr/local/bin/certbot
certbot --nginx -d pirogovacity.duckdns.org
```

Во время `certbot`:

- укажите email
- согласитесь с условиями Let's Encrypt
- включите redirect с HTTP на HTTPS

**Где выполнять: VPS**

```bash
curl -I --max-time 10 http://pirogovacity.duckdns.org/services
curl -i --max-time 10 https://pirogovacity.duckdns.org/place
curl -i --max-time 10 https://pirogovacity.duckdns.org/services
certbot renew --dry-run
ss -lntp | grep -E ':80|:443|:8000'
```

Ожидаемо:

- HTTP отвечает `301` на HTTPS
- HTTPS `/place` и `/services` отвечают `200`
- dry-run продления сертификата успешен
- Nginx слушает `80` и `443`
- API слушает только `127.0.0.1:8000`

**Где выполнять: компьютер**

Дополнительная проверка снаружи:

```bash
curl -i --max-time 10 https://pirogovacity.duckdns.org/services
```

Ожидаемо: `200` и JSON.

## 10. Проверить секреты и webhook

**Где выполнять: VPS**

```bash
python3 - <<'PY'
from pathlib import Path
vals = {}
for line in Path("/opt/pirogovacity/code/.env").read_text().splitlines():
    if line and "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        vals[k] = v.strip()
print("SMSRU_API_ID:", "set" if vals.get("SMSRU_API_ID") else "EMPTY")
print("IIKO_WEBHOOK_TOKEN:", "set" if vals.get("IIKO_WEBHOOK_TOKEN") else "EMPTY")
PY
curl -i -X POST https://pirogovacity.duckdns.org/iiko/webhook
```

Ожидаемо:

- оба поля `set`
- `POST /iiko/webhook` без токена отвечает `401`

Публичный адрес API после установки:

```text
https://pirogovacity.duckdns.org
```

Webhook-адреса:

```text
https://pirogovacity.duckdns.org/iiko/webhook
https://pirogovacity.duckdns.org/yookassa/webhook
```

Регистрация webhook в iiko в эту инструкцию не входит.

## 11. Обновить уже установленный сервер

**Где выполнять: VPS**

```bash
cd /opt/pirogovacity
git pull
cd code
docker compose up -d --build
curl -i https://pirogovacity.duckdns.org/place
```

`.env` при `git pull` не затирается: этого файла нет в репозитории.
