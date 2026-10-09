#!/usr/bin/env python3
"""Поля контракта (contract.md, раздел 1) демо-машины в GitHub neral-reports и neral-reports-llm.

Несекретные значения — переменные репозитория (gh variable set): строка сервиса таблицы «Договорённости» README.md,
только для сервисов, принявших контракт. Доступ к машине и S3 — секреты репозитория (gh secret set). Данные окружения —
inventory.env рядом (не в git, шаблон inventory.env.example); ключи — в KEYS_DIR. Значения идут в gh через stdin и не
печатаются — ни сами, ни в тексте ошибки gh: только имя и статус. Любая неуспешная запись — ненулевой код выхода.
Запуск — владельцем: python3 -I servers/a2-demo/set-gh-secrets.py. Повторный запуск перезаписывает значения.
"""
import os
import subprocess
import sys


def read_env(path):
    env = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


# строки таблицы «Договорённости» (README.md) сервисов, принявших контракт 1.0.0; правятся вместе с таблицей
SERVICES = {
    "neral-reports": {"domain": "reports.neral.tech", "port": 8090, "data_dir": "/srv/reports",
                      "project": "neral-reports"},
}

inv = read_env(os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.env"))
keys = inv["KEYS_DIR"]
s3 = read_env(os.path.join(keys, inv["S3_ENV_FILE"]))

common = {
    "DEPLOY_HOST": inv["HOST_PUBLIC_IP"],
    "DEPLOY_SSH_KEY": open(os.path.join(keys, inv["DEPLOY_KEY_FILE"])).read(),
    "DEPLOY_KNOWN_HOSTS": f'{inv["HOST_PUBLIC_IP"]} {inv["HOST_KEY_ED25519"]}\n',
    "S3_ENDPOINT": s3["S3_ENDPOINT"],
    "S3_REGION": "us-east-1",  # Ceph A2 отвергает иной location-constraint при записи rclone (проверено 2026-10-09)
    "S3_ACCESS_KEY": s3["S3_ACCESS_KEY"],
    "S3_SECRET_KEY": s3["S3_SECRET_KEY"],
}

failed = 0


def put(kind, repo, name, val):
    """kind — variable | secret; значение — только в stdin gh, ни в аргументах, ни в выводе."""
    global failed
    p = subprocess.run(["gh", kind, "set", name, "-R", "SchamanGrin/" + repo],
                       input=val, capture_output=True, text=True)
    if p.returncode != 0:
        failed += 1
    print(repo, kind, name, "ok" if p.returncode == 0 else f"ОШИБКА (код gh {p.returncode})", flush=True)


for repo, bucket in (("neral-reports", inv["S3_BUCKET_REPORTS"]), ("neral-reports-llm", inv["S3_BUCKET_GATEWAY"])):
    svc = SERVICES.get(repo)
    if svc:
        for name, val in {"SERVICE_DOMAIN": svc["domain"], "SERVICE_URL": "https://" + svc["domain"],
                          "SERVICE_PORT": str(svc["port"]), "DATA_DIR": svc["data_dir"],
                          "COMPOSE_PROJECT": svc["project"]}.items():
            put("variable", repo, name, val)
    for name, val in {**common, "S3_BUCKET_SNAPSHOT": bucket}.items():
        put("secret", repo, name, val)

if failed:
    print(f"не записано: {failed}; текст ошибки gh не печатается (может содержать значение) — проверьте доступ "
          "gh (gh auth status) и повторите запуск", file=sys.stderr)
    sys.exit(1)
