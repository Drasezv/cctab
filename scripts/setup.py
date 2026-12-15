#!/usr/bin/env python3
"""setup: bot name, token check, statusline wiring"""
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

os.umask(0o077)

TELEGRAM_API = "https://api.telegram.org/bot"
DATA = os.path.expanduser("~/.cctab")


# имя занято почти всегда, поэтому генерим с хвостом
def suggest():
    return f"cctab_{secrets.token_hex(3)}_bot"


TOKEN_SHAPE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")


def looks_like_a_token(token):
    """cheap sanity check before hitting telegram"""
    if ":" not in token:
        return "that has no colon in it, copy the whole line BotFather sent"
    if any(ch.isspace() for ch in token):
        return "there is a space in there, copy it again without breaks"
    if not TOKEN_SHAPE.match(token):
        return "that is not the shape of a token (digits, a colon, then letters)"
    return ""


def whoami(token):
    try:
        body = json.loads(urllib.request.urlopen(
            f"{TELEGRAM_API}{token}/getMe", timeout=10).read())
    except Exception as err:
        return "", str(err).replace(token, "[redacted]")
    if not body.get("ok"):
        return "", body.get("description", "token refused")
    return (body.get("result") or {}).get("username", ""), ""


def webhook_blocks_us(token):
    """a webhook would eat getUpdates"""
    try:
        body = json.loads(urllib.request.urlopen(
            f"{TELEGRAM_API}{token}/getWebhookInfo", timeout=10).read())
    except Exception:
        return ""
    return ((body.get("result") or {}).get("url") or "")


def read_object(path):
    """Missing files are empty. Invalid files must never be overwritten."""
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def write_object(path, value):
    """Replace atomically using a private, unique temporary file."""
    # Preserve a user's symlink to a dotfiles-managed settings file.
    path = os.path.realpath(path)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cctab-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def remember(token):
    """Save token without discarding unrelated settings."""
    saved = read_object(os.path.join(DATA, "config.json"))
    if saved.get("bot_token") and saved["bot_token"] != token:
        # A new bot has its own update offsets and pairing identity. Never send
        # its notifications to the previous bot's chat by accident.
        state_path = os.path.join(DATA, "state.json")
        st = read_object(state_path)
        for key in ("chat_id", "tg_lang", "offset", "queued", "approvals",
                    "menu_id", "awaiting", "view", "last_notify", "limit_alerts",
                    "notice_times"):
            st.pop(key, None)
        write_object(state_path, st)
        for key in ("owner_id", "chat_id", "pair_nonce", "pair_until", "create_code",
                    "create_until"):
            saved.pop(key, None)
    saved["bot_token"] = token
    save_config(saved)


MANAGER = "cctab_manager_bot"
CLAIM = "https://helsinki.lunace.ru/cctab/claim/"


def managed_link(code):
    """the window where the username and the name are already filled in"""
    return f"https://t.me/newbot/{MANAGER}/cctab_{code}_bot?name=cctab"


def claim(code, until):
    """(token, owner, lang, why): why is empty, 'expired' or 'unreachable'"""
    while time.time() < until:
        try:
            with urllib.request.urlopen(CLAIM + code, timeout=10) as r:
                body = json.loads(r.read())
            if body.get("token"):
                return (body["token"], str(body.get("owner") or ""),
                        body.get("lang") or "", "")
        except urllib.error.HTTPError:
            pass                         # 404 until they confirm the window
        except Exception:
            return "", "", "", "unreachable"
        time.sleep(3)
    return "", "", "", "expired"


AVATAR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "avatar.jpg")
COMMANDS = [("settings", "thresholds, messages, spend"),
            ("spend", "API estimates by tab")]


def call(token, method, payload):
    data = urllib.parse.urlencode(payload).encode()
    try:
        body = json.loads(urllib.request.urlopen(
            f"{TELEGRAM_API}{token}/{method}", data=data, timeout=10).read())
        return bool(body.get("ok"))
    except Exception:
        return False


