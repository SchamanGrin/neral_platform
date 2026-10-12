"""Итоги наборов стенда (R11, R12): python3 -I junit.py merge <выход> <вход>… | verify <xml> <собранные>…

merge — слить `junit-xml` проходов набора (параллельный и монопольный) в один; verify — сверить множество тестов
`classname::name` в `junit-xml` с собранными `--collect-only -q` (файлы со списком nodeid): код 1 и перечень
недостающих и лишних при расхождении.
"""

import re
import sys
import xml.etree.ElementTree as ET


def suites(path: str) -> list[ET.Element]:
    root = ET.parse(path).getroot()
    return [root] if root.tag == "testsuite" else list(root.iter("testsuite"))


def merge(out: str, inputs: list[str]):
    root = ET.Element("testsuites")
    total = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    time_ = 0.0
    merged = ET.SubElement(root, "testsuite", name="pytest")
    for p in inputs:
        for s in suites(p):
            for k in total:
                total[k] += int(s.get(k, 0) or 0)
            time_ += float(s.get("time", 0) or 0)
            for child in list(s):
                merged.append(child)
    for k, v in total.items():
        merged.set(k, str(v))
    merged.set("time", f"{time_:.3f}")
    ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)


def key(nodeid: str) -> str:
    """nodeid → `classname::name`, как его пишет junitxml pytest (`mangle_test_address`)."""
    path, br, params = nodeid.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += br + params
    return ".".join(names[:-1]) + "::" + names[-1]


def verify(xml: str, collected: list[str]) -> int:
    want = set()
    for p in collected:
        for line in open(p, encoding="utf-8"):
            line = line.rstrip("\n")
            if re.match(r"^\S+?\.py::\S", line):
                want.add(key(line.strip()))
    got = {f"{tc.get('classname', '')}::{tc.get('name', '')}" for s in suites(xml) for tc in s.iter("testcase")}
    missing, extra = sorted(want - got), sorted(got - want)
    if missing or extra:
        print(f"состав junit-xml не совпал с собранным: недостаёт {len(missing)}, лишних {len(extra)}")
        for k in missing[:20]:
            print(f"  недостаёт {k}")
        for k in extra[:20]:
            print(f"  лишний {k}")
        return 1
    print(f"состав junit-xml совпал с собранным: {len(want)} тестов")
    return 0


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "merge":
        merge(args[0], args[1:])
    elif cmd == "verify":
        sys.exit(verify(args[0], args[1:]))
    else:
        sys.exit(f"junit.py: неизвестная команда {cmd}")
