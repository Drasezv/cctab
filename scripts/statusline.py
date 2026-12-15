#!/usr/bin/env python3
"""statusline wrapper: saves rate limits, chains to the old statusline"""
import json
import math
import os
import subprocess
import sys
import tempfile
import time

os.umask(0o077)
DATA = os.path.expanduser("~/.cctab")
CACHE = os.path.join(DATA, "limits.json")


def saved_config():
    """statusline gets no plugin env, read config.json"""
    try:
        with open(os.path.join(DATA, "config.json")) as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


INNER = (os.environ.get("CLAUDE_PLUGIN_OPTION_STATUSLINE_COMMAND", "").strip()
         or saved_config().get("statusline_command", ""))
INNER = INNER.strip() if isinstance(INNER, str) else ""


def number(value):
    """Accept finite nonnegative numbers, including numeric strings."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def current_limits(payload, now):
    """Normalize independently optional windows from the status line payload."""
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        return {}
    result = {}
    for window in ("five_hour", "seven_day", "spend_limit"):
        block = limits.get(window)
        if not isinstance(block, dict):
            continue
        pct = number(block.get("used_percentage"))
        reset = number(block.get("resets_at"))
        if block.get("resets_at") is not None and reset is None:
            continue
        if pct is None or (reset is not None and reset <= now):
            continue
        if window != "spend_limit" and pct > 100:
            continue
        clean = {"used_percentage": pct, "resets_at": reset}
        if window == "spend_limit":
            for key in ("used_usd", "limit_usd"):
                value = number(block.get(key))
                if value is not None:
                    clean[key] = value
            if block.get("period") in ("daily", "weekly", "monthly"):
                clean["period"] = block["period"]
        result[window] = clean
    return result


def store(payload):
    if not isinstance(payload, dict):
        return
    now = time.time()
    # Write even an empty snapshot so old limits cannot survive a reset.
    keep = {"captured_at": now, **current_limits(payload, now)}
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="limits-", suffix=".tmp", dir=DATA)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(keep, f, allow_nan=False)
        os.replace(tmp, CACHE)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


# без этого пользователь потеряет свой statusline
def chain(raw):
    """pass payload to the previous statusline"""
    if not INNER:
        return
    try:
        r = subprocess.run(INNER, shell=True, input=raw, text=True,
                           capture_output=True, timeout=10, check=False)
        sys.stdout.write(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return


def own_line(payload):
    """what to show when the user had no statusline of their own"""
    bits = []
    model = payload.get("model") if isinstance(payload, dict) else None
    name = model.get("display_name") if isinstance(model, dict) else None
    if isinstance(name, str) and name.strip():
        bits.append(name.strip())
    limits = current_limits(payload, time.time())
    for window, label in (("five_hour", "5h"), ("seven_day", "week"),
                          ("spend_limit", "spend")):
        block = limits.get(window)
        if block is None:
            continue
        if window == "spend_limit" and "used_usd" in block and "limit_usd" in block:
            bits.append(f"{label} ${block['used_usd']:g}/${block['limit_usd']:g}")
        else:
            bits.append(f"{label} {block['used_percentage']:.0f}%")
    return "  ".join(bits)


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        chain(raw)
        return
    try:
        store(payload)
    except OSError:
        pass
    if INNER:
        chain(raw)
        return
    # an empty status bar would look like cctab broke it
    line = own_line(payload)
    if line:
        sys.stdout.write(line)


if __name__ == "__main__":
    main()