def upload_photo(token, path):
    """setMyProfilePhoto wants multipart, so build one by hand"""
    line = "--" + secrets.token_hex(16)
    head = (f'{line}\r\nContent-Disposition: form-data; name="photo"\r\n\r\n'
            '{"type":"static","photo":"attach://pic"}\r\n'
            f'{line}\r\nContent-Disposition: form-data; name="pic"; filename="a.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n")
    try:
        with open(path, "rb") as f:
            blob = head.encode() + f.read() + f"\r\n{line}--\r\n".encode()
        req = urllib.request.Request(
            f"{TELEGRAM_API}{token}/setMyProfilePhoto", data=blob,
            headers={"Content-Type": f"multipart/form-data; boundary={line[2:]}"})
        return bool(json.loads(urllib.request.urlopen(req, timeout=20).read()).get("ok"))
    except Exception:
        return False


def dress_up(token):
    """name, blurbs, commands and the picture, so BotFather is not needed for them"""
    done = []
    if call(token, "setMyName", {"name": "cctab"}):
        done.append("name")
    if call(token, "setMyShortDescription", {
            "short_description": "Says when a long Claude Code task is done, "
                                 "with an API cost estimate."}):
        done.append("blurb")
    if call(token, "setMyDescription", {
            "description": "I write here when a task in Claude Code has been "
                           "running long enough to be worth telling you about: "
                           "what it was, its API estimate, and how much of your rate "
                           "limit is left. Send /settings to change any of that."}):
        done.append("about")
    if call(token, "setMyCommands", {"commands": json.dumps(
            [{"command": c, "description": d} for c, d in COMMANDS])}):
        done.append("commands")
    if os.path.exists(AVATAR) and upload_photo(token, AVATAR):
        done.append("picture")
    return done


CREATE_TTL = 180         # обе ссылки живут три минуты, дальше пишем, что истекли
PAIRING_TTL = 180
GREETING = ("cctab is connected. I'll write here when a Claude Code task runs "
            "past 30 minutes, with an API estimate. /settings changes that.")
GREETING_RU = ("cctab подключён. Напишу сюда, когда задача в Claude Code идёт "
               "дольше 30 минут, с оценкой цены по API. /settings, чтобы поменять.")


def config():
    return read_object(os.path.join(DATA, "config.json"))


def save_config(cfg):
    write_object(os.path.join(DATA, "config.json"), cfg)


def save_qr(text, name):
    """png next to the config, opened on a mac so there is nothing to find"""
    try:
        import qrcode
    except ImportError:
        return ""
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    base = name.rsplit(".", 1)[0]
    for old in os.listdir(DATA):
        if re.fullmatch(re.escape(base) + r"-[0-9a-f]{8}\.png", old):
            os.remove(os.path.join(DATA, old))
    # a new name every time: Preview reopens a path it already has and shows
    # the old picture, so people scanned a code for a bot that already existed
    path = os.path.join(DATA, f"{base}-{secrets.token_hex(4)}.png")
    qrcode.make(text).save(path)
    if sys.platform == "darwin":
        subprocess.run(["open", path], check=False)
    return path


def save_chat(chat, lang):
    path = os.path.join(DATA, "state.json")
    st = read_object(path)
    st["chat_id"] = str(chat)
    if lang:
        st["tg_lang"] = lang
    write_object(path, st)


def wait_for_start(token, nonce, until, owner=""):
    """no offset, so the hook still sees these updates afterwards"""
    while time.time() < until:
        try:
            body = json.loads(urllib.request.urlopen(
                f"{TELEGRAM_API}{token}/getUpdates?limit=100&timeout=0", timeout=10).read())
        except Exception:
            body = {}
        for update in body.get("result", []):
            message = update.get("message") or {}
            sender = str((message.get("from") or {}).get("id") or "")
            chat = (message.get("chat") or {}).get("id")
            if not sender.isdecimal() or str(chat) != sender:
                continue
            if owner:
                if sender != owner:
                    continue             # only the person who created the bot
            elif (message.get("text") or "").strip() != f"/start {nonce}":
                continue
            lang = (message.get("from") or {}).get("language_code") or ""
            save_chat(chat, lang)
            call(token, "sendMessage", {
                "chat_id": chat,
                "text": GREETING_RU if lang.startswith("ru") else GREETING})
            return chat
        time.sleep(2)
    return ""


def greet_owner(token, owner, lang):
    """a bot made through the manager may write to its creator first, no Start"""
    if not call(token, "sendMessage", {
            "chat_id": owner,
            "text": GREETING_RU if lang.startswith("ru") else GREETING}):
        return False
    save_chat(owner, lang)
    return True


def print_botfather():
    print("UNREACHABLE the manager did not answer, so here is the long way.")
    print("Open @BotFather and send these three, one after another:\n")
    print("  /newbot")
    print("  cctab notifications")
    print(f"  {suggest()}\n")
    print("It replies with a token. Pass it on stdin:")
    print("  setup.py -")


def arm_pairing():
    """One-shot payload for the link."""
    saved = read_object(os.path.join(DATA, "config.json"))
    nonce = secrets.token_urlsafe(9)
    saved["pair_nonce"] = nonce
    saved["pair_until"] = int(time.time()) + PAIRING_TTL
    save_config(saved)
    return nonce


SETTINGS = os.path.expanduser("~/.claude/settings.json")
WRAPPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "statusline.py")


