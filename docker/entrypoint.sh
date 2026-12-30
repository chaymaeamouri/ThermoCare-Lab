#!/bin/sh
set -e

mkdir -p /app/data

if [ "${RUN_MIGRATIONS:-0}" = "1" ] || [ "${RUN_MIGRATIONS:-0}" = "true" ]; then
    echo "Application des migrations Django..."
    python manage.py migrate --noinput
fi

if [ "${AUTO_CREATE_DEMO_ACCOUNTS:-0}" = "1" ] || [ "${AUTO_CREATE_DEMO_ACCOUNTS:-0}" = "true" ]; then
    echo "Création / mise à jour des comptes de démonstration..."
    python manage.py create_demo_accounts
fi

exec "$@"
