#!/usr/bin/env python3
"""Explicit credential bootstrap. The env format is KEY=<JSON string>, never shell code."""
import argparse
import base64
import getpass
import http.client
import ipaddress
import json
import os
import re
from pathlib import Path
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import warnings

ROOT = Path(__file__).resolve().parent
REMOTE_FIELDS = frozenset(("CLICKHOUSE_CANDIDATE_PASSWORD", "AIRFLOW_USERNAME", "AIRFLOW_PASSWORD",
                           "GITEA_USERNAME", "GITEA_PASSWORD", "GITEA_REPOSITORY_URL"))
LOCAL_FIELDS = REMOTE_FIELDS | {"PAGE_PASSWORD", "CLICKHOUSE_URL"}
LIMIT = 16384


class Refused(Exception):
    """Only a fixed failure category crosses the CLI boundary, never response/exception text."""

    def __init__(self, message, category="validation"):
        super().__init__(message)
        self.category = category


def origin(value):
    try:
        p = urllib.parse.urlsplit(value)
        if (p.scheme != "https" or not p.hostname or p.port == 0 or p.username is not None or p.password is not None
                or p.path not in ("", "/") or "?" in value or "#" in value
                or any(c.isspace() or ord(c) < 33 for c in value) or "\\" in value):
            raise ValueError()
    except (ValueError, TypeError):
        raise Refused("Expected an HTTPS origin without credentials, path, query or fragment")
    try:
        ipaddress.ip_address(p.hostname)
    except ValueError:
        if (len(p.hostname) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in p.hostname.split("."))):
            raise Refused("Invalid HTTPS hostname")
    return value.rstrip("/")


def validate(values, fields):
    if not isinstance(values, dict) or set(values) != set(fields):
        raise Refused("Invalid credential fields")
    for value in values.values():
        if (not isinstance(value, str) or not value or len(value) > 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise Refused("Invalid credential value")
    return values


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused("Credential redirect refused", "redirect")


def unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise Refused("Duplicate credential field")
        values[key] = value
    return values


def fetch(entry, password, ca=None):
    token = base64.b64encode(("candidate:" + password).encode()).decode()
    request = urllib.request.Request(entry + "/candidate-credentials.json",
                                     headers={"Authorization": "Basic " + token,
                                              "Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca)))
        with opener.open(request, timeout=30) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise Refused("Unexpected credential response", "response")
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise Refused("Credential response too large", "response")
        return validate(json.loads(raw, object_pairs_hook=unique_object), REMOTE_FIELDS)
    except urllib.error.HTTPError as error:
        raise Refused("Credential HTTP failure", "auth-or-expired" if error.code in (401, 403)
                      else "http") from None
    except (OSError, ValueError, UnicodeError, RecursionError, http.client.HTTPException):
        raise Refused("Credential network/TLS or format failure", "network-tls-or-format") from None


def read_env(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.getuid() or info.st_nlink != 1):
                raise Refused("Env must be an owned regular 0600 file, not a link")
            text = handle.read(LIMIT + 1)
        if len(text) > LIMIT:
            raise Refused("Env too large")
        values = {}
        for line in text.splitlines():
            key, value = line.split("=", 1)
            if key in values:
                raise ValueError()
            values[key] = json.loads(value)
        return validate(values, LOCAL_FIELDS)
    except (OSError, ValueError, UnicodeError):
        raise Refused("Cannot safely read env (bootstrap JSON-string format required)") from None


def write_env(path, values, replace=False):
    validate(values, LOCAL_FIELDS)
    exists = os.path.lexists(path)
    if exists:
        read_env(path)
        if not replace:
            raise Refused("Env already exists; use --replace explicitly to replace all values", "existing-env")
    serialized = "".join(key + "=" + json.dumps(value, ensure_ascii=True) + "\n"
                         for key, value in sorted(values.items()))
    if len(serialized.encode("utf-8")) > LIMIT:
        raise Refused("Env too large")
    fd, temporary = tempfile.mkstemp(prefix=".env.bootstrap-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if exists:
            os.replace(temporary, path)
        else:
            # Hard link gives atomic no-clobber publication even if another bootstrap wins.
            os.link(temporary, path)
    except OSError:
        raise Refused("Cannot publish env safely") from None
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry-url", help="explicit HTTPS origin (legacy repositories)")
    parser.add_argument("--ca", help="trusted CA PEM for a test/self-signed endpoint")
    parser.add_argument("--replace", action="store_true", help="explicitly replace existing env")
    parser.add_argument("--run", nargs=argparse.REMAINDER, help="run a local command with env, no shell")
    args = parser.parse_args(argv)
    try:
        path = ROOT / ".env"
        if args.run is not None:
            if not args.run:
                raise Refused("--run requires a command")
            return subprocess.run(args.run, env=dict(os.environ, **read_env(path))).returncode
        if os.path.lexists(path):
            read_env(path)
            if not args.replace:
                raise Refused("Env already exists; use --replace explicitly", "existing-env")
        context = json.loads((ROOT / "assignment-context.json").read_text())
        if not isinstance(context, dict) or set(context) != {"entry_url", "credentials_url"}:
            raise Refused("Invalid assignment context")
        entry = origin(args.entry_url or context.get("entry_url", ""))
        if not args.entry_url and context.get("credentials_url") != entry + "/candidate-credentials.json":
            raise Refused("Invalid assignment context")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Assignment page password: ")
        values = fetch(entry, password, args.ca)
        values.update(PAGE_PASSWORD=password, CLICKHOUSE_URL=entry + "/clickhouse/")
        write_env(path, values, args.replace)
        print("Created private .env (0600); credentials not printed")
        return 0
    except Refused as error:
        category = error.category if error.category in {
            "validation", "redirect", "response", "auth-or-expired", "http",
            "network-tls-or-format", "existing-env"} else "validation"
        print("Bootstrap failed [%s]; no secrets printed" % category, file=sys.stderr)
        return 2
    except (OSError, ValueError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("Bootstrap failed: check URL, auth/expiry, CA, response and private env file; no secrets printed",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