def saved_statusline():
    try:
        return read_object(os.path.join(DATA, "config.json")).get("statusline_command", "")
    except (OSError, ValueError):
        return ""


def wrapper_command(path):
    return shlex.quote(os.path.abspath(os.path.expanduser(path)))


def is_wrapper(command, path=None):
    """Recognize only a standalone cctab wrapper, including older plugin paths."""
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) != 1:
        return False
    candidate = os.path.expanduser(parts[0])
    if path and os.path.abspath(candidate) == os.path.abspath(os.path.expanduser(path)):
        return True
    parts = os.path.normpath(candidate).split(os.sep)
    return (len(parts) >= 3 and parts[-2:] == ["scripts", "statusline.py"]
            and any(p.lower() == "cctab" for p in parts[:-2]))


def wire_statusline(wrapper_path):
    """Preserve the complete previous statusLine before installing our wrapper."""
    if not os.path.isfile(os.path.expanduser(wrapper_path)):
        return f"no such file: {wrapper_path}. Nothing was changed."
    try:
        cfg = read_object(SETTINGS)
        saved = read_object(os.path.join(DATA, "config.json"))
        current = cfg.get("statusLine")
        if current is not None and not isinstance(current, dict):
            return "invalid statusLine, left alone"
        existing = (current or {}).get("command", "")
        if not isinstance(existing, str):
            return "invalid statusLine command, left alone"
        if existing in (wrapper_command(wrapper_path), os.path.abspath(os.path.expanduser(wrapper_path))):
            return "already in place"
        if not is_wrapper(existing):
            # Store the entire object, including non-command options.
            saved["statusline_previous"] = current
            saved["statusline_command"] = existing
        elif "statusline_previous" not in saved:
            # Older versions recorded only the command.
            old = saved.get("statusline_command", "")
            saved["statusline_previous"] = ({"type": "command", "command": old}
                                             if old else None)
        save_config(saved)
        cfg["statusLine"] = {"type": "command", "command": wrapper_command(wrapper_path)}
        write_object(SETTINGS, cfg)
        return ("wired, and your old statusline still runs after ours"
                if saved.get("statusline_command") else "wired")
    except (OSError, ValueError, TypeError) as err:
        return f"statusline left alone ({err})"


def unwire_statusline(wrapper_path=WRAPPER):
    """Restore only our own wrapper, leaving subsequent user edits intact."""
    try:
        cfg = read_object(SETTINGS)
        current = cfg.get("statusLine")
        if not isinstance(current, dict) or not is_wrapper(current.get("command"), wrapper_path):
            return "not wired, left alone"
        saved = read_object(os.path.join(DATA, "config.json"))
        if "statusline_previous" in saved:
            previous = saved["statusline_previous"]
        else:
            old = saved.get("statusline_command", "")
            previous = {"type": "command", "command": old} if old else None
        if previous is None:
            cfg.pop("statusLine", None)
        else:
            cfg["statusLine"] = previous
        write_object(SETTINGS, cfg)
        return "restored"
    except (OSError, ValueError, TypeError) as err:
        return f"statusline left alone ({err})"


def pair_link(token, username, want_qr):
    link = f"https://t.me/{username}?start={arm_pairing()}"
    print(f"PAIR {link}")
    if want_qr:
        path = save_qr(link, "pair.png")
        if path:
            print(f"QR {path}")


