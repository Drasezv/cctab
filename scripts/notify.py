#!/usr/bin/env python3
"""cctab: Telegram notifications for Claude Code hooks."""
import glob
import hashlib
import html
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone

if os.environ.get("CC_TG_NOTIFY_CHILD"):
    sys.exit(0)

os.umask(0o077)
HOME = os.path.expanduser("~")
# one place for every process: hooks get CLAUDE_PLUGIN_DATA, but the
# statusline and anything Claude runs do not, so they would never meet
DATA = os.path.join(HOME, ".cctab")
STATE_FILE = os.path.join(DATA, "state.json")
STATE_LOCK = os.path.join(DATA, "state.lock")
LOG_FILE = os.path.join(DATA, "cctab.log")
LIMITS_CACHE = os.path.join(DATA, "limits.json")
# wherever the installer chose to put it: PATH first, then the usual homes
CLAUDE_BIN = shutil.which("claude") or next(
    (p for p in (os.path.join(HOME, ".local/bin/claude"),
                 os.path.join(HOME, ".claude/local/claude"),
                 "/opt/homebrew/bin/claude",
                 "/usr/local/bin/claude") if os.path.exists(p)), "")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


def saved_config():
    try:
        with open(os.path.join(DATA, "config.json")) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def option(name, fallback=""):
    """plugin option, else config.json"""
    live = os.environ.get(f"CLAUDE_PLUGIN_OPTION_{name.upper()}", "").strip()
    if live:
        return live
    saved = saved_config().get(name, "")
    if isinstance(saved, bool):
        saved = "true" if saved else ""
    return str(saved).strip() or fallback


def flag(name):
    return option(name).lower() in ("1", "true", "yes", "on")


BOT_TOKEN = option("bot_token")
CHAT_ID = option("chat_id")
USE_API = flag("use_usage_api")
NAME_TASKS = flag("name_tasks")

try:
    MIN_SECONDS = int(option("min_seconds", "1800"))
except ValueError:
    MIN_SECONDS = 1800

LIMITS_TTL = 3600
API_TTL = 180
NOTIFY_COOLDOWN = 60
ERROR_WINDOW = 8     # how far back a failure may sit and still count

TELEGRAM_API = "https://api.telegram.org/bot"

# Standard USD/MTok, https://platform.claude.com/docs/en/about-claude/pricing
# Unknown versions never inherit the previous model's rates.
PRICES = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-mythos-5-2": (8.0, 40.0),
    "claude-mythos-5": (10.0, 50.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-mythos-5-1": (10.0, 50.0),
    "claude-fable-5": (10.0, 50.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-opus-4-1": (15.0, 75.0),
    "claude-opus-4": (15.0, 75.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-3-7-sonnet": (3.0, 15.0),
    "claude-3-5-haiku": (0.8, 4.0),
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-3-opus": (15.0, 75.0),
    "claude-3-haiku": (0.25, 1.25),
}

# Cache hits cost 0.1x input everywhere except these.
READ_MULT = {
    "claude-fable-5-2": 0.025,
    "claude-mythos-5-2": 0.025,
    "claude-fable-5-1": 0.025,
    "claude-mythos-5-1": 0.025,
    "claude-opus-5-5": 0.05,
    "claude-sonnet-5-5": 0.05,
}

# haiku 5.5 charges 5x on a prompt over this many tokens, everything else is flat
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5.0)}
DEFAULT_READ_MULT = 0.1

TITLE_PROMPT = (
    "Below is how a working session began. Name the thing being worked on. "
    "It is a label for a phone notification.\n"
    "2-5 words, no quotes, no trailing period, and skip filler words like "
    "'task', 'setup' or 'building'. Reply with the label only.\n\n"
)


def private_sender(message):
    """Bot API private chats share their numeric ID with the sender."""
    chat = message.get("chat") or {}
    who = str((message.get("from") or {}).get("id") or "")
    if chat.get("type", "private") == "private" and who.isdecimal() and who == str(chat.get("id")):
        return who
    return ""


def pairing_match(message):
    sender = private_sender(message)
    if not sender:
        return False
    cfg = saved_config()
    if cfg.get("owner_id"):
        return sender == str(cfg["owner_id"])
    nonce = cfg.get("pair_nonce")
    try:
        until = float(cfg.get("pair_until", 0))
    except (TypeError, ValueError):
        return False
    return bool(nonce and math.isfinite(until) and time.time() < until
                and (message.get("text") or "").strip() == f"/start {nonce}")


def chat_id():
    """Only the shared poller can complete a pending pairing."""
    known = CHAT_ID or state().get("chat_id")
    if not known and BOT_TOKEN:
        poll()
        known = state().get("chat_id")
    return known or ""


TELEGRAM_MAX = 4000      # the hard limit is 4096; leave room for the ellipsis


def clamp(text):
    """telegram limit is 4096"""
    text = str(text)
    return text if len(text) <= TELEGRAM_MAX else text[:TELEGRAM_MAX] + "…"


def send(text):
    """returns True if telegram accepted it"""
    token, chat = BOT_TOKEN, chat_id()
    if not token or not chat:
        return False
    fields = {"chat_id": chat, "disable_web_page_preview": "true"}
    if len(text) > TELEGRAM_MAX:
        # Never cut through an HTML tag or an entity.
        fields["text"] = clamp(html.unescape(re.sub(r"<[^>]*>", "", text)))
    else:
        fields.update(text=text, parse_mode="HTML")
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(f"{TELEGRAM_API}{token}/sendMessage", data=body)
    try:
        answer = json.loads(urllib.request.urlopen(req, timeout=10).read())
        if not isinstance(answer, dict) or answer.get("ok") is not True:
            log("Telegram did not accept the notification")
            return False
        log(f"sent, id={answer.get('result', {}).get('message_id')}")
        return True
    except Exception as err:
        log(f"send failed: {type(err).__name__} {getattr(err, 'code', '')}")
        return False


def log(line):
    line = redact(str(line).replace(BOT_TOKEN, "[redacted]") if BOT_TOKEN else line)
    stamp = datetime.now().strftime("%d.%m %H:%M:%S")
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"{stamp}  {line}\n")
    except OSError:
        pass


