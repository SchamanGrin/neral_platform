#!/usr/bin/env python3
"""Publish bounded, redacted diagnostic snapshots, never raw platform files.

Only fixed Docker sources from one verified Compose project are read. Unsupported
sources remain explicit in the manifest; this collector is not a live stream.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

LIMIT = 8 * 1024 * 1024
PAGE_BYTES = 64 * 1024
SERVICES = ("airflow-scheduler", "airflow-webserver", "clickhouse", "bi")
UNAVAILABLE = {
    "airflow-task": "task files in airflow-logs volume are not collected",
    "clickhouse-query": "system.query_log is not explicitly configured or collected",
    "bi-build": "build output is mixed into lab.log; no per-SHA build artifact yet",
    "deploy": "activation output and controller delivery diagnostics are not collected",
}
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


class Refused(Exception):
    pass


def private_dir(path):
    for component in (path.absolute(), *path.absolute().parents):
        if component.is_symlink():
            raise Refused("symlink directory refused")
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise Refused("owned private directory required")


def read_private(path, limit=LIMIT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Refused("owned private regular file required")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise Refused("source oversized")
    return data


def secrets_from(state, page):
    values = []
    for line in read_private(state / "secret.env", 65536).decode().splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"[A-Z_]+='([^'\r\n]*)'", line)
        if not match:
            raise Refused("secret format invalid")
        if match[1]:
            values.append(match[1])
    values.append(read_private(state / "page-password", 4096).decode().strip())
    credentials = json.loads(read_private(page / "candidate-credentials.json", 65536))
    if not isinstance(credentials, dict) or not all(isinstance(v, str) for v in credentials.values()):
        raise Refused("credential format invalid")
    values.extend(credentials.values())
    return sorted(set(v for v in values if v), key=len, reverse=True)


def redact(text, secrets):
    for value in secrets:
        text = text.replace(value, "[REDACTED]")
    text = re.sub(r"(?im)((?:authorization|proxy-authorization|x-clickhouse-key|cookie|set-cookie)\s*[:=]\s*)[^\r\n]+",
                  r"\1[REDACTED]", text)
    return re.sub(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@]+(?::[^\s/@]*)?@",
                  r"\1[REDACTED]@", text)


def run_bounded(command):
    # Spool to a private unnamed file; a chatty container must not exhaust RAM.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT)
        try:
            import time
            deadline = time.monotonic() + 30
            while proc.poll() is None:
                if os.fstat(output.fileno()).st_size > LIMIT or time.monotonic() > deadline:
                    raise Refused("source timeout or oversized")
                time.sleep(0.02)
            if proc.returncode != 0:
                raise Refused("source command failed")
            output.seek(0)
            data = output.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise Refused("source oversized")
            return data.decode("utf-8", errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def docker_source(project, service, run=run_bounded):
    if not IDENTIFIER.fullmatch(project) or service not in SERVICES:
        raise Refused("unknown source")
    ids = run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + project,
               "--filter", "label=com.docker.compose.service=" + service]).split()
    if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", ids[0]):
        raise Refused("source missing or ambiguous")
    info = json.loads(run(["docker", "inspect", ids[0]]))
    labels = info[0]["Config"]["Labels"]
    log_config = info[0]["HostConfig"]["LogConfig"]
    if (log_config.get("Type") != "json-file"
            or log_config.get("Config", {}).get("max-size") != "10m"
            or log_config.get("Config", {}).get("max-file") != "3"):
        raise Refused("source retention configuration mismatch")
    if (labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != service):
        raise Refused("source ownership mismatch")
    return run(["docker", "logs", "--timestamps", ids[0]])


def write_atomic(directory, name, data):
    fd, temporary = tempfile.mkstemp(prefix=".diagnostics-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / name)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def publish(page, assignment, sources, secrets, now=None):
    private_dir(page)
    directory = page / "diagnostics"
    directory.mkdir(mode=0o700, exist_ok=True)
    private_dir(directory)
    lock_fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Refused("unsafe publication lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        generation = uuid.uuid4().hex
        manifest = {"assignment": assignment, "generation": generation,
                    "collected_at": now or dt.datetime.now(dt.timezone.utc).isoformat(),
                    "stale_after_seconds": 120, "retention": "latest snapshot only; Docker json-file 10m x 3",
                    "gap": "history before Docker retained window may be lost; no full-history guarantee",
                    "redaction": "known runtime and candidate values, auth headers and URL credentials; arbitrary secrets not guaranteed",
                    "untrusted": True, "sha_attribution": "unavailable; container logs may span deployments",
                    "time_filtering": "unavailable; pages are byte-order snapshot segments, not timestamp-indexed records",
                    "sources": {}}
        for source in (*SERVICES, *UNAVAILABLE):
            value = sources.get(source)
            if isinstance(value, str):
                if len(value.encode()) > LIMIT:
                    manifest["sources"][source] = {"status": "oversized", "pages": []}
                    continue
                clean = redact(value, secrets)
                if len(clean.encode()) > LIMIT:
                    manifest["sources"][source] = {"status": "oversized", "pages": []}
                    continue
                pages = []
                # Slice characters so each page remains independently valid UTF-8.
                for offset in range(0, len(clean), PAGE_BYTES // 4):
                    name = "%s-%s-%d.json" % (generation, source, len(pages))
                    write_atomic(directory, name, json.dumps({"text": clean[offset:offset + PAGE_BYTES // 4]},
                                                            ensure_ascii=True).encode())
                    pages.append(name)
                manifest["sources"][source] = {"status": "ok", "pages": pages,
                                                 "empty": not clean, "redacted": clean != value}
            else:
                manifest["sources"][source] = {"status": "unavailable" if source in UNAVAILABLE else "failed",
                                                 "reason": UNAVAILABLE.get(source, "source read failed; not an empty log"), "pages": []}
        write_atomic(directory, "manifest.json", json.dumps(manifest).encode())
        # Old cursors fail explicitly after refresh. Never delete unrecognized paths.
        for child in directory.iterdir():
            if re.fullmatch(r"[0-9a-f]{32}-[a-z-]+-\d+\.json", child.name) and not child.name.startswith(generation):
                child.unlink()
        return manifest


def collect(state, assignment, project, run=run_bounded):
    if not IDENTIFIER.fullmatch(assignment) or not IDENTIFIER.fullmatch(project):
        raise Refused("invalid assignment or project")
    private_dir(state)
    page = state / "page"
    private_dir(page)
    # Explicit trusted binding is required; never infer assignment from a request or logs.
    binding = json.loads(read_private(state / "diagnostics-binding.json", 4096))
    if binding != {"assignment": assignment, "project": project}:
        raise Refused("assignment binding mismatch")
    secrets = secrets_from(state, page)
    collected_at = dt.datetime.now(dt.timezone.utc).isoformat()
    sources = {}
    for service in SERVICES:
        try:
            sources[service] = docker_source(project, service, run)
        except (Refused, OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            sources[service] = None
    return publish(page, assignment, sources, secrets, now=collected_at)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--assignment", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        result = collect(args.state, args.assignment, args.project)
        print("diagnostic snapshot published; inspect manifest for source failures and gaps")
        return 0 if all(s["status"] == "ok" for s in result["sources"].values()) else 2
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("diagnostic collection refused; no raw diagnostics printed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
