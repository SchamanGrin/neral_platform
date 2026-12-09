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
import stat
import subprocess
import sys
import tempfile
import uuid

LIMIT = 8 * 1024 * 1024
PAGE_BYTES = 64 * 1024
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
            'partial' if any(s != 'ok' for s in statuses.values()) else 'complete',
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
    return run(["docker", "logs", "--timestamps", identity])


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
                    "gap": "history before Docker retention, deleted task files, or query TTL may be lost; query flush is asynchronous; no full-history guarantee",
                    "redaction": "known runtime and candidate values, auth headers and URL credentials; arbitrary secrets not guaranteed",
                    "untrusted": True, "sha_attribution": "only activation/build records have exact attempted SHA and attempt id; container logs may span deployments",
                    "time_filtering": "task/query event timestamps UTC; undated included; Docker period not applied (physical line boundaries)",
                    "sources": {}}
        for source in (*SERVICES, "airflow-task", "clickhouse-query", "bi-build", "deploy", *UNAVAILABLE):
            value = sources.get(source)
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
                    write_atomic(directory, name, json.dumps(payload, ensure_ascii=True).encode())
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
        manifest["summary"] = summary(manifest)
        write_atomic(directory, "manifest.json", json.dumps(manifest).encode())
        # Old cursors fail explicitly after refresh. Never delete unrecognized paths.
        for child in directory.iterdir():
            if re.fullmatch(r"[0-9a-f]{32}-[a-z-]+-\d+\.json", child.name) and not child.name.startswith(generation):
                child.unlink()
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
    collected_at = dt.datetime.now(dt.timezone.utc).isoformat()
    sources = {}
    for service in SERVICES:
        try:
            sources[service] = docker_source(project, service, run)
        except Refused as error:
            sources[service] = {"failure": "oversized" if "oversized" in str(error) else "failed"}
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            sources[service] = None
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
    return publish(page, assignment, sources, secrets, now=collected_at)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--assignment", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        result = collect(args.state, args.assignment, args.project)
        outcome = summary(result)
        print(json.dumps(outcome, sort_keys=True))
        return {"complete": 0, "partial": 2, "source_failures": 3}[outcome["status"]]
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("diagnostic collection refused; no raw diagnostics printed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
