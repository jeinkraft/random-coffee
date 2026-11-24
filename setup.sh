#!/bin/bash

set -e

ENV_FILE=".env"
EXAMPLE_FILE="env.example"

echo "🎲 Random Coffee Bot — Setup"
echo ""

# 1. Проверка .env
if [ ! -f "$ENV_FILE" ]; then
    echo "❌ Файл .env не найден. Создаю из шаблона..."
    cp "$EXAMPLE_FILE" "$ENV_FILE"
    echo "✅ Создан .env"
    echo ""
    echo "⚠️  ВАЖНО: Откройте файл .env в редакторе и заполните:"
    echo "   1. TELEGRAM_BOT_TOKEN — токен от @BotFather"
    echo "   2. CHAT_ID — ID закрытого чаптера (узнайте через @userinfobot)"
    echo ""
    echo "   Команда для редактирования:"
    echo "   nano .env   или   code .env"
    exit 1
fi

# 2. Проверка что переменные заполнены
# Strip surrounding single/double quotes so TELEGRAM_BOT_TOKEN="123:TEST"
# is validated (and later passed on) as the unquoted value.
unquote() {
    local v="$1"
    case "$v" in
        \"*\") v="${v#\"}"; v="${v%\"}" ;;
        \'*\') v="${v#\'}"; v="${v%\'}" ;;
    esac
    printf '%s' "$v"
}
TOKEN=$(unquote "$(grep "^TELEGRAM_BOT_TOKEN=" "$ENV_FILE" | cut -d'=' -f2)")
CHAT_ID=$(unquote "$(grep "^CHAT_ID=" "$ENV_FILE" | cut -d'=' -f2)")

if [ -z "$TOKEN" ] || [ "$TOKEN" = "ВАШ_ТОКЕН_ЗДЕСЬ" ]; then
    echo "❌ TELEGRAM_BOT_TOKEN не заполнен в .env"
    echo "   Получите токен у @BotFather (команда /newbot)"
    exit 1
fi

if [ -z "$CHAT_ID" ] || [ "$CHAT_ID" = "-100XXXXXXXXXX" ]; then
    echo "❌ CHAT_ID не заполнен в .env"
    echo "   Узнайте ID через @userinfobot или @GetTelegramBotId"
    exit 1
fi

echo "✅ Конфигурация проверена"

# 3. Создание папки для БД
mkdir -p bot_data

# 4. Проверка Docker
if ! command -v docker &> /dev/null; then
    echo "❌ Docker не установлен. Установите: https://docs.docker.com/get-docker/"
    exit 1
fi

if ! docker compose version &> /dev/null; then
    echo "❌ Docker Compose не найден. Убедитесь что Docker Desktop или docker-compose-plugin установлен."
    exit 1
fi

echo "✅ Docker найден"
echo ""

# 5. Запуск
echo "🚀 Запускаю бота..."
docker compose up -d --build

echo ""
echo "✅ Бот запущен!"
echo ""
echo "Полезные команды:"
echo "  docker compose logs -f    — смотреть логи"
echo "  docker compose down       — остановить"
echo "  docker compose restart    — перезапустить"
