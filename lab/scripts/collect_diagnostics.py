#!/usr/bin/env python3
"""Publish bounded, redacted diagnostic snapshots, never raw platform files.

Only fixed Docker sources from one verified Compose project are read. Unsupported
sources remain explicit in the manifest; this collector is not a live stream.
"""
import argparse
import bisect
import contextlib
import datetime as dt
import fcntl
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import uuid

LIMIT = 8 * 1024 * 1024
PAGE_BYTES = 64 * 1024
# Separate Docker capture window; json-file rotation is not a hard stdout cap.
DOCKER_LIMIT = 64 * 1024 * 1024
DOCKER_REDACTED_LIMIT = 64 * 1024 * 1024
DOCKER_OUTPUT_LIMIT = 256 * 1024 * 1024
DOCKER_MAX_PAGES = 8192
GENERATION_LIMIT = 4 * DOCKER_OUTPUT_LIMIT + 4 * LIMIT * 12
HTTP_PAGE_LIMIT = 256 * 1024
# A superseded generation stays readable for this window; publication is slowed
# instead of accumulating a full generation every 15s. Disk is bounded by keeping
# at most MAX_RETAINED_GENERATIONS (latest + previous) under a hard byte budget.
READ_WINDOW_SECONDS = 600
MAX_RETAINED_GENERATIONS = 2
RETENTION_BYTES = 2 * GENERATION_LIMIT
GENERATION_NAME = re.compile(r"[0-9a-f]{32}\Z")
GENERATION_PAGE = re.compile(r"([0-9a-f]{32})-[a-z-]+-\d+\.json\Z")
GENERATION_MANIFEST = re.compile(r"([0-9a-f]{32})-manifest\.json\Z")
GENERATION_STAGING = re.compile(r"([0-9a-f]{32})-staging\.json\Z")
STAGING_PROVENANCE = "unpublished diagnostic generation staging marker"
SERVICES = ("airflow-scheduler", "airflow-webserver", "clickhouse", "bi")
UNAVAILABLE = {
    "controller-delivery": "controller-only fetch/delivery errors unavailable on assignment VM",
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


@contextlib.contextmanager
def collection_lock(state):
    private_dir(state)
    fd = os.open(state / '.diagnostics-collection.lock',
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Refused('unsafe collection lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('collection already running') from None
        yield
    finally:
        os.close(fd)


def summary(manifest):
    statuses = {name: source['status'] for name, source in manifest['sources'].items()}
    failed = sorted(name for name, status in statuses.items()
                    if status != 'ok' and not
                    (name in UNAVAILABLE and status == 'unavailable'))
    return {'status': 'source_failures' if failed else
            'partial' if any(s != 'ok' for s in statuses.values()) or
            any(source.get('partial', False) for source in manifest['sources'].values()) else 'complete',
            'failed_sources': failed,
            'unavailable_sources': sorted(n for n, s in statuses.items() if s == 'unavailable')}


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


def redact_metadata(value, secrets):
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, list):
        return [redact_metadata(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact_metadata(item, secrets) for key, item in value.items()}
    return value


def run_bounded(command, limit=None):
    limit = LIMIT if limit is None else limit
    # Read bounded chunks to an unnamed private spool, never an unbounded file sink.
    import selectors
    import time
    with tempfile.TemporaryFile() as output, selectors.DefaultSelector() as selector:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        size = 0
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 30
            while selector.get_map():
                if time.monotonic() > deadline:
                    raise Refused("source timeout")
                for key, _ in selector.select(min(0.1, max(0, deadline - time.monotonic()))):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    size += len(chunk)
                    if size > limit:
                        raise Refused("source oversized")
                    output.write(chunk)
            try:
                proc.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise Refused("source timeout") from None
            if proc.returncode != 0:
                raise Refused("source command failed")
            output.seek(0)
            return output.read().decode("utf-8", errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()


def container_info(project, service, run=run_bounded):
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
    return ids[0], info[0]


def docker_source(project, service, run=run_bounded):
    identity, _ = container_info(project, service, run)
    command = ["docker", "logs", "--timestamps", identity]
    return run(command, limit=DOCKER_LIMIT) if run is run_bounded else run(command)


# No candidate-controlled SQL, selectors or shell fragments enter this command.
QUERY = ("SELECT formatDateTime(event_time_microseconds, '%Y-%m-%dT%H:%i:%S.%fZ', 'UTC') AS timestamp, "
         "query_id, exception_code, exception "
         "FROM system.query_log WHERE user = 'candidate' "
         "AND type IN ('ExceptionBeforeStart', 'ExceptionWhileProcessing') "
         "ORDER BY event_time_microseconds, query_id FORMAT JSONEachRow")


def query_source(project, run=run_bounded):
    identity, _ = container_info(project, "clickhouse", run)
    raw = run(["docker", "exec", identity, "sh", "-c",
               'export CLICKHOUSE_PASSWORD="$CLICKHOUSE_CANDIDATE_PASSWORD"; '
               'exec clickhouse-client --user candidate --log_queries=0 --query "$1"',
               "diagnostics-query", QUERY])
    records = []
    for line in raw.splitlines():
        if len(records) >= 16384:
            raise Refused("query records oversized")
        item = json.loads(line)
        if (set(item) != {"timestamp", "query_id", "exception_code", "exception"}
                or not all(isinstance(item[k], str) for k in ("timestamp", "query_id", "exception"))
                or not isinstance(item["exception_code"], int)):
            raise Refused("invalid query response")
        stamp = parse_timestamp(item["timestamp"])
        if len(item["query_id"].encode()) > 4096:
            raise Refused("query identity oversized")
        records.append({"timestamp": stamp, "query_id": item["query_id"],
                        "file": None, "text": "Code: %d. %s\n" % (item["exception_code"], item["exception"])})
    return records


def task_source(project, run=run_bounded):
    _, info = container_info(project, "airflow-scheduler", run)
    mounts = [m for m in info["Mounts"] if m.get("Destination") == "/opt/airflow/logs"]
    name = project + "_airflow-logs"
    if len(mounts) != 1 or mounts[0].get("Type") != "volume" or mounts[0].get("Name") != name:
        raise Refused("task volume mismatch")
    volumes = json.loads(run(["docker", "volume", "inspect", name]))
    if len(volumes) != 1:
        raise Refused("task volume ambiguous")
    volume = volumes[0]
    if (volume.get("Name") != name or volume.get("Driver") != "local" or volume.get("Options")
            or volume.get("Labels", {}).get("com.docker.compose.project") != project
            or volume.get("Labels", {}).get("com.docker.compose.volume") != "airflow-logs"
            or mounts[0].get("Source") != volume.get("Mountpoint")):
        raise Refused("task volume ownership mismatch")
    root = volume["Mountpoint"]
    if (not isinstance(root, str) or not root.startswith("/") or ".." in Path(root).parts
            or Path(root).parts[1:2] in (("proc",), ("dev",), ("sys",))):
        raise Refused("invalid volume path")
    records, count, size = [], 0, 0
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in Path(root).parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        def visit(directory, prefix, depth):
            nonlocal count, size
            if depth > 16:
                raise Refused("task hierarchy oversized")
            names = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > 4096:
                        raise Refused("task hierarchy oversized")
                    names.append(entry.name)
            for name in sorted(names):
                if depth == 0:
                    if name in ("scheduler", "dag_processor_manager"):
                        continue
                    if not name.startswith("dag_id=") or len(name) <= len("dag_id="):
                        raise Refused("unknown task hierarchy")
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                path = prefix + name
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(name, flags, dir_fd=directory)
                    try:
                        visit(child, path + "/", depth + 1)
                    finally:
                        os.close(child)
                elif depth == 0:
                    raise Refused("task root must be a directory")
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(child, "rb") as handle:
                        opened = os.fstat(handle.fileno())
                        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
                            raise Refused("task file changed")
                        data = handle.read(LIMIT - size + 1)
                        size += len(data)
                        if size > LIMIT:
                            raise Refused("task source oversized")
                        after = os.fstat(handle.fileno())
                        if (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
                            raise Refused("task file rotated during read")
                    records.extend(log_records(data.decode("utf-8", errors="replace"), path))
                    if len(records) > 16384:
                        raise Refused("task records oversized")
                else:
                    raise Refused("unsafe task entry; no partial source published")
        visit(fd, "", 0)
    finally:
        os.close(fd)
    return records


def parse_timestamp(value):
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(dt.timezone.utc).isoformat()


def log_records(text, file=None):
    records = []
    for line in io.StringIO(text):
        if len(records) >= 16384:
            raise Refused("log records oversized")
        match = re.match(r"^\[?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d))", line)
        airflow = re.match(r"^\[(\d{4}-\d\d-\d\d), (\d\d:\d\d:\d\d(?:[.,]\d+)?) UTC\]", line)
        stamp = (parse_timestamp(match[1].replace(",", ".")) if match else
                 parse_timestamp(airflow[1] + "T" + airflow[2].replace(",", ".") + "Z") if airflow else None)
        if stamp is None and records:
            records[-1]["text"].write(line)
        else:
            records.append({"timestamp": stamp, "file": file, "query_id": None, "text": io.StringIO(line)})
            records[-1]["text"].seek(0, io.SEEK_END)
    for record in records:
        record["text"] = record["text"].getvalue()
    return records


def record_pages(records, source, secrets):
    # Match on complete text before pagination, including values crossing records.
    raw = "".join(record["text"] for record in records)
    boundaries, total = [], 0
    for record in records:
        total += len(record["text"])
        boundaries.append(total)
    spans = []
    patterns = [re.escape(value) for value in secrets]
    patterns.extend((r"(?im:(?:authorization|proxy-authorization|x-clickhouse-key|cookie|set-cookie)\s*[:=]\s*[^\r\n]+)",
                     r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/@]+(?::[^\s/@]*)?@"))
    # Keep only cross-record matches; count is bounded by the number of records,
    # even when a short known value matches millions of times in one log.
    for match in re.finditer("|".join(patterns), raw):
        boundary = bisect.bisect_right(boundaries, match.start())
        if boundary < len(boundaries) and boundaries[boundary] < match.end():
            spans.append((match.start(), match.end()))
    pages, entries, used, cursor, encoded_size = [], [], 0, 0, 0
    redacted = redact(raw, secrets) != raw
    span_index = 0
    for number, record in enumerate(records):
        text = record["text"]
        while span_index < len(spans) and spans[span_index][1] <= cursor:
            span_index += 1
        # Only boundary-crossing matches need masking; ordinary redaction keeps its marker.
        cuts = []
        index = span_index
        while index < len(spans) and spans[index][0] < cursor + len(text):
            lo, hi = spans[index]
            cuts.append((max(0, lo - cursor), min(len(text), hi - cursor)))
            index += 1
        if cuts:
            segments, position = [], 0
            for lo, hi in sorted(cuts):
                lo = max(lo, position)
                if hi > lo:
                    segments.extend((text[position:lo], "[REDACTED]"))
                    position = hi
            segments.append(text[position:])
            text = "".join(segments)
        cursor += len(record["text"])
        text = redact(text, secrets)
        metadata = {k: redact(v, secrets) if isinstance(v, str) else v
                    for k, v in record.items() if k != "text"}
        redacted = redacted or any(metadata[k] != record[k] for k in metadata)
        for offset in range(0, max(1, len(text)), PAGE_BYTES // 4):
            entry = dict(metadata, source=source, record=number, continuation=offset > 0,
                         text=text[offset:offset + PAGE_BYTES // 4])
            size = len(json.dumps(entry).encode())
            encoded_size += size
            if encoded_size > LIMIT * 6:
                raise Refused("redacted record metadata oversized")
            if entries and used + size > PAGE_BYTES:
                pages.append({"text": "".join(e["text"] for e in entries), "records": entries})
                entries, used = [], 0
            entries.append(entry)
            used += size
    if entries:
        pages.append({"text": "".join(e["text"] for e in entries), "records": entries})
    return pages, redacted


def docker_redact(text, secrets):
    # Sequential policy matches redact(), without re.sub's per-match fragment list.
    # Bound expansion at every pass, including millions of short known-value matches.
    patterns = [(re.escape(value), "[REDACTED]") for value in secrets]
    patterns += [(r"(?im)((?:authorization|proxy-authorization|x-clickhouse-key|cookie|set-cookie)\s*[:=]\s*)[^\r\n]+",
                  lambda m: m[1] + "[REDACTED]"),
                 (r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@]+(?::[^\s/@]*)?@",
                  lambda m: m[1] + "[REDACTED]@")]
    changed = False
    for pattern, replacement in patterns:
        output, position, size, matched = io.StringIO(), 0, 0, False
        for match in re.finditer(pattern, text):
            matched = changed = True
            for part in (text[position:match.start()],
                         replacement(match) if callable(replacement) else replacement):
                size += len(part.encode("utf-8"))
                if size > DOCKER_REDACTED_LIMIT:
                    raise Refused("Docker redaction expansion oversized")
                output.write(part)
            position = match.end()
        if matched:
            tail = text[position:]
            if size + len(tail.encode("utf-8")) > DOCKER_REDACTED_LIMIT:
                raise Refused("Docker redaction expansion oversized")
            output.write(tail)
            text = output.getvalue()
        output.close()
    return text, changed


def docker_pages(raw, source, secrets):
    """Bound whole-text redaction, then iterate records/pages, not a dict per line.

    Redact before splitting so known values and arbitrarily long auth headers
    crossing capture/page boundaries cannot leak. No raw text is written to HTTP.
    """
    if len(raw.encode("utf-8")) > DOCKER_LIMIT:
        raise Refused("Docker capture oversized")
    text, changed = docker_redact(raw, secrets)
    del raw
    entries, used = [], 0
    record, start, stamp = -1, 0, None
    pattern = re.compile(r"^\[?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d))", re.M)

    def fragments(lo, hi, timestamp, number):
        for offset in range(lo, hi, PAGE_BYTES // 4):
            yield dict(timestamp=timestamp, file=None, query_id=None, source=source,
                       record=number, continuation=offset > lo,
                       text=text[offset:min(hi, offset + PAGE_BYTES // 4)])

    def records():
        nonlocal record, start, stamp
        for match in pattern.finditer(text):
            if match.start() > start:
                yield from fragments(start, match.start(), stamp, max(record, 0))
                if record < 0:
                    record = 0
            record += 1
            start, stamp = match.start(), parse_timestamp(match[1].replace(",", "."))
        if start < len(text):
            yield from fragments(start, len(text), stamp, max(record, 0))

    for entry in records():
        size = len(json.dumps(entry, ensure_ascii=True).encode())
        if entries and used + size > PAGE_BYTES:
            yield {"text": "".join(e["text"] for e in entries), "records": entries}, changed
            entries, used = [], 0
        entries.append(entry)
        used += size
    if entries:
        yield {"text": "".join(e["text"] for e in entries), "records": entries}, changed


def publish_docker(directory, generation, source, value, secrets, budget):
    names, total, redacted = [], 0, False
    try:
        for payload, changed in docker_pages(value, source, secrets):
            data = json.dumps(payload, ensure_ascii=True).encode()
            total += len(data)
            if (total > DOCKER_OUTPUT_LIMIT or total > budget
                    or len(names) >= DOCKER_MAX_PAGES or len(data) > HTTP_PAGE_LIMIT):
                raise Refused("Docker serialized output oversized")
            name = "%s-%s-%d.json" % (generation, source, len(names))
            write_atomic(directory, name, data)
            names.append(name)
            redacted = redacted or changed
    except Refused:
        for name in names:
            (directory / name).unlink()
        return {"status": "oversized", "pages": [], "reason": "Docker capture or serialized output bound exceeded; no partial success"}, 0
    return {"status": "ok", "pages": names, "empty": not value, "redacted": redacted,
            "retention": "current container json-file 10m x 3, retained within explicit capture bound",
            }, total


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


def install_signal_handlers():
    """Convert SIGTERM into a raised exception so publish cleanup runs, not a raw kill."""
    def handler(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, handler)


@contextlib.contextmanager
def publication_lock(directory):
    private_dir(directory)
    lock_fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Refused("unsafe publication lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _ensure_diagnostics_directory(page):
    private_dir(page)
    directory = page / "diagnostics"
    directory.mkdir(mode=0o700, exist_ok=True)
    private_dir(directory)
    return directory


def _read_manifest(directory):
    try:
        data = read_private(directory / "manifest.json", LIMIT)
    except FileNotFoundError:
        return None
    try:
        manifest = json.loads(data)
    except (ValueError, UnicodeError):
        raise Refused("snapshot manifest malformed") from None
    if not isinstance(manifest, dict):
        raise Refused("snapshot manifest malformed")
    return manifest


def _write_status(directory, status):
    write_atomic(directory, "status.json", json.dumps(status, sort_keys=True).encode())


def _read_status(directory):
    try:
        data = read_private(directory / "status.json", 4096)
    except FileNotFoundError:
        return None
    try:
        status = json.loads(data)
    except (ValueError, UnicodeError):
        raise Refused("snapshot status malformed") from None
    if not isinstance(status, dict):
        raise Refused("snapshot status malformed")
    return status


def _generation_page_id(name):
    match = GENERATION_PAGE.fullmatch(name)
    return match.group(1) if match else None


def _generation_manifest_id(name):
    match = GENERATION_MANIFEST.fullmatch(name)
    return match.group(1) if match else None


def _generation_staging_id(name):
    match = GENERATION_STAGING.fullmatch(name)
    return match.group(1) if match else None


def _owned_regular_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise Refused("unsafe diagnostic artifact; manual recovery required")


def _generation_file_targets(directory, generation):
    return [child for child in directory.iterdir()
            if (_generation_page_id(child.name) == generation
                or _generation_manifest_id(child.name) == generation
                or _generation_staging_id(child.name) == generation)]


def _generation_ids_on_disk(directory):
    ids = set()
    for child in directory.iterdir():
        gen = (_generation_page_id(child.name) or _generation_manifest_id(child.name)
               or _generation_staging_id(child.name))
        if gen:
            ids.add(gen)
    return ids


def _delete_generation_files(directory, generation):
    targets = _generation_file_targets(directory, generation)
    for target in targets:
        _owned_regular_file(target)
    for target in targets:
        target.unlink()


def _generation_manifest(directory, generation, assignment):
    try:
        data = read_private(directory / (generation + "-manifest.json"), LIMIT)
    except FileNotFoundError:
        return None
    except (OSError, Refused):
        raise Refused("snapshot generation manifest unsafe") from None
    try:
        manifest = json.loads(data)
    except (ValueError, UnicodeError):
        raise Refused("snapshot generation manifest malformed") from None
    if (not isinstance(manifest, dict) or manifest.get("generation") != generation
            or manifest.get("assignment") != assignment):
        raise Refused("snapshot generation manifest mismatch")
    return manifest


def _read_generation_staging(directory, generation, assignment):
    try:
        data = read_private(directory / (generation + "-staging.json"), LIMIT)
    except FileNotFoundError:
        return None
    except (OSError, Refused):
        raise Refused("snapshot generation staging marker unsafe") from None
    try:
        marker = json.loads(data)
    except (ValueError, UnicodeError):
        raise Refused("snapshot generation staging marker malformed") from None
    if (not isinstance(marker, dict) or marker.get("generation") != generation
            or marker.get("assignment") != assignment
            or marker.get("provenance") != STAGING_PROVENANCE):
        raise Refused("snapshot generation staging marker mismatch")
    return marker


def _generation_marker(directory, generation, assignment):
    """Trusted proof of ownership for a generation being removed: staging marker first,
    then the immutable generation manifest. UUID/pages alone are never sufficient."""
    staging = _read_generation_staging(directory, generation, assignment)
    if staging is not None:
        return staging
    manifest = _generation_manifest(directory, generation, assignment)
    if manifest is not None:
        return manifest
    raise Refused("ambiguous diagnostic generation; manual recovery required")


def _delete_staging_marker(directory, generation):
    try:
        _owned_regular_file(directory / (generation + "-staging.json"))
    except FileNotFoundError:
        return
    (directory / (generation + "-staging.json")).unlink()


def _parse_deadline(value):
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(dt.timezone.utc)


def _retained_until(directory):
    manifest = _read_manifest(directory)
    if manifest is None:
        return {}
    value = manifest.get("retained_until")
    if not isinstance(value, dict):
        return {}
    deadlines = {}
    for generation, deadline in value.items():
        if not isinstance(generation, str) or not GENERATION_NAME.fullmatch(generation):
            continue
        stamp = _parse_deadline(deadline)
        if stamp is not None:
            deadlines[generation] = stamp
    return deadlines


def _committed_generations(directory):
    manifest = _read_manifest(directory)
    if manifest is None:
        return []
    retained = manifest.get("retained_generations")
    committed = [gen for gen in (retained if isinstance(retained, list) else [])
                 if isinstance(gen, str) and GENERATION_NAME.fullmatch(gen)]
    current = manifest.get("generation")
    if isinstance(current, str) and GENERATION_NAME.fullmatch(current) and current not in committed:
        committed.insert(0, current)
    return committed


def _supersede_retention(directory, now):
    """Retention when publishing a new latest: the superseded generation gets a fresh read
    window from supersede time, and previously retained generations stay only until their own
    stored deadline. Deadlines are persisted in trusted latest metadata.
    """
    manifest = _read_manifest(directory)
    if manifest is None:
        return [], {}
    current = manifest.get("generation")
    if not isinstance(current, str) or not GENERATION_NAME.fullmatch(current):
        return [], {}
    deadlines = _retained_until(directory)
    candidates = [(current, now + dt.timedelta(seconds=READ_WINDOW_SECONDS))]
    for generation in _committed_generations(directory)[1:]:
        deadline = deadlines.get(generation)
        if deadline is not None and deadline > now and generation != current:
            candidates.append((generation, deadline))
    seen, retained = set(), []
    for generation, deadline in candidates:
        if generation in seen:
            continue
        seen.add(generation)
        retained.append((generation, deadline))
    retained = retained[:max(0, MAX_RETAINED_GENERATIONS - 1)]
    return ([generation for generation, _ in retained],
            {generation: deadline.astimezone(dt.timezone.utc).isoformat()
             for generation, deadline in retained})


def _delete_generation_targets(directory, generations, temps, assignment):
    """Validate every candidate before unlinking anything; one ambiguous path fails closed."""
    for generation in generations:
        _generation_marker(directory, generation, assignment)
        for target in _generation_file_targets(directory, generation):
            _owned_regular_file(target)
    for target in temps:
        _owned_regular_file(target)
    for generation in generations:
        for target in _generation_file_targets(directory, generation):
            target.unlink()
    for target in temps:
        target.unlink()


def _cleanup_generations(directory, keep_generations, assignment):
    keep = set(keep_generations)
    remove = [generation for generation in _generation_ids_on_disk(directory)
              if generation not in keep]
    temps = [child for child in directory.iterdir()
             if child.name.startswith(".diagnostics-")]
    _delete_generation_targets(directory, remove, temps, assignment)


def recover_unpublished(directory, assignment):
    """Under collection lock, remove orphaned unpublished generations/temp files left by a hard kill.

    Only owned, verifiable generation artifacts not listed as committed in the latest manifest
    are removed; all manifests/pages of retained snapshots and ambiguous/foreign paths fail
    closed instead of being unlinked. UUID/pages alone are never enough: a generation must
    carry a matching staging marker or immutable generation manifest for its assignment.
    """
    if not directory.exists():
        return
    private_dir(directory)
    keep = set(_committed_generations(directory))
    remove = [generation for generation in _generation_ids_on_disk(directory)
              if generation not in keep]
    temps = [child for child in directory.iterdir()
             if child.name.startswith(".diagnostics-")]
    _delete_generation_targets(directory, remove, temps, assignment)


def _refresh_postponed(directory, now):
    manifest = _read_manifest(directory)
    if manifest is None:
        return False
    committed = _committed_generations(directory)
    current = manifest.get("generation")
    superseded = [gen for gen in committed if gen != current]
    if not superseded or len(committed) < MAX_RETAINED_GENERATIONS:
        return False
    deadlines = _retained_until(directory)
    # Publishing would force deleting a still-readable superseded generation; skip instead.
    return any(deadlines.get(gen) is not None and deadlines.get(gen) > now for gen in superseded)


def publish(page, assignment, sources, secrets, now=None):
    now = dt.datetime.now(dt.timezone.utc) if now is None else dt.datetime.fromisoformat(now.replace("Z", "+00:00"))
    directory = _ensure_diagnostics_directory(page)
    with publication_lock(directory):
        previous, retained_until = _supersede_retention(directory, now)
        generation = uuid.uuid4().hex
        committed = False
        try:
            manifest = {"assignment": assignment, "generation": generation,
                        "collected_at": now.astimezone(dt.timezone.utc).isoformat(),
                        "stale_after_seconds": 120,
                        "retention": ("latest snapshot plus previous generation within %ds read window from supersede; "
                                      "Docker json-file 10m x 3" % READ_WINDOW_SECONDS),
                        "read_window_seconds": READ_WINDOW_SECONDS,
                        "retained_generations": [generation] + previous,
                        "retained_until": retained_until,
                        "max_retained_generations": MAX_RETAINED_GENERATIONS,
                        "retention_bytes": RETENTION_BYTES,
                        "gap": "history before Docker retention, deleted task files, or query TTL may be lost; query flush is asynchronous; no full-history guarantee",
                        "redaction": "known runtime and candidate values, auth headers and URL credentials; arbitrary secrets not guaranteed",
                        "untrusted": True, "sha_attribution": "only activation/build records have exact attempted SHA and attempt id; container logs may span deployments",
                        "generation_serialized_bytes_limit": GENERATION_LIMIT,
                        "time_filtering": "task/query event timestamps UTC; undated included; Docker period not applied (physical line boundaries)",
                        "sources": {}}
            # Trusted private staging marker written before the first page so a hard kill
            # during publication leaves a verifiable unpublished generation. It is outside
            # the Caddy /diagnostics/* allowlist and removed after commit.
            staging = {"assignment": assignment, "generation": generation,
                       "provenance": STAGING_PROVENANCE}
            write_atomic(directory, generation + "-staging.json",
                         json.dumps(staging, sort_keys=True).encode())
            generation_bytes = 0
            for source in (*SERVICES, "airflow-task", "clickhouse-query", "bi-build", "deploy", *UNAVAILABLE):
                value = sources.get(source)
                if callable(value):
                    try:
                        value = value()
                    except Refused as error:
                        value = {"failure": "oversized" if "oversized" in str(error) else "failed"}
                    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
                        value = None
                if source in SERVICES and isinstance(value, str):
                    result, size = publish_docker(directory, generation, source, value, secrets,
                                                  GENERATION_LIMIT - generation_bytes)
                    manifest["sources"][source] = result
                    generation_bytes += size
                    del value
                    continue
                metadata = {}
                if isinstance(value, dict) and "records" in value:
                    metadata = {k: v for k, v in value.items() if k != "records"}
                    metadata = redact_metadata(metadata, secrets)
                    value = value["records"]
                if isinstance(value, (str, list)):
                    if len(json.dumps(value).encode()) > LIMIT * 6:
                        manifest["sources"][source] = {"status": "oversized", "pages": []}
                        continue
                    source_size = (len(value.encode()) if isinstance(value, str) else
                                   sum(len(record["text"].encode()) for record in value))
                    if source_size > LIMIT:
                        manifest["sources"][source] = {"status": "oversized", "pages": []}
                        continue
                    try:
                        records = log_records(value) if isinstance(value, str) else value
                        payloads, redacted = record_pages(records, source, secrets)
                    except Refused:
                        manifest["sources"][source] = {"status": "oversized", "pages": []}
                        continue
                    if len(payloads) > 1024:
                        manifest["sources"][source] = {"status": "oversized", "pages": []}
                        continue
                    pages = []
                    for payload in payloads:
                        name = "%s-%s-%d.json" % (generation, source, len(pages))
                        data = json.dumps(payload, ensure_ascii=True).encode()
                        generation_bytes += len(data)
                        if generation_bytes > GENERATION_LIMIT:
                            raise Refused("generation oversized")
                        write_atomic(directory, name, data)
                        pages.append(name)
                    manifest["sources"][source] = {"status": "ok", "pages": pages,
                        "empty": not records, "redacted": redacted,
                        "excluded": {"scheduler": "file-only parser/scheduler diagnostics not collected; stdout separate",
                                     "dag_processor_manager": "file-only manager diagnostics not collected; stdout separate"}
                                    if source == "airflow-task" else {},
                        "retention": "query_log TTL 7 days, asynchronous flush" if source == "clickhouse-query"
                            else "current task volume; no history after deletion/rotation" if source == "airflow-task"
                            else "Docker json-file 10m x 3"}
                    manifest["sources"][source].update(metadata)
                else:
                    status = (value.get("failure", "failed") if isinstance(value, dict) else
                              "unavailable" if source in UNAVAILABLE else "failed")
                    manifest["sources"][source] = {"status": status,
                        "reason": UNAVAILABLE.get(source, "source read failed/unsafe/rotated, missing capture, or bounded limit exceeded; not an empty log"), "pages": []}
            for source in SERVICES:
                manifest["sources"][source].setdefault("bounds", {
                    "capture_bytes": DOCKER_LIMIT, "redacted_utf8_bytes": DOCKER_REDACTED_LIMIT,
                    "serialized_bytes": DOCKER_OUTPUT_LIMIT, "max_pages": DOCKER_MAX_PAGES,
                    "page_bytes": HTTP_PAGE_LIMIT})
                manifest["sources"][source].setdefault("gap",
                    "rotation is not a hard stdout cap; large records or timestamp/UTF-8 expansion may overflow")
            manifest["summary"] = summary(manifest)
            # Immutable per-generation manifest first, then the latest pointer; a partial
            # generation is never visible through manifest.json until both are complete.
            write_atomic(directory, generation + "-manifest.json", json.dumps(manifest).encode())
            write_atomic(directory, "manifest.json", json.dumps(manifest).encode())
            committed = True
        finally:
            if committed:
                # Marker cleanup after commit is safe; the durable latest/retained pages
                # keep their own immutable generation manifest.
                _delete_staging_marker(directory, generation)
            else:
                # A signal may arrive after the latest pointer is replaced but before the
                # committed flag is set; only roll back when the durable latest does not
                # reference this generation.
                try:
                    durable = _read_manifest(directory)
                except Refused:
                    durable = None
                if durable is None or durable.get("generation") != generation:
                    _delete_generation_files(directory, generation)
        # Keep the new generation plus the still-readable previous ones; expire the rest.
        _cleanup_generations(directory, manifest["retained_generations"], assignment)
        return manifest


def collect(state, assignment, project, run=run_bounded):
    with collection_lock(state):
        return _collect_locked(state, assignment, project, run)


def _collect_locked(state, assignment, project, run):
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
    now = dt.datetime.now(dt.timezone.utc)
    directory = _ensure_diagnostics_directory(page)
    # Recover from a hard kill before any expensive collection; then decide whether a
    # new publication is allowed without silently deleting a still-readable generation.
    with publication_lock(directory):
        recover_unpublished(directory, assignment)
        if _refresh_postponed(directory, now):
            result = dict(_read_manifest(directory) or {})
            result["refresh"] = "postponed"
            result["postponed_reason"] = ("previous snapshot still within its read window; "
                                          "refresh postponed to preserve readable generations and stay within budget")
            _write_status(directory, {"refresh": "postponed",
                                      "generation": result.get("generation"),
                                      "collected_at": result.get("collected_at"),
                                      "summary": summary(result),
                                      "postponed_reason": result["postponed_reason"]})
            return result
    sources = {}
    # Resolve each Docker source only while publishing it, never retain four captures.
    for service in SERVICES:
        sources[service] = lambda service=service: docker_source(project, service, run)
    for source, reader in (("airflow-task", task_source), ("clickhouse-query", query_source)):
        try:
            sources[source] = reader(project, run)
        except Refused as error:
            sources[source] = {"failure": "oversized" if "oversized" in str(error) else "failed"}
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            sources[source] = None
    try:
        from activation_diagnostics import read_sources, Refused as ArtifactRefused
        try:
            sources.update(read_sources(state, assignment))
        except ArtifactRefused as error:
            raise Refused(str(error)) from None
    except Refused as error:
        for source in ("bi-build", "deploy"):
            sources[source] = {"failure": "oversized" if "oversized" in str(error) else "failed"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        sources.update({"bi-build": None, "deploy": None})
    manifest = publish(page, assignment, sources, secrets, now=now.isoformat())
    if isinstance(manifest, dict):
        _write_status(directory, {"refresh": "published",
                                  "generation": manifest.get("generation"),
                                  "collected_at": manifest.get("collected_at"),
                                  "summary": manifest.get("summary")})
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--assignment", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    install_signal_handlers()
    try:
        result = collect(args.state, args.assignment, args.project)
        if result.get("refresh") == "postponed":
            outcome = summary(result)
            print(json.dumps({"status": "refresh_postponed", "current_generation": result.get("generation"),
                              "reason": result.get("postponed_reason"), "summary": outcome,
                              "collected_at": result.get("collected_at")}, sort_keys=True))
            return {"complete": 0, "partial": 2, "source_failures": 3}[outcome["status"]]
        outcome = summary(result)
        print(json.dumps(outcome, sort_keys=True))
        return {"complete": 0, "partial": 2, "source_failures": 3}[outcome["status"]]
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("diagnostic collection refused; no raw diagnostics printed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
