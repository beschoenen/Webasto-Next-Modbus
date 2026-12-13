#!/usr/bin/env python3
"""Dump the REST data of a Webasto Next / Ampure Unite wallbox, with private values hidden.

Read-only: the script logs in once and sends only GET requests. It never
calls /custom-actions or /configuration-updates, so it changes nothing on
the wallbox.

Usage:
    python3 rest_dump.py 192.168.1.50
    python3 rest_dump.py 192.168.1.50 --user admin --out unite-dump.json

The password is asked for on the terminal (or read from WALLBOX_PASSWORD).
It is never written to the output file.

The wallbox uses a self-signed certificate, so the script does not verify
the certificate. Run it only on your own network.

Check the output file before you share it: the redaction covers the known
private fields and patterns (IP and MAC addresses, tokens), but a firmware
can return fields this script does not know.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any

# GET endpoints to read. The Next serves /sections/<name>, the Unite serves
# /configuration-fields/ (the other form returns 404 on each model).
ENDPOINTS = (
    "/configuration-structure",
    "/configuration-fields/",
    "/sections/auth",
    "/sections/backend",
    "/sections/hems",
    "/sections/network",
    "/sections/power",
    "/sections/system",
    "/dashboard-information",
    "/current-errors",
)

# The web interface is single-user and slow; do not hammer it.
REQUEST_PAUSE_S = 1.0
TIMEOUT_S = 30

# Words in field keys, labels or types that mark private data. Names are
# normalized first (camelCase split, lower case), and each word must stand on
# its own, so "tag" does not match "signal-voltage".
SENSITIVE = re.compile(
    r"(?:^|[^a-z])(?:"
    r"pass\w*|pre-shared|psk|secret|token|ssid|serial|mac|ip|subnet|gateway|dns|"
    r"hostname|uri|url|rfid|tag|alias|alais|id-?tag|identity|cert|interfaces|"
    r"e-?mail|user(?:name)?|point-?id|key|pin|address|local-?list|contact\w*"
    r")(?:[^a-z]|$)"
)
# Private patterns inside any string value.
PATTERNS = (
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ipv4>"),
    (re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.IGNORECASE), "<mac>"),
    # Four or more groups, or "::": a clock time such as 12:30:00 stays.
    (
        re.compile(
            r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b|[0-9a-f]{0,4}::[0-9a-f:]*[0-9a-f]",
            re.IGNORECASE,
        ),
        "<ipv6>",
    ),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+"), "<jwt>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
)


def _mask(value: Any) -> str:
    """Describe a hidden value by type and length only."""

    if value is None:
        return "<redacted: empty>"
    if isinstance(value, str):
        return f"<redacted: string, {len(value)} chars>"
    return f"<redacted: {type(value).__name__}>"


def _scrub_text(text: str) -> str:
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _normalize(name: str) -> str:
    """Split camelCase and lower-case: "freeModeRfid" -> "free-mode-rfid"."""

    return re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name).lower()


def _is_sensitive(item: dict[str, Any]) -> bool:
    names = [
        item.get("fieldKey"),
        item.get("key"),
        item.get("fieldLabel"),
        item.get("label"),
        item.get("configurationFieldType"),
    ]
    return any(isinstance(name, str) and SENSITIVE.search(_normalize(name)) for name in names)


def redact(data: Any) -> Any:
    """Return a copy of ``data`` with private values hidden."""

    if isinstance(data, list):
        return [redact(item) for item in data]
    if isinstance(data, dict):
        hide = _is_sensitive(data)
        result: dict[str, Any] = {}
        for key, value in data.items():
            if hide and key == "value":
                result[key] = _mask(value)
            else:
                result[key] = redact(value)
        return result
    if isinstance(data, str):
        return _scrub_text(data)
    return data


class Wallbox:
    """Minimal read-only client for the wallbox web API."""

    def __init__(self, host: str) -> None:
        if host.count(":") > 1 and not host.startswith("["):
            host = f"[{host}]"  # IPv6 literal (one colon is host:port)
        self.base = f"https://{host}/api"
        self.context = ssl.create_default_context()
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE  # self-signed certificate
        self.token: str | None = None

    def _send(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        request.add_header("Accept-Language", "en")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, context=self.context, timeout=TIMEOUT_S) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as err:
            return err.code, None
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, f"<not JSON: {len(raw)} bytes>"

    def login(self, username: str, password: str) -> None:
        status, payload = self._send("POST", "/login", {"username": username, "password": password})
        if status in (401, 403):
            # Stop here: repeated rejected logins can lock the account.
            raise SystemExit(f"Login rejected (HTTP {status}). Check the username and password.")
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not 200 <= status < 300 or not isinstance(token, str):
            raise SystemExit(f"Login failed (HTTP {status}).")
        self.token = token

    def get(self, path: str) -> tuple[int, Any]:
        return self._send("GET", path)


def summarize(path: str, payload: Any) -> list[str]:
    """One line per field: key, type, permission, and the (redacted) value."""

    lines = []
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            if "fieldKey" in item:
                permission_info = item.get("permission")
                if isinstance(permission_info, dict):
                    permission = permission_info.get("permissionLevel", "?")
                elif isinstance(item.get("readOnly"), bool):  # Unite
                    permission = "READ" if item["readOnly"] else "WRITE"
                else:
                    permission = "?"
                kind = item.get("configurationFieldType", "?")
                value = json.dumps(item.get("value"), ensure_ascii=False)[:60]
                lines.append(f"    {item['fieldKey']:<45} {permission:<6} {kind:<40} {value}")
            elif "entries" in item:  # dashboard group
                for entry in item.get("entries") or []:
                    if isinstance(entry, dict):
                        value = json.dumps(entry.get("value"), ensure_ascii=False)[:60]
                        name = f"{item.get('key')}/{entry.get('key')}"
                        lines.append(f"    {name:<45} {value}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("host", help="IP address or hostname of the wallbox")
    parser.add_argument("--user", default="admin", help="web interface user (default: admin)")
    parser.add_argument("--out", default="wallbox-rest-dump.json", help="output file")
    args = parser.parse_args()

    password = os.environ.get("WALLBOX_PASSWORD") or getpass.getpass("Wallbox password: ")
    wallbox = Wallbox(args.host)
    wallbox.login(args.user, password)
    del password

    dump: dict[str, Any] = {}
    for path in ENDPOINTS:
        time.sleep(REQUEST_PAUSE_S)
        status, payload = wallbox.get(path)
        if status == 401:
            print(f"{path}: HTTP 401, the token was rejected. Stopping.", file=sys.stderr)
            break
        dump[path] = {"status": status, "data": redact(payload)}
        count = f", {len(payload)} items" if isinstance(payload, list) else ""
        print(f"{path}: HTTP {status}{count}")
        for line in summarize(path, dump[path]["data"]):
            print(line)

    with open(args.out, "w", encoding="utf-8") as file:
        json.dump(dump, file, indent=2, ensure_ascii=False)
        file.write("\n")
    print(f"\nWrote {args.out}. Check it for private data before you share it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
