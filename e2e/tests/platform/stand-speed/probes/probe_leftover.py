"""Пробник stand-speed (A4), круг 1: запоминает ресурсы Docker до себя и оставляет контейнер, том и сеть.
Не `test_*` — pytest сам его не собирает."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _docker import PREFIX, docker, save_base, snapshot  # noqa: E402


def test_probe_leftover():
    base = snapshot()
    assert not any(n.startswith(PREFIX) for kind in base.values() for n in kind), f"остатки прошлого круга: {base}"
    save_base(base)
    images = [i for i in docker("images", "--format", "{{.Repository}}:{{.Tag}}").split() if "<none>" not in i]
    assert images, "на ВМ нет ни одного образа — контейнер-остаток создать не из чего"
    docker("network", "create", PREFIX + "net")
    docker("volume", "create", PREFIX + "vol")
    docker("create", "--name", PREFIX + "ctr", "--network", PREFIX + "net", "-v", PREFIX + "vol:/probe", images[0], "true")