@contextmanager
def file_lock(path, blocking=True):
    """Lock a stable file, never the state inode replaced by a writer."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except OSError:
            if blocking:
                raise
            yield False
            return
        yield True  # closing the file releases the lock, including on exceptions


def state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("state must be an object")
        return data
    except FileNotFoundError:
        # Keep ignoring the old backlog until a fresh offset has been saved.
        return {"offset": -1} if os.path.exists(STATE_FILE + ".bad") else {}
    except (OSError, ValueError):
        try:
            os.replace(STATE_FILE, STATE_FILE + ".bad")
            log("state file was unreadable, moved aside")
        except OSError:
            pass
        return {"offset": -1}


@contextmanager
def edit_state():
    """Serialize the whole read-modify-write, without holding a lock during I/O to Telegram."""
    with file_lock(STATE_LOCK):
        st = state()
        yield st
        save_state(st)


def stash(key, value):
    with edit_state() as st:
        st[key] = value


def save_state(s):
    """Atomically publish a snapshot. Mutations must use edit_state()."""
    directory = os.path.dirname(STATE_FILE)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, STATE_FILE)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


SECRET_RE = re.compile(
    r"(?i)("
    r"sk-[A-Za-z0-9_-]{16,}"                       # OpenAI-shaped keys
    r"|gh[pousr]_[A-Za-z0-9]{20,}"                 # GitHub tokens
    r"|xox[baprs]-[\w-]{10,}"                      # Slack
    r"|AKIA[0-9A-Z]{16}"                           # AWS access key id
    r"|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{6,}"       # JWT
    r"|\d{8,10}:AA[\w-]{30,}"                      # Telegram bot token
    r"|\bbearer\s+[A-Za-z0-9._~+/-]+=*"
    r"|(?:password|passwd|token|secret|api[_-]?key|bearer)\s*[=:]\s*\S+"
    r"|://[^/\s:@]+:[^@\s]+@"                      # user:pass in a URL
    r"|\bsshpass\s+-p\s*\S+"
    r"|\bmysql\w*\s[^\n]*?\s-p\S+"
    r"|\b(?:docker|helm|npm|gh)\s+login[^\n]*?(?:-p|--password|--password-stdin)[=\s]+\S+"
    r"|\bPrivateKey\s*=\s*\S+"
    r"|\b(?:vless|vmess|trojan|ss)://\S+"
    r"|\baws_secret_access_key\s*[=:\s]\s*\S+"
    r")")


def redact(text):
    """strip keys/tokens before anything goes to telegram"""
    return SECRET_RE.sub("[redacted]", str(text))


def esc(s):
    s = redact(s)
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def num(n):
    return f"{int(n):,}".replace(",", " ")


def dur(sec, short=False):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}{t('u_s')}" if short else f"{sec} {t('u_sec')}"
    if sec < 3600:
        if short:
            return f"{sec // 60}{t('u_m')} {sec % 60}{t('u_s')}"
        return f"{sec // 60} {t('u_min')} {sec % 60} {t('u_sec')}"
    if sec < 48 * 3600:
        if short:
            return f"{sec // 3600}{t('u_h')} {(sec % 3600) // 60}{t('u_m')}"
        return f"{sec // 3600} {t('u_hr')} {(sec % 3600) // 60} {t('u_min')}"
    if short:
        return f"{sec // 86400}{t('u_d')} {(sec % 86400) // 3600}{t('u_h')}"
    return f"{sec // 86400} {t('u_day')} {(sec % 86400) // 3600} {t('u_hr')}"


def bar(pct, width=10):
    try:
        pct = float(pct or 0)
    except (TypeError, ValueError):
        pct = 0
    pct = max(0, min(100, pct))
    filled = round(pct / 100 * width)
    return "▰" * filled + "▱" * (width - filled)


def parse_time(value):
    """iso or epoch -> aware datetime; ValueError if it is neither"""
    if value is None or value == "":
        raise ValueError("empty")
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    got = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def left(when):
    """time left until reset"""
    try:
        target = parse_time(when)
    except (ValueError, TypeError, OSError, OverflowError):
        return "?"
    sec = (target - datetime.now(timezone.utc)).total_seconds()
    return dur(sec, short=True) if sec > 0 else t("any_moment")


def model_name(model_id):
    m = (model_id or "").replace("claude-", "").replace("-", " ")
    return m.title() if m else "unknown model"


def plain_name(model_id):
    """Strip known provider decorations and dated snapshot suffixes only."""
    name = model_id.strip() if isinstance(model_id, str) else ""
    name = re.sub(r"^(?:(?:us|eu|apac|global)\.)?anthropic\.", "", name)
    name = re.sub(r"-v[0-9]+:[0-9]+$", "", name)
    return re.sub(r"[-@][0-9]{8}$", "", name)


def price_for(model_id):
    return PRICES.get(plain_name(model_id))


def subagent_paths(path):
    """subagents write their own transcripts next to the session"""
    if not path.endswith(".jsonl"):
        return []
    directory = os.path.join(os.path.realpath(path)[:-6], "subagents")
    paths = glob.glob(os.path.join(glob.escape(directory), "*.jsonl"))
    return sorted({os.path.realpath(p) for p in paths if os.path.dirname(os.path.realpath(p)) == directory})


def parse(path):
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict) and isinstance(row.get("message", {}), dict):
                            rows.append(row)
                    except json.JSONDecodeError:
                        pass
    except OSError:
        pass
    return rows


def user_text(row):
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text") or "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    return ""


def last_request(rows):
    """text of the last human message; timestamp of the last text message of any kind"""
    text, since = "", None
    for row in reversed(rows):
        if row.get("type") != "user" or row.get("isSidechain") or row.get("isApiErrorMessage"):
            continue
        body = user_text(row).strip()
        if not body:
            continue                      # tool results have no text
        if since is None:
            since = row.get("timestamp")  # a task-notification counts here
        if not body.startswith("<"):
            text = body
            break
    return text, since


def title_context(rows):
    asks = []
    for row in rows:
        if row.get("type") != "user" or row.get("isSidechain") or row.get("isApiErrorMessage"):
            continue
        text = user_text(row).strip()
        if text and not text.startswith("<"):
            asks.append(text)
    asks = [a for a in asks if len(a) > 25]
    if not asks:
        return ""
    return "\n\n".join(asks[:2])[:1400]


def error_text(rows):
    """text of the last api error"""
    for row in reversed(rows[-ERROR_WINDOW:]):
        if not row.get("isApiErrorMessage"):
            continue
        found = user_text(row).strip()
        if found:
            return found
    return ""


TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def normalize_usage(usage):
    """Keep aggregate counts even when a contradictory split prevents pricing."""
    def count(source, key):
        value = source.get(key, 0)
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError(key)
        return value

    if not isinstance(usage, dict) or not (any(k in usage for k in TOKEN_KEYS) or usage.get("cache_creation")):
        raise ValueError("missing token counters")
    split = usage.get("cache_creation")
    if split is None:
        split = {}
    if not isinstance(split, dict):
        raise ValueError("cache_creation")
    counts = {key: count(usage, key) for key in TOKEN_KEYS}
    hour = count(split, "ephemeral_1h_input_tokens")
    five = count(split, "ephemeral_5m_input_tokens")
    if "cache_creation_input_tokens" not in usage:
        counts["cache_creation_input_tokens"] = hour + five
    total = counts["cache_creation_input_tokens"]
    if hour + five > total or ("ephemeral_5m_input_tokens" in split and hour + five != total):
        return counts, None
    return counts, hour


def request_rows(rows, seen=None):
    """One cumulative snapshot per request. Keep the original turn boundary."""
    requests = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("type") != "assistant":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict) or not msg["usage"]:
            continue
        model = msg.get("model")
        if not isinstance(model, str):
            model = ""
        if model.startswith("<"):
            continue
        key = next(((field, value) for field, value in (
            ("request", row.get("requestId")), ("message", msg.get("id")), ("row", row.get("uuid"))
        ) if isinstance(value, str) and value), None)
        if key is None:
            key = object()  # unrelated anonymous rows cannot safely be merged
        if seen is not None and key in seen:
            continue
        stamp = row.get("timestamp")
        # A streamed update can omit unchanged buckets. Explicit corrections,
        # including a decrease, take precedence over the earlier snapshot.
        usage = {k: msg["usage"][k] for k in (*TOKEN_KEYS, "cache_creation") if k in msg["usage"]}
        if key in requests:
            first, previous, old = requests[key]
            stamp, model = first or stamp, model or previous
            if "cache_creation" in usage and "cache_creation_input_tokens" not in usage:
                old.pop("cache_creation_input_tokens", None)
            usage = {**old, **usage}
        requests[key] = (stamp, model, usage)
    if seen is not None:
        seen.update(requests)
    return requests.values()


def as_time(value):
    try:
        return parse_time(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def summarize(rows, since=None, seen=None):
    """Shared by the Stop hook and /spend. Never label a partial price as a total."""
    start = as_time(since)
    result = {"turn": {}, "turn_cost": None, "model": "", "first": None, "last": None}
    total = 0.0
    complete = True
    for stamp, model, usage in request_rows(rows, seen):
        when = as_time(stamp)
        if start and (not when or when < start):
            continue
        if when:
            for field, pick in (("first", min), ("last", max)):
                result[field] = pick(result[field] or when, when)
        if model:
            result["model"] = model
        try:
            counts, hour = normalize_usage(usage)
        except ValueError:
            complete = False
            continue
        for key in TOKEN_KEYS:
            result["turn"][key] = result["turn"].get(key, 0) + counts[key]
        amount = token_price(counts, hour, model)
        if amount is None:
            complete = False
        else:
            total += amount
    if complete and result["turn"]:
        result["turn_cost"] = total
    return result


def tally(rows, since, children=()):
    from itertools import chain
    result = summarize(chain(rows, children), since)
    start = as_time(since)
    # Keep the parent model label even when a child finishes on another model.
    for row in reversed(rows):
        msg = row.get("message") or {}
        model = msg.get("model") if isinstance(msg, dict) else None
        if row.get("type") == "assistant" and isinstance(model, str) and model and not model.startswith("<"):
            result["model"] = model
            break
    result["error"] = False
    for row in rows[-ERROR_WINDOW:]:
        when = as_time(row.get("timestamp"))
        if row.get("isApiErrorMessage") and (not start or (when and when >= start)):
            result["error"] = True
            break
    return result


def prompt_size(t):
    """everything the request sent, which is what the tiered price is read off"""
    return (t.get("input_tokens", 0) + t.get("cache_creation_input_tokens", 0)
            + t.get("cache_read_input_tokens", 0))


def cost(t, model_id):
    try:
        counts, hour = normalize_usage(t)
    except ValueError:
        return None
    return token_price(counts, hour, model_id)


def token_price(t, hour, model_id):
    name = plain_name(model_id)
    rates = PRICES.get(name)
    if rates is None or hour is None:
        return None
    pin, pout = rates
    if name in LONG_PROMPT:
        limit, factor = LONG_PROMPT[name]
        if prompt_size(t) > limit:
            pin, pout = pin * factor, pout * factor
    five = t["cache_creation_input_tokens"] - hour
    return (t["input_tokens"] * pin
            + five * pin * 1.25
            + hour * pin * 2
            + t["cache_read_input_tokens"] * pin * READ_MULT.get(name, DEFAULT_READ_MULT)
            + t["output_tokens"] * pout) / 1_000_000


def billable(t):
    """everything except cache reads"""
    return (t.get("input_tokens", 0) + t.get("cache_creation_input_tokens", 0)
            + t.get("output_tokens", 0))


def nonnegative(value):
    return type(value) in (float, int) and 0 <= value < 1e20 and math.isfinite(value)


def read_windows(source, pct_keys):
    out = {}
    if not isinstance(source, dict):
        return out
    for window, use, reset in (("five_hour", "sessionUsage", "sessionResetAt"),
                               ("seven_day", "weeklyUsage", "weeklyResetAt"),
                               ("spend_limit", "gatewayUsage", "gatewayResetAt")):
        block = source.get(window)
        if not isinstance(block, dict):
            continue
        when = block.get("resets_at")
        if when is not None:
            end = as_time(when)
            if not end or end <= datetime.now(timezone.utc):
                continue
        for key in pct_keys:
            if nonnegative(block.get(key)) and (window == "spend_limit" or block[key] <= 100):
                out[use] = block[key]
                out[reset] = when
                if window == "spend_limit" and all(nonnegative(block.get(k))
                                                  for k in ("used_usd", "limit_usd")):
                    out["gatewayUSD"] = (block["used_usd"], block["limit_usd"])
                break
    return out


def cached_limits():
    """Limits saved by statusline.py. A reset can precede cache expiry."""
    try:
        with open(LIMITS_CACHE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not nonnegative(data.get("captured_at")):
        return {}
    if not 0 <= time.time() - data["captured_at"] <= LIMITS_TTL:
        return {}
    return read_windows(data, ("used_percentage",))


def token_from(blob):
    for holder in (blob.get("claudeAiOauth"), blob.get("oauth"), blob):
        if isinstance(holder, dict):
            tok = holder.get("accessToken") or holder.get("access_token")
            if tok:
                return tok
    return ""


def oauth_token():
    """oauth token: keychain, else credentials file"""
    try:
        with open(os.path.join(HOME, ".claude/.credentials.json")) as f:
            found = token_from(json.load(f))
        if found:
            return found
    except Exception:
        pass
    if sys.platform != "darwin":
        return ""
    try:
        r = subprocess.run(["security", "find-generic-password",
                            "-s", "Claude Code-credentials", "-w"],
                           capture_output=True, text=True, timeout=10, check=True)
        return token_from(json.loads(r.stdout.strip()))
    except Exception:
        return ""


def api_limits():
    """usage endpoint, undocumented, opt-in"""
    st = state()
    hit = st.get("usage_api") or {}
    if (isinstance(hit, dict) and nonnegative(hit.get("at"))
            and 0 <= time.time() - hit["at"] < API_TTL and isinstance(hit.get("windows"), dict)):
        return read_windows(hit["windows"], ("utilization", "used_percentage"))
    token = oauth_token()
    if not token:
        return {}
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": f"claude-code/{cli_version()}",
    })
    try:
        body = json.loads(urllib.request.urlopen(req, timeout=10).read())
    except Exception as err:
        log(f"usage api failed: {err}")
        return {}
    out = read_windows(body, ("utilization", "used_percentage"))
    if out:
        windows = {k: {field: v for field, v in body[k].items()
                       if field in ("utilization", "used_percentage", "resets_at", "used_usd", "limit_usd")
                       and (nonnegative(v) or (field == "resets_at" and isinstance(v, str)))}
                   for k in ("five_hour", "seven_day", "spend_limit") if isinstance(body.get(k), dict)}
        stash("usage_api", {"at": time.time(), "windows": windows})
    return out


def cli_version():
    st = state()
    if st.get("cli_version"):
        return st["cli_version"]
    ver = "0.0.0"
    if os.path.exists(CLAUDE_BIN):
        try:
            r = subprocess.run([CLAUDE_BIN, "--version"], capture_output=True, check=True,
                               text=True, timeout=15)
            found = re.search(r"\d+\.\d+\.\d+", r.stdout)
            if found:
                ver = found.group(0)
        except Exception:
            pass
    stash("cli_version", ver)
    return ver


def limits(_transcript_path=None):
    """statusline cache, then api if enabled"""
    out = cached_limits()
    if out:
        return out
    if USE_API:
        return api_limits()
    return {}


def tab_name(path):
    """tab name from ai-title records, last one wins"""
    found = ""
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return ""
    with handle as f:
        for line in f:
            if '"aiTitle"' not in line:
                continue
            hit = TITLE_RE.search(line)
            if hit:
                try:
                    found = json.loads('"' + hit.group(1) + '"')
                except ValueError:
                    found = hit.group(1)
    return found


def title_for(text, session_id):
    """task name via haiku, cached per session"""
    if not text:
        return "untitled"
    text = redact(text)
    key = session_id or hashlib.sha1(text[:2000].encode()).hexdigest()[:12]
    st = state()
    cache = st.get("titles", {})
    if key in cache:
        return cache[key]

    title = ""
    if NAME_TASKS and os.path.exists(CLAUDE_BIN):
        # no tools and no plugin env for the child: the prompt holds untrusted text
        child = {k: v for k, v in os.environ.items()
                 if not k.startswith("CLAUDE_PLUGIN_OPTION_")}
        child["CC_TG_NOTIFY_CHILD"] = "1"
        try:
            r = subprocess.run(
                [CLAUDE_BIN, "-p", TITLE_PROMPT + text[:1500],
                 "--model", "haiku", "--disable-slash-commands",
                 "--permission-mode", "plan", "--allowed-tools", ""],
                capture_output=True, text=True, timeout=60, check=True, env=child, cwd=HOME)
            title = r.stdout.strip().strip('"').split("\n")[0][:60]
        except Exception:
            title = ""
    if not title:
        flat = re.sub(r"\s+", " ", text).strip()
        title = flat[:55]
        if len(flat) > 55:
            space = title.rfind(" ")
            title = (title[:space] if space > 20 else title).rstrip(" ,.:;-") + "..."

    with edit_state() as st:
        cache = st.get("titles", {})
        cache[key] = title
        st["titles"] = dict(list(cache.items())[-40:])
    return title


def window_lines(lim):
    lines = []
    for key, label, reset in (("sessionUsage", "five_hours", "sessionResetAt"),
                              ("weeklyUsage", "week", "weeklyResetAt")):
        pct = lim.get(key)
        if not nonnegative(pct) or pct > 100:
            continue
        line = f"<b>{t(label)}</b> {bar(pct)} {pct:g}%"
        if lim.get(reset):
            line += f" · {t('resets_in')} {left(lim[reset])}"
        lines.append(line)
    return lines


def metrics_block(turn, lim, spent_usd):
    amount = t("unknown_price") if spent_usd is None else "API ≈ " + money(spent_usd, precise=True)
    spent = [f"<b>{t('tokens')}:</b> {num(billable(turn)) if turn else '—'} · {amount}"]
    if turn.get("cache_read_input_tokens"):
        spent.append(f"{t('reads')}: {num(turn['cache_read_input_tokens'])}")
    rows = ["<blockquote>" + "\n".join(spent) + "</blockquote>", ""]
    windows = window_lines(lim)
    rows.extend(windows)
    if "gatewayUsage" in lim:
        line = f"<b>Gateway</b> {lim['gatewayUsage']:g}%"
        if "gatewayUSD" in lim:
            used, cap = lim["gatewayUSD"]
            line += f" · ≈ ${used:.2f} / ${cap:.2f}"
        rows.append(line)
    elif not windows:
        rows.append(f"<i>{t('no_limits')}</i>")
    return "\n".join(rows)


TOOL_EN = {
    "Bash": "run a command",
    "Edit": "change a file",
    "Write": "create a file",
    "Read": "read a file",
    "WebFetch": "open a link",
    "WebSearch": "search the web",
    "Artifact": "publish a page",
    "Agent": "start a subagent",
    "Workflow": "start a workflow",
}


def pending_tool(rows):
    """pending tool and its input"""
    for row in reversed(rows):
        if row.get("type") != "assistant":
            continue
        content = (row.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_use":
                continue
            inp = b.get("input") or {}
            detail = (inp.get("command") or inp.get("file_path")
                      or inp.get("url") or inp.get("query") or inp.get("description") or "")
            first = str(detail).strip().split("\n")[0]
            return b.get("name", ""), first[:90] + ("..." if len(first) > 90 else "")
    return "", ""


def pending_question(rows):
    """last unanswered AskUserQuestion"""
    answered = set()
    for row in rows:
        content = (row.get("message") or {}).get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    answered.add(b.get("tool_use_id"))
    for row in reversed(rows):
        if row.get("type") != "assistant":
            continue
        content = (row.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_use":
                continue
            if b.get("id") in answered:
                continue
            if b.get("name") == "AskUserQuestion":
                qs = (b.get("input") or {}).get("questions") or []
                if qs:
                    q = qs[0]
                    return q.get("question", ""), (q.get("options") or [])[:4]
            if b.get("name") == "ExitPlanMode":
                return "A plan is ready and waiting on your go-ahead", []
    return "", []


STRINGS = {
    "en": {
        "done": "TASK DONE", "failed": "TASK FAILED",
        "tokens": "Tokens", "reads": "Cache reads", "unknown_price": "API estimate unavailable",
        "estimate": "API estimate",
        "subtotal": "Known tabs only: {amount} · {n} unpriced",
        "five_hours": "5 hours", "week": "Week",
        "resets_in": "resets in", "ran_for": "ran for",
        "no_limits": "rate limits unavailable",
        "wants_answer": "WANTS YOUR ANSWER",
        "needs_permission": "NEEDS PERMISSION",
        "waiting": "WAITING ON YOU",
        "go_terminal": "GO TO THE TERMINAL",
        "stopped_alone": "Claude stopped and cannot go on alone.",
        "wants_to": "Wants to",
        "allow": "Allow", "deny": "Deny",
        "allowed_here": "Allowed from here.",
        "denied_here": "Denied from here.",
        "no_answer": "No answer — it went to the terminal instead.",
        "limit_reached": "LIMIT REACHED",
        "window_5h": "5-hour window", "window_week": "weekly limit",
        "connected": "Connected",
        "greet_body": ("The usual reason people bin a notifier is that it fires at "
                       "everything. This one stays quiet until a task has run for "
                       "half an hour."),
        "greet_note": "Failures always come through, whatever the threshold.",
        "greet_hint": "/settings to change · /spend for API estimates",
        "tab_time": "Time", "tab_messages": "Messages", "tab_spend": "Spend",
        "settings": "Settings",
        "defaults_line": "Running on defaults: quiet below {q}, {n} message types on.",
        "custom_line": "Quiet below {q}, {on} of {n} messages on.",
        "pick_tab": "Pick a tab to make it yours.",
        "quiet_below": "Quiet below {q}",
        "time_note": ("Shorter tasks pass in silence. Failures always come through, "
                      "whatever the threshold."),
        "custom": "Custom", "refresh": "Refresh",
        "send_minutes": "send me a number of minutes",
        "counting": "counting…", "saved": "saved", "on": "on", "off": "off",
        "col_tab": "Tab", "col_cost": "Cost", "col_tokens": "Tokens",
        "quieter": "quieter", "tabs_total": "{n} tabs, {sum}, {days} days",
        "nothing_yet": "Nothing recorded yet.",
        "ev_done": "a long task reached the end",
        "ev_failed": "it stopped on an error",
        "ev_question": "Claude is waiting on your answer",
        "ev_permission": "it wants to run something",
        "ev_approve": "answer permission asks from here",
        "ev_limits": "your window is running out",
        "step_all": "everything", "step_5m": "5 min", "step_30m": "30 min",
        "step_1h": "1 hour", "step_2h": "2 hours",
        "b_all": "all", "b_5m": "5m", "b_30m": "30m", "b_1h": "1h", "b_2h": "2h",
        "u_s": "s", "u_m": "m", "u_h": "h", "u_d": "d",
        "u_sec": "sec", "u_min": "min", "u_hr": "hr", "u_day": "days",
        "any_moment": "any moment",
        "e_done": "done", "e_failed": "failed", "e_question": "questions",
        "e_permission": "permissions", "e_approve": "approvals", "e_limits": "limits",
    },
    "ru": {
        "done": "ЗАДАЧА ГОТОВА", "failed": "ЗАДАЧА УПАЛА",
        "tokens": "Токенов", "reads": "Чтение кеша", "unknown_price": "Нет оценки API",
        "estimate": "Оценка API",
        "subtotal": "Только вкладки с оценкой: {amount} · без цены: {n}",
        "five_hours": "5 часов", "week": "Неделя",
        "resets_in": "сбросится через", "ran_for": "работал",
        "no_limits": "лимиты недоступны",
        "wants_answer": "ЖДЁТ ТВОЕГО ОТВЕТА",
        "needs_permission": "НУЖНО РАЗРЕШЕНИЕ",
        "waiting": "ЖДЁТ ТЕБЯ",
        "go_terminal": "ИДИ К ТЕРМИНАЛУ",
        "stopped_alone": "Claude остановился и дальше сам не пойдёт.",
        "wants_to": "Хочет",
        "allow": "Разрешить", "deny": "Отказать",
        "allowed_here": "Разрешено отсюда.",
        "denied_here": "Отказано отсюда.",
        "no_answer": "Ответа не было — ушло в терминал.",
        "limit_reached": "ЛИМИТ ИСЧЕРПАН",
        "window_5h": "пятичасовое окно", "window_week": "недельный лимит",
        "connected": "Подключено",
        "greet_body": ("Обычно такие боты сносят за то, что они дёргают по любому "
                       "поводу. Этот молчит, пока задача не проработает полчаса."),
        "greet_note": "Упавшие приходят всегда, какой бы порог ни стоял.",
        "greet_hint": "/settings — настройки · /spend — расход",
        "tab_time": "Время", "tab_messages": "Сообщения", "tab_spend": "Расход",
        "settings": "Настройки",
        "defaults_line": "Настройки по умолчанию: тихо до {q}, включено {n} типов сообщений.",
        "custom_line": "Тихо до {q}, включено {on} из {n}.",
        "pick_tab": "Выбери вкладку, чтобы поменять под себя.",
        "quiet_below": "Тихо до {q}",
        "time_note": ("Задачи короче проходят молча. Упавшие приходят всегда, "
                      "какой бы порог ни стоял."),
        "custom": "Своё", "refresh": "Обновить",
        "send_minutes": "пришли число минут",
        "counting": "считаю…", "saved": "готово", "on": "шлю", "off": "молчу",
        "col_tab": "Вкладка", "col_cost": "Цена", "col_tokens": "Токены",
        "quieter": "тише", "tabs_total": "{n} вкладок, {sum}, {days} дней",
        "nothing_yet": "Пока ничего не записано.",
        "ev_done": "долгая задача дошла до конца",
        "ev_failed": "оборвалась на ошибке",
        "ev_question": "Claude ждёт твоего ответа",
        "ev_permission": "хочет что-то запустить",
        "ev_approve": "отвечать на запросы разрешений отсюда",
        "ev_limits": "окно лимита кончается",
        "step_all": "всё", "step_5m": "5 мин", "step_30m": "30 мин",
        "step_1h": "1 час", "step_2h": "2 часа",
        "b_all": "всё", "b_5m": "5м", "b_30m": "30м", "b_1h": "1ч", "b_2h": "2ч",
        "u_s": "с", "u_m": "м", "u_h": "ч", "u_d": "д",
        "u_sec": "сек", "u_min": "мин", "u_hr": "ч", "u_day": "дн",
        "any_moment": "вот-вот",
        "e_done": "готово", "e_failed": "упала", "e_question": "вопросы",
        "e_permission": "разрешения", "e_approve": "подтверждения", "e_limits": "лимиты",
    },
}


def lang():
    """chosen lang, else telegram lang, else en"""
    saved = state().get("lang")
    if saved in STRINGS:
        return saved
    guess = (state().get("tg_lang") or "").split("-")[0].lower()
    return guess if guess in STRINGS else "en"


def t(key, **kw):
    table = STRINGS.get(lang(), STRINGS["en"])
    text = table.get(key) or STRINGS["en"].get(key, key)
    return text.format(**kw) if kw else text


PROJECTS_ROOT = os.path.join(HOME, ".claude", "projects")
SPEND_CACHE = os.path.join(DATA, "spend.json")
SPEND_TTL = 300
SPEND_ROWS = 6


def money(amount, precise=False):
    if amount is None:
        return "—"
    if 0 < amount < 0.01:
        return f"${amount:.2g}"
    return f"${amount:.0f}" if amount >= 10 and not precise else f"${amount:.2f}"


def short_tokens(n):
    n = int(n)
    for cut, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= cut:
            scaled = n / cut
            return f"{scaled:.1f}{suffix}" if scaled < 100 else f"{scaled:.0f}{suffix}"
    return str(n)


TITLE_RE = re.compile(r'"aiTitle":\s*"((?:[^"\\]|\\.)*)"')


def transcript_usage(paths, title=None):
    """Stream usage only. Transcript text never enters the spend cache."""
    for path in paths:
        try:
            handle = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle as f:
            for line in f:
                if title is not None and path == paths[0] and '"aiTitle"' in line:
                    found = TITLE_RE.search(line)
                    if found:
                        try:
                            title["name"] = json.loads('"' + found.group(1) + '"')
                        except ValueError:
                            pass
                if '"usage"' in line:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue


def scan_session(path, seen=None):
    title = {}
    result = summarize(transcript_usage([path] + subagent_paths(path), title), seen=seen)
    if not result["turn"]:
        return None
    return {"name": redact(title.get("name") or "untitled"), "tokens": billable(result["turn"]),
            "reads": result["turn"]["cache_read_input_tokens"], "cost": result["turn_cost"],
            "first": result["first"].isoformat() if result["first"] else None,
            "last": result["last"].isoformat() if result["last"] else None}


def scan_all():
    """all sessions, cached 5 min"""
    try:
        with open(SPEND_CACHE) as f:
            blob = json.load(f)
        if blob.get("schema") == 3 and 0 <= time.time() - blob.get("at", 0) < SPEND_TTL:
            return blob["rows"], blob["first"]
    except Exception:
        pass
    rows, first, seen = [], None, set()
    paths = glob.glob(os.path.join(PROJECTS_ROOT, "*", "*.jsonl"))
    root = os.path.realpath(PROJECTS_ROOT)
    for path in sorted({os.path.realpath(p) for p in paths}):
        if os.path.commonpath((root, path)) != root:
            continue
        got = scan_session(path, seen)
        if not got:
            continue
        rows.append(got)
        if got["first"] and (first is None or got["first"] < first):
            first = got["first"]
    rows.sort(key=lambda r: (r["cost"] is not None, r["cost"] or 0), reverse=True)
    try:
        os.makedirs(DATA, mode=0o700, exist_ok=True)
        tmp = f"{SPEND_CACHE}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"schema": 3, "at": time.time(), "rows": rows, "first": first}, f)
        os.replace(tmp, SPEND_CACHE)   # a reader must never see half a file
    except OSError:
        pass
    return rows, first


def days_since(iso):
    try:
        began = parse_time(iso)
    except (ValueError, TypeError):
        return 1
    return max(1, int((datetime.now(timezone.utc) - began).total_seconds() // 86400))


def total_cost(rows):
    return None if any(r["cost"] is None for r in rows) else sum(r["cost"] for r in rows)


def spend_text():
    rows, first = scan_all()
    if not rows:
        return head(t("tab_spend")) + f"<i>{t('nothing_yet')}</i>"
    total = total_cost(rows)
    lines = [f"{t('col_tab'):<17}{t('col_cost'):>6}{t('col_tokens'):>7}"]
    for r in rows[:SPEND_ROWS]:
        name = redact(r["name"])
        name = (name[:16] + "…") if len(name) > 17 else name
        lines.append(f"{name:<17}{money(r['cost']):>6}{short_tokens(r['tokens']):>7}")
    rest = rows[SPEND_ROWS:]
    if rest:
        lines.append(f"{'+ ' + str(len(rest)) + ' ' + t('quieter'):<17}"
                     f"{money(total_cost(rest)):>6}"
                     f"{short_tokens(sum(r['tokens'] for r in rest)):>7}")
    tail = t("tabs_total", n=len(rows), sum=money(total), days=days_since(first))
    tail += " · " + (t("estimate") if total is not None else t("unknown_price"))
    if total is None:
        known = [r for r in rows if r["cost"] is not None]
        if known:
            tail += "\n" + t("subtotal", amount=money(total_cost(known), precise=True), n=len(rows) - len(known))
    reads = sum(r.get("reads", 0) for r in rows)
    if reads:
        tail += f"\n{t('reads')}: {num(reads)}"
    return (head(t("tab_spend")) + "<pre>" + esc("\n".join(lines)) + "</pre>\n"
            + esc(tail))


MENU_STEPS = (("b_all", "step_all", 0), ("b_5m", "step_5m", 300),
              ("b_30m", "step_30m", 1800), ("b_1h", "step_1h", 3600),
              ("b_2h", "step_2h", 7200))

EVENTS = (("done", "e_done", "ev_done"),
          ("failed", "e_failed", "ev_failed"),
          ("question", "e_question", "ev_question"),
          ("permission", "e_permission", "ev_permission"),
          ("approve", "e_approve", "ev_approve"),
          ("limits", "e_limits", "ev_limits"))

APPROVE_WAIT = 60        # how long an approval button stays worth pressing
APPROVE_POLL = 2


# approvals are off by default: the hook blocks the session while waiting
EVENT_DEFAULTS = {"approve": False}


def prefs():
    """prefs from state, defaults from config"""
    saved = state().get("prefs") or {}
    out = {"min_seconds": saved.get("min_seconds", MIN_SECONDS)}
    events = saved.get("events") or {}
    out["events"] = {key: events.get(key, EVENT_DEFAULTS.get(key, True))
                     for key, _, _ in EVENTS}
    return out


def wants(kind):
    return prefs()["events"].get(kind, True)


def quiet_label(secs):
    for _, key, value in MENU_STEPS:
        if value == secs:
            return t(key)
    if secs and secs % 60 == 0:      # a custom value is always whole minutes
        return f"{secs // 60} {t('u_min')}"
    return dur(secs)


TABS = (("time", "tab_time"), ("events", "tab_messages"), ("spend", "tab_spend"))


def view():
    return state().get("view", "home")


def tab_row():
    here = view()
    return [{"text": ("\u2039 " + t(name) + " \u203a") if key == here else t(name),
             "callback_data": f"v:{key}"}
            for key, name in TABS]


def keyboard():
    """keyboard for the current view"""
    here = view()
    rows = [tab_row()]
    now = prefs()
    if here == "time":
        rows.append([{"text": ("\u2022 " if now["min_seconds"] == value else "") + t(short),
                      "callback_data": f"q:{value}"}
                     for short, _, value in MENU_STEPS])
        rows.append([{"text": t("custom"), "callback_data": "q:custom"}])
    elif here == "events":
        marks = [{"text": ("\u2713 " if now["events"].get(key, True) else "\u2717 ") + t(short),
                  "callback_data": f"e:{key}"}
                 for key, short, _ in EVENTS]
        for i in range(0, len(marks), 2):
            rows.append(marks[i:i + 2])
    elif here == "spend":
        rows.append([{"text": t("refresh"), "callback_data": "v:spend!"}])
    else:
        # language switch only on the home screen
        rows.append([{"text": ("‹ " + name.upper() + " ›") if name == lang()
                      else name.upper(), "callback_data": f"l:{name}"}
                     for name in STRINGS])
    return {"inline_keyboard": rows}


def head(tab):
    return f"<b>{tab}</b>\n\n"


def home_text():
    now = prefs()
    on = sum(1 for key, _, _ in EVENTS if now["events"].get(key, True))
    default = (now["min_seconds"] == MIN_SECONDS and all(
        now["events"][key] == EVENT_DEFAULTS.get(key, True) for key, _, _ in EVENTS))
    quiet = esc(quiet_label(now["min_seconds"]))
    state_line = (t("defaults_line", q=quiet, n=on) if default
                  else t("custom_line", q=quiet, on=on, n=len(EVENTS)))
    return (head(t("settings")) + state_line
            + f"\n\n<blockquote>{t('pick_tab')}</blockquote>")


def time_text():
    now = prefs()
    return (head(t("tab_time"))
            + f"<b>{t('quiet_below', q=esc(quiet_label(now['min_seconds'])))}</b>\n\n"
            + f"<blockquote>{t('time_note')}</blockquote>")


def events_text():
    legend = "\n".join(f"{t(short).capitalize()} \u2014 {t(note)}"
                       for _, short, note in EVENTS)
    return head(t("tab_messages")) + "<blockquote>" + esc(legend) + "</blockquote>"


def menu_text():
    here = view()
    if here == "time":
        return time_text()
    if here == "events":
        return events_text()
    if here == "spend":
        return spend_text()
    return home_text()


def api(method, payload):
    if not BOT_TOKEN:
        return {}
    body = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
         for k, v in payload.items()}).encode()
    req = urllib.request.Request(f"{TELEGRAM_API}{BOT_TOKEN}/{method}", data=body)
    try:
        result = json.loads(urllib.request.urlopen(req, timeout=10).read())
        return result if isinstance(result, dict) and result.get("ok") is True else {}
    except Exception as err:
        log(f"{method} failed: {err}")
        return {}


def greet():
    """first message after pairing"""
    send("\n".join([
        f"<b>{t('connected')}</b>",
        "",
        t("greet_body"),
        "",
        f"<blockquote>{t('greet_note')}</blockquote>",
        t("greet_hint"),
    ]))


def show_menu(edit_id=None):
    chat = chat_id()
    if not chat:
        return
    payload = {"chat_id": chat, "text": menu_text(), "parse_mode": "HTML",
               "reply_markup": keyboard()}
    if edit_id:
        payload["message_id"] = edit_id
        api("editMessageText", payload)
    else:
        answer = api("sendMessage", payload)
        mid = (answer.get("result") or {}).get("message_id")
        if mid:
            stash("menu_id", mid)


def apply_choice(data):
    """handle one button press"""
    with edit_state() as st:
        return change_pref(st, data)


def change_pref(st, data):
    saved = st.get("prefs") or {}
    if data.startswith("l:"):
        want = data[2:]
        if want in STRINGS:
            st["lang"] = want
        return ""
    if data.startswith("v:"):
        want = data[2:]
        if want.rstrip("!") not in {k for k, _ in TABS} | {"home"}:
            return ""
        refreshing = want.endswith("!")
        if refreshing:                  # rescan, but stay where we are
            want = want.rstrip("!")
            try:
                os.remove(SPEND_CACHE)
            except OSError:
                pass
        # tapping the open tab again folds it away, back to the home text
        st["view"] = want if refreshing else ("home" if want == st.get("view") else want)
        st.pop("awaiting", None)
        return t("counting") if want == "spend" else ""
    if data == "q:custom":
        st["awaiting"] = "minutes"
        return t("send_minutes")
    if data.startswith("q:"):
        try:
            secs = int(data[2:])
        except ValueError:
            return ""
        if secs < 0:
            return ""
        saved["min_seconds"] = secs
        st["prefs"] = saved
        st.pop("awaiting", None)
        return t("saved")
    if data.startswith("e:"):
        key = data[2:]
        if key not in {k for k, _, _ in EVENTS}:
            return ""
        events = saved.get("events") or {}
        # flip from the shown value; approve defaults to off
        events[key] = not events.get(key, EVENT_DEFAULTS.get(key, True))
        saved["events"] = events
        st["prefs"] = saved
        return t("on") if events[key] else t("off")
    return ""


def poll():
    """One reader per bot data directory, including permission requests."""
    if BOT_TOKEN:
        with file_lock(POLL_MUTEX, blocking=False) as acquired:
            if acquired:
                poll_once()


def poll_once(approval=None):
    """Called under POLL_MUTEX. A decision is valid for this live waiter only."""
    offset = state().get("offset", 0)
    try:
        raw = urllib.request.urlopen(
            f"{TELEGRAM_API}{BOT_TOKEN}/getUpdates?timeout=0&offset={offset}", timeout=10).read()
        body = json.loads(raw)
    except Exception as err:
        log(f"getUpdates failed: {err}")
        return ""
    if not isinstance(body, dict) or not body.get("ok") or not isinstance(body.get("result"), list):
        log("getUpdates refused")
        return ""
    touched = False
    picked = ""
    for update in body["result"]:
        if not isinstance(update, dict):
            continue
        uid = update.get("update_id")
        if type(uid) is int and uid < offset:
            continue
        if type(uid) is int:
            offset = uid + 1
        try:
            tap = update.get("callback_query") or {}
            data = tap.get("data") or ""
            if data.startswith("p:"):
                if not from_owner(tap):
                    continue
                note = t("no_answer")
                if approval and not picked:
                    tag, mid, deadline = approval
                    if ((tap.get("message") or {}).get("message_id") == mid
                            and time.monotonic() < deadline
                            and data in (f"p:allow:{tag}", f"p:deny:{tag}")):
                        picked = data.split(":")[1]
                        note = picked
                api("answerCallbackQuery", {"callback_query_id": tap.get("id"), "text": note})
            elif handle_update(update):
                touched = True
        except Exception as err:
            log(f"bad update skipped: {err}")
    if offset != state().get("offset", 0):
        stash("offset", offset)
    if touched:
        show_menu(state().get("menu_id"))
    return picked


def handle_update(update):
    tap = update.get("callback_query")
    if tap:
        if not from_owner(tap):
            return
        data = tap.get("data", "")
        if data.startswith("p:"):
            return  # never persist decisions for a future waiter
        note = apply_choice(data)
        api("answerCallbackQuery", {"callback_query_id": tap.get("id"), "text": note})
        return True
    message = update.get("message") or {}
    text = (message.get("text") or "").strip().lower()
    chat = private_sender(message)
    owner = str(CHAT_ID or state().get("chat_id") or "")
    if not chat or (owner and chat != owner):
        return
    if not owner:
        if not pairing_match(message):
            return
        with edit_state() as st2:
            st2["chat_id"] = str(chat)
            st2["tg_lang"] = ((message.get("from") or {}).get("language_code") or "")
        log(f"chat captured: {chat}")
        greet()
        show_menu()
    elif state().get("awaiting") == "minutes" and re.fullmatch(r"[0-9]{1,5}m?", text.strip()):
        with edit_state() as st2:
            saved2 = st2.get("prefs") or {}
            saved2["min_seconds"] = int(text.strip().rstrip("m")) * 60
            st2["prefs"] = saved2
            st2["view"] = "time"
            st2.pop("awaiting", None)
        show_menu(st2.get("menu_id"))
    elif state().get("awaiting") == "minutes" and text and not text.startswith("/"):
        with edit_state() as st2:
            st2.pop("awaiting", None)
    elif text.split(" ")[0] in ("/settings", "/start", "settings", "/spend", "spend"):
        stash("view", "spend" if text.lstrip("/") == "spend" else "home")
        show_menu()


def on_stop(data):
    poll()
    path = data.get("transcript_path", "")
    rows = parse(path)
    _, since = last_request(rows)
    start = as_time(since)
    elapsed = max(0.0, (datetime.now(timezone.utc) - start).total_seconds()) if start else 0
    failed = any(r.get("isApiErrorMessage") and (
        not start or (as_time(r.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)) >= start
    ) for r in rows[-ERROR_WINDOW:])

    # Limits matter even for short stops.
    lim = limits()
    if wants("limits"):
        limit_alerts(lim)

    threshold = prefs()["min_seconds"]
    if failed:
        if not wants("failed"):
            return
    elif elapsed < threshold or not wants("done"):
        return
    # Without a turn boundary the session-wide total is not the task cost.
    tal = (tally(rows, since, transcript_usage(subagent_paths(path))) if start else
           {"turn": {}, "turn_cost": None, "model": "", "error": failed})
    ctx = title_context(rows)
    head = ("🔴 " + t("failed")) if tal["error"] else ("🟢 " + t("done"))
    name = tab_name(path) or title_for(ctx, data.get("session_id"))
    # failed run: show the error, not the last answer
    last = summary(error_text(rows) if tal["error"] else "") \
        or summary(data.get("last_assistant_message") or "")

    msg = [
        f"<b>{head}</b>",
        f"<i>{esc(name)}</i>",
        "",
        metrics_block(tal["turn"], lim, tal["turn_cost"]),
        "",
        f"<i>{esc(model_name(tal['model']))} \u00b7 {t('ran_for')} {dur(elapsed)}</i>",
    ]
    if last:
        msg += ["", f"<blockquote expandable>{esc(last)}</blockquote>"]
    session = data.get("session_id") or path
    identity = f"stop\0{session}\0{since}\0{failed}" if session and since else None
    send_once(identity, "\n".join(msg))


def summary(text, max_lines=10, max_chars=700):
    """up to 10 lines / 700 chars, cut at a sentence"""
    lines = [re.sub(r"[ \t]+", " ", ln).strip()
             for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    out, total = [], 0
    for ln in lines[:max_lines]:
        if total + len(ln) > max_chars:
            room = max_chars - total
            if room > 80:
                cut = ln[:room]
                dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
                out.append(cut[:dot + 1] if dot > 40 else cut.rstrip() + "...")
            break
        out.append(ln)
        total += len(ln)
    return "\n".join(out)


def on_notification(data):
    poll()
    path = data.get("transcript_path", "")
    rows = parse(path)
    ctx = title_context(rows)
    question, opts = pending_question(rows)
    raw = (data.get("message") or "").strip()

    if question:
        if not wants("question"):
            return
        head = f"🟠 <b>{t('wants_answer')}</b>"
        body = f"<blockquote>{esc(question[:600])}</blockquote>"
        if opts:
            # one option per line
            picks = []
            for i, o in enumerate(opts, 1):
                block = f"<b>{i}. {esc((o.get('label') or '')[:120])}</b>"
                note = (o.get("description") or "").strip()
                if note:
                    block += f"\n<i>{esc(note[:90])}</i>"
                picks.append(block)
            # blank line between options
            body += "\n" + "\n\n".join(picks)
        # Permission hooks cannot pick an option in a question.
        body += f"\n\n<b>{t('go_terminal')}</b>"
    elif data.get("notification_type") == "permission_prompt" or "permission" in raw.lower():
        if not wants("permission"):
            return
        head = f"🟡 <b>{t('needs_permission')}</b>"
        tool, detail = pending_tool(rows)
        what = TOOL_EN.get(tool, f"call {tool}" if tool else "do something")
        body = f"{t('wants_to')} <b>{esc(what)}</b>"
        if detail:
            body += f"\n<blockquote>{esc(detail)}</blockquote>"
    else:
        head = f"🟠 <b>{t('waiting')}</b>"
        body = f"{t('stopped_alone')}\n\n<b>{t('go_terminal')}</b>"

    name = tab_name(path) or title_for(ctx, data.get("session_id"))
    session = data.get("session_id") or path
    send_once(f"{session}\0{head}\0{body}", "\n".join([head, f"<i>{esc(name)}</i>", "", body]))


def send_once(identity, text):
    """Deduplicate only accepted messages, scoped to one session and event."""
    if not identity:
        return send(text)
    key = hashlib.sha256(identity.encode()).hexdigest()
    with file_lock(os.path.join(DATA, "notice.lock")):
        now = time.time()
        recent = {k: v for k, v in state().get("notice_times", {}).items()
                  if nonnegative(v) and 0 <= now - v < NOTIFY_COOLDOWN}
        if key in recent:
            return
        if send(text):
            recent[key] = time.time()
            stash("notice_times", dict(list(recent.items())[-128:]))


def limit_alerts(lim):
    """Serialize check + send + mark without holding the state lock."""
    if lim:
        with file_lock(os.path.join(DATA, "limits.lock")):
            send_limit_alerts(lim)


def send_limit_alerts(lim):
    st = state()
    fired = st.get("limit_alerts", {})
    spent = []
    marks = {}
    for key, label, reset_key in (("sessionUsage", t("window_5h"), "sessionResetAt"),
                                  ("weeklyUsage", t("window_week"), "weeklyResetAt")):
        try:
            pct = float(lim.get(key))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pct) or not 0 <= pct <= 100:
            continue
        if pct < 100:
            if key in fired and not fired[key].get("reset"):
                with edit_state() as fresh:
                    fresh.get("limit_alerts", {}).pop(key, None)
            continue
        reset = lim.get(reset_key) or ""
        if fired.get(key, {}).get("reset") == reset:
            continue                      # already said so for this window
        marks[key] = {"reset": reset}
        spent.append(label)
    if not spent:
        return

    labels = " · ".join(spent)
    rows = [f"🔴 <b>{t('limit_reached')}</b>", f"<i>{labels}</i>", "", *window_lines(lim)]
    if not send("\n".join(rows)):
        return
    with edit_state() as st:
        st.setdefault("limit_alerts", {}).update(marks)


POLL_MUTEX = os.path.join(DATA, "poll.mutex")


def from_owner(tap):
    """only taps from our chat count"""
    owner = str(CHAT_ID or state().get("chat_id") or "")
    return bool(owner) and owner == private_sender({
        "from": tap.get("from"), "chat": (tap.get("message") or {}).get("chat")
    })


def verdict(behavior, message=""):
    """hook answer; decision is an object with behavior"""
    if behavior not in ("allow", "deny"):
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest"}}
    block = {"behavior": behavior}
    if message:
        block["message"] = message
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                   "decision": block}}


def ask_and_wait(text, tag):
    """send allow/deny buttons and wait"""
    chat = chat_id()
    if not str(chat or "").isdecimal():
        return ""
    # A busy poller means the new request stays in the terminal. It cannot
    # steal a previous request's buttons, consume its answer, or extend its TTL.
    with file_lock(POLL_MUTEX, blocking=False) as acquired:
        if not acquired or len(text) > TELEGRAM_MAX - 100:
            return ""
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                   "reply_markup": {"inline_keyboard": [[
                       {"text": t("allow"), "callback_data": f"p:allow:{tag}"},
                       {"text": t("deny"), "callback_data": f"p:deny:{tag}"}]]}}
        answer = api("sendMessage", payload)
        mid = (answer.get("result") or {}).get("message_id")
        if not mid:
            return ""
        deadline = time.monotonic() + APPROVE_WAIT
        picked = ""
        try:
            while time.monotonic() < deadline:
                picked = poll_once((tag, mid, deadline))
                if picked:
                    break
                time.sleep(max(0, min(APPROVE_POLL, deadline - time.monotonic())))
        finally:
            closing = {"allow": t("allowed_here"), "deny": t("denied_here")}.get(picked, t("no_answer"))
            api("editMessageText", {"chat_id": chat, "message_id": mid, "parse_mode": "HTML",
                                    "reply_markup": {"inline_keyboard": []},
                                    "text": text + f"\n\n<i>{closing}</i>"})
        return picked


def on_permission_request(data):
    """PermissionRequest hook"""
    if not BOT_TOKEN or not wants("approve") or data.get("tool_name") in ("AskUserQuestion", "ExitPlanMode"):
        return verdict("")
    tool = data.get("tool_name") or ""
    args = data.get("tool_input") or {}
    if not isinstance(args, dict):
        return verdict("")
    detail = args.get("command") or args.get("file_path") or args.get("url") or args.get("query") or ""
    if not isinstance(detail, str) or not detail.strip() or len(detail) > 600 or redact(detail) != detail:
        return verdict("")  # Never ask someone to approve a hidden command.
    what = TOOL_EN.get(tool, f"call {tool}" if tool else "do something")
    path = data.get("transcript_path", "")
    name = tab_name(path) or title_for(title_context(parse(path)),
                                       data.get("session_id"))

    text = "\n".join([
        f"🟡 <b>{t('needs_permission')}</b>",
        f"<i>{esc(name)}</i>",
        "",
        f"{t('wants_to')} <b>{esc(what)}</b>",
    ])
    text += f"\n<blockquote>{esc(detail)}</blockquote>"

    # fresh tag per ask, or an old tap could approve a new command
    picked = ask_and_wait(text, secrets.token_urlsafe(12))
    if picked in ("allow", "deny"):
        log(f"approval {picked} for {tool}")
        return verdict(picked, "" if picked == "allow" else "Denied from Telegram")
    return verdict("")


def detach(payload):
    """re-exec detached so the hook returns fast"""
    try:
        child = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=dict(os.environ, CC_TG_BG="1"), start_new_session=True)
        child.stdin.write(payload.encode())
        child.stdin.close()
        return True
    except Exception:
        return False


def main():
    try:
        run()
    except Exception:
        # stderr is closed in the child, so log the crash
        import traceback
        log("crashed: " + traceback.format_exc(limit=6).replace("\n", " | "))


def run():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except Exception:
        return
    event = data.get("hook_event_name")
    # approvals must answer synchronously, everything else detaches
    if event == "PermissionRequest":
        print(json.dumps(on_permission_request(data)))
        return
    if not os.environ.get("CC_TG_BG") and detach(raw):
        return
    if event == "Stop":
        on_stop(data)
    elif event == "Notification":
        on_notification(data)


if __name__ == "__main__":
    main()
