"""Client for the teacher's GAP HTTP API. Uses only Python's standard library.

    py gap_client_example.py                  # GET /health only
    py gap_client_example.py --run            # solve, read Qoil, close session
    py gap_client_example.py --run --show-token  # visible token entry

Set GAP_API_URL and GAP_API_TOKEN locally, or enter them when prompted.
The token prompt is hidden unless --show-token is passed.
No credentials are saved by this script.
"""

import argparse
import getpass
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


from gap_integration.http_client import ApiError, ClientError, GapClient, QOIL_TAG


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Требуется положительное конечное число секунд.")
    return number


def main():
    parser = argparse.ArgumentParser(description="Проверка HTTP API GAP преподавателя.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--health-only", action="store_true", help="Только /health (по умолчанию).")
    mode.add_argument("--run", action="store_true", help="Один расчёт и чтение Qoil: два задания API.")
    parser.add_argument("--show-token", action="store_true", help="Показывать токен при вводе в консоли.")
    parser.add_argument("--create-if-missing", action="store_true", help="Создать модель, если GET /v1/model вернул 404.")
    parser.add_argument("--wait-seconds", type=positive_seconds, default=180, help="Ожидание каждого задания (по умолчанию 180 с).")
    args = parser.parse_args()
    if args.create_if_missing and not args.run:
        parser.error("--create-if-missing используется вместе с --run")
    client = None
    try:
        url = os.environ.get("GAP_API_URL", "").strip() or input("Адрес API от преподавателя: ").strip()
        client = GapClient(url)
        client.health()
        print("API готов: /health подтвердил доступность GAP и проверку расчётов.")
        if args.run:
            client.token = os.environ.get("GAP_API_TOKEN", "").strip()
            if not client.token:
                if args.show_token:
                    client.token = input("Bearer токен (ввод виден): ").strip()
                else:
                    client.token = getpass.getpass("Bearer токен (ввод скрыт): ").strip()
            if not client.token:
                raise ClientError("Токен не указан.")
            value = client.run(args.create_if_missing, args.wait_seconds)
            print("Qoil =", client.safe(json.dumps(value, ensure_ascii=False)))
            print("Единицы уточняйте по модели GAP: инструкция API их не задаёт.")
        return 0
    except (ClientError, EOFError) as exc:
        print("Ошибка:", client.safe(exc) if client else str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nОстановлено пользователем. Уже принятое сервером задание может продолжить работу.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
