#!/usr/bin/env bash
# Установка или обновление на Ubuntu/Debian. Запускать от root:
#   bash /opt/music/deploy/install.sh
# Имя сервиса = имя папки (/opt/music -> music).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="$(basename "$DIR")"
cd "$DIR"

echo "==> Ставлю ffmpeg и python3-venv"
if ! command -v ffmpeg >/dev/null || ! python3 -c "import venv, ensurepip" 2>/dev/null; then
    apt-get update -qq && apt-get install -y -qq ffmpeg python3-venv
fi
id "$NAME" >/dev/null 2>&1 || useradd --system --home "$DIR" --shell /usr/sbin/nologin "$NAME"

echo "==> Ставлю зависимости"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

if [ ! -f .env ]; then
    read -rp "Токен бота от @BotFather: " TOKEN
    read -rp "Ваш Telegram ID (несколько через запятую): " OWNERS
    cp .env.example .env
    sed -i "s#^BOT_TOKEN=.*#BOT_TOKEN=$TOKEN#; s#^OWNER_IDS=.*#OWNER_IDS=$OWNERS#" .env
fi
mkdir -p data/tmp
chown -R "$NAME:$NAME" data
chown "$NAME:$NAME" .env && chmod 600 .env

sed -e "s#/opt/music#$DIR#g" -e "s#^User=music#User=$NAME#" -e "s#^Group=music#Group=$NAME#" \
    deploy/music.service > "/etc/systemd/system/$NAME.service"
# раз в неделю обновляем yt-dlp: YouTube часто что-то меняет
sed -e "s#/opt/music#$DIR#g" -e "s#music.service#$NAME.service#g" deploy/ytdlp-update.service \
    > "/etc/systemd/system/$NAME-ytdlp.service"
cp deploy/ytdlp-update.timer "/etc/systemd/system/$NAME-ytdlp.timer"
sed -i "s#ytdlp-update.service#$NAME-ytdlp.service#" "/etc/systemd/system/$NAME-ytdlp.timer"
systemctl daemon-reload
systemctl enable --now "$NAME-ytdlp.timer" >/dev/null
systemctl enable "$NAME" >/dev/null
systemctl restart "$NAME"
sleep 3
systemctl --no-pager --lines=5 status "$NAME" || true
echo
echo "Готово. Логи: journalctl -u $NAME -f"
echo "Проверка поиска: cd $DIR && .venv/bin/python -m bot.check \"низнайк асха\""
