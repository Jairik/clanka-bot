#!/usr/bin/env bash
# Compose-compatible `.env` reading shared by the deployment shell scripts.
#
# Docker Compose parses `.env` with godotenv-style rules, not shell rules. The
# scripts used to grow their own slightly different grep/cut parsers, which
# disagreed on quoted values, inline comments and variable references. This
# library is the single parser they share.
#
#   dotenv_value FILE KEY
#
# Print the file's assignment for KEY, resolved the way Compose resolves it:
#   - an optional `export ` prefix and whitespace around `=`
#   - single-quoted values are literal, double-quoted values process escapes
#   - an unquoted `#` after whitespace starts an inline comment
#   - `$$` is a literal `$` and is never re-interpolated
#   - ${VAR}, ${VAR:-default}, ${VAR-default} and $VAR interpolate against the
#     process environment first and then keys defined earlier in the file; an
#     exported variable wins over an earlier assignment, exactly as it does in
#     `docker compose config`
#   - the last assignment wins; a missing key prints nothing
#
# The function returns the value written in FILE. Compose also lets a variable
# already present in the process environment win over the file for the key
# itself, so callers that need Compose's final value must prefer the process
# environment (the deploy scripts do: ${KEY:-$(dotenv_value ...)}).
#
# Values are only written to stdout for the caller; nothing is echoed.
dotenv_value() {
	local file=$1 key=$2
	[[ -f "$file" ]] || return 0
	command -v python3 >/dev/null 2>&1 || {
		printf 'dotenv: python3 is required to read %s\n' "$file" >&2
		return 1
	}
	python3 -I - "$file" "$key" <<'PY'
import os
import re
import sys

path, target = sys.argv[1], sys.argv[2]
key_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
name_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def unquoted(raw):
    # Compose treats `#` as a comment only at the start or after whitespace.
    out = []
    for idx, ch in enumerate(raw):
        if ch == "#" and (idx == 0 or raw[idx - 1].isspace()):
            break
        out.append(ch)
    return "".join(out).strip()


def double_quoted(raw):
    out = []
    i = 1
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt == "$":
                # Keep the escape for interpolate(), which unescapes it.
                out.append("\\$")
            else:
                out.append(
                    {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}.get(
                        nxt, nxt
                    )
                )
            i += 2
            continue
        if ch == '"':
            break
        out.append(ch)
        i += 1
    return "".join(out)


def single_quoted(raw):
    out = []
    i = 1
    while i < len(raw):
        if raw[i] == "'":
            break
        out.append(raw[i])
        i += 1
    return "".join(out)


def interpolate(value, lookup):
    out = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value) and value[i + 1] == "$":
            out.append("$")
            i += 2
            continue
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(value):
            out.append(ch)
            i += 1
            continue
        # Compose's `$$` escape is a literal `$`; the following text (for
        # example the DEF in "abc$$DEF") is not interpolated again.
        if value[i + 1] == "$":
            out.append("$")
            i += 2
            continue
        if value[i + 1] == "{":
            end = value.find("}", i + 2)
            if end < 0:
                out.append(value[i:])
                break
            expr = value[i + 2 : end]
            match = re.match(
                r"^([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)(.*))?$", expr, re.S
            )
            if match:
                name, op, default = match.group(1), match.group(2), match.group(3)
                current = lookup(name)
                if op == ":-":
                    out.append(current if current else (default or ""))
                elif op == "-":
                    out.append(current if current is not None else (default or ""))
                else:
                    out.append(current or "")
            else:
                out.append(value[i : end + 1])
            i = end + 1
            continue
        match = name_re.match(value, i + 1)
        if match:
            out.append(lookup(match.group(0)) or "")
            i = match.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


values = {}


def lookup(key):
    # Compose interpolates against the process environment first: an exported
    # variable wins over an earlier assignment in the file. Only when it is
    # unset does an earlier file assignment fill in.
    if key in os.environ:
        return os.environ[key]
    return values.get(key)


def has_closing_double_quote(raw):
    i = 1
    while i < len(raw):
        if raw[i] == "\\" and i + 1 < len(raw):
            i += 2
            continue
        if raw[i] == '"':
            return True
        i += 1
    return False


def has_closing_single_quote(raw):
    return "'" in raw[1:]


result = ""
with open(path, "r", encoding="utf-8", errors="replace") as handle:
    raw_lines = [line.rstrip("\r\n") for line in handle]

idx = 0
while idx < len(raw_lines):
    line = raw_lines[idx]
    idx += 1
    match = key_re.match(line)
    if not match:
        continue
    name, rest = match.group(1), match.group(2)
    stripped = rest.lstrip()
    if stripped.startswith("'"):
        while not has_closing_single_quote(stripped) and idx < len(raw_lines):
            stripped += "\n" + raw_lines[idx]
            idx += 1
        value = single_quoted(stripped)
    elif stripped.startswith('"'):
        while not has_closing_double_quote(stripped) and idx < len(raw_lines):
            stripped += "\n" + raw_lines[idx]
            idx += 1
        value = interpolate(double_quoted(stripped), lookup)
    else:
        value = interpolate(unquoted(stripped), lookup)
    values[name] = value
    if name == target:
        result = value

sys.stdout.write(result)
PY
}