def finish(token, want_qr, link=True):
    """a token in hand: check it, dress the bot, hand out the Start link"""
    problem = looks_like_a_token(token)
    if problem:
        print(f"BAD_TOKEN {problem}")
        return 1
    username, problem = whoami(token)
    if problem:
        if "401" in problem:
            problem = "Telegram does not know it, check you pasted the newest one"
        print(f"BAD_TOKEN {problem}")
        return 1
    hooked = webhook_blocks_us(token)
    if hooked:
        print("WEBHOOK existing webhook prevents polling. Remove it only if this bot is dedicated to cctab.")
        return 1
    remember(token)
    print(f"BOT @{username}")
    dressed = dress_up(token)
    if dressed:
        print(f"DRESSED {', '.join(dressed)}")
    if link:
        pair_link(token, username, want_qr)
    return 0


def main():
    args = sys.argv[1:]
    want_qr = "--qr" in args
    args = [a for a in args if a != "--qr"]
    step = args[0] if args else "status"

    if step == "--unstatusline":
        print(unwire_statusline(args[1] if len(args) > 1 else WRAPPER))
        return 0

    if step == "--statusline":
        print(wire_statusline(args[1] if len(args) > 1 else WRAPPER))
        return 0

    if step == "status":
        token = config().get("bot_token")
        username, problem = whoami(token) if token else ("", "none")
        if problem:
            print("NO_BOT")
            return 0
        try:
            with open(os.path.join(DATA, "state.json")) as f:
                paired = bool(json.load(f).get("chat_id"))
        except Exception:
            paired = False
        how = "owner" if config().get("owner_id") else "link"
        print(f"READY @{username}" if paired else f"NOT_PAIRED @{username} {how}")
        return 0

    if step == "link":
        code = secrets.token_hex(3)
        cfg = config()
        cfg["create_code"] = code
        cfg["create_until"] = int(time.time()) + CREATE_TTL
        save_config(cfg)
        link = managed_link(code)
        print(f"LINK {link}")
        if want_qr:
            path = save_qr(link, "create.png")
            if path:
                print(f"QR {path}")
        return 0

    if step == "wait":
        cfg = config()
        if not cfg.get("create_code"):
            print("NO_LINK run setup.py link first")
            return 1
        token, owner, lang, why = claim(cfg["create_code"], float(cfg.get("create_until", 0)))
        if why == "expired":
            print("EXPIRED nobody confirmed the window within 3 minutes")
            return 2
        if why == "unreachable":
            print_botfather()
            return 3
        if not owner:
            return finish(token, want_qr)       # older manager: fall back to a Start link
        failed = finish(token, want_qr, link=False)
        if failed:
            return failed
        cfg = config()
        cfg["owner_id"] = owner
        save_config(cfg)
        if greet_owner(token, owner, lang):
            print("CONNECTED")
            return 0
        # Telegram would not let the bot speak first, so a Start is needed after all
        print("START the bot could not write first, waiting for Start in its chat")
        if not wait_for_start(token, "", time.time() + PAIRING_TTL, owner=owner):
            print("EXPIRED nobody pressed Start within 3 minutes")
            return 2
        print("CONNECTED")
        return 0

    if step == "relink":
        token = config().get("bot_token")
        username, problem = whoami(token) if token else ("", "none")
        if problem:
            print("NO_BOT")
            return 1
        pair_link(token, username, want_qr)
        return 0

    if step == "pair":
        cfg = config()
        owner = cfg.get("owner_id", "")
        if not cfg.get("bot_token") or not (owner or cfg.get("pair_nonce")):
            print("NO_BOT run setup.py wait first")
            return 1
        if owner and greet_owner(cfg["bot_token"], owner, ""):
            print("CONNECTED")
            return 0
        # with the owner known a plain Start is enough, and the clock starts now
        until = time.time() + PAIRING_TTL if owner else float(cfg.get("pair_until", 0))
        if not wait_for_start(cfg["bot_token"], cfg.get("pair_nonce", ""), until, owner=owner):
            print("EXPIRED nobody pressed Start within 3 minutes")
            return 2
        print("CONNECTED")
        return 0

    if step == "-":
        # an argument is visible in `ps` and lands in the shell history
        if sys.stdin.isatty():
            from getpass import getpass
            return finish(getpass("Bot token: ").strip(), want_qr)
        return finish(sys.stdin.readline().strip(), want_qr)
    return finish(step, want_qr)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError) as err:
        print(f"SETUP_ERROR {err}", file=sys.stderr)
        sys.exit(1)
