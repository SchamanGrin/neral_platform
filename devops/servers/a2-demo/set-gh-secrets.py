#!/usr/bin/env python3
"""Секреты выкатки демо-машины в GitHub neral-reports и neral-reports-llm (инфраструктурные: доступ к машине и S3).

Данные окружения — inventory.env рядом (не в git, шаблон inventory.env.example); ключи — в KEYS_DIR. Значения идут в gh
через stdin и не печатаются. Запуск — владельцем: python3 -I servers/a2-demo/set-gh-secrets.py. Повторный запуск
перезаписывает значения.
"""
import os
import subprocess


def read_env(path):
    env = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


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

for repo, bucket in (("neral-reports", inv["S3_BUCKET_REPORTS"]), ("neral-reports-llm", inv["S3_BUCKET_GATEWAY"])):
    for name, val in {**common, "S3_BUCKET_SNAPSHOT": bucket}.items():
        p = subprocess.run(["gh", "secret", "set", name, "-R", "SchamanGrin/" + repo],
                           input=val, capture_output=True, text=True)
        print(repo, name, "ok" if p.returncode == 0 else "ОШИБКА " + p.stderr.strip()[:200])
