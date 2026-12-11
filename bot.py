"""Facts bot: sends a draft to the owner in Telegram, publishes on approval
to the Telegram channel and Threads. Runs from GitHub Actions every ~15 min.
Only standard library is used. All secrets come from environment variables."""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

TG_TOKEN = os.environ["TG_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])          # only this Telegram user may approve
THREADS_TOKEN = os.environ.get("THREADS_TOKEN", "")
THREADS_USER_ID = os.environ.get("THREADS_USER_ID", "")

SLOT_HOURS = [9, 18]                            # local time, 2 posts/day
TZ = timezone(timedelta(hours=5))               # Almaty / UTC+5
STATE_FILE, FACTS_FILE = "state.json", "facts.txt"


def call(url, data=None, t=30):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body), timeout=t) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # never print the URL: it contains the token
        try:
            return json.load(e)
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}


def tg(method, _t=30, **params):
    p = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}
    return call(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", p, _t)


def load_state():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except FileNotFoundError:
        return {"offset": 0, "pending": None, "next_index": 0, "done": []}


def save_state(s):
    json.dump(s, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def load_facts():
    lines = open(FACTS_FILE, encoding="utf-8").read().splitlines()
    return [l.strip() for l in lines if l.strip() and not l.startswith("#")]


def post_threads(text):
    if not (THREADS_TOKEN and THREADS_USER_ID):
        return "Threads баптаулары жоқ"
    base = f"https://graph.threads.net/v1.0/{THREADS_USER_ID}"
    r = call(f"{base}/threads", {"media_type": "TEXT", "text": text[:500], "access_token": THREADS_TOKEN})
    if "id" not in r:
        return "Threads қате (контейнер)"
    time.sleep(30)  # Threads recommends waiting before publishing a container
    r2 = call(f"{base}/threads_publish", {"creation_id": r["id"], "access_token": THREADS_TOKEN})
    return "ok" if "id" in r2 else "Threads қате (жариялау)"


def publish(text):
    return "Threads: " + post_threads(text)


def handle_updates(s, wait=0):
    """wait > 0 = long polling: Telegram answers as soon as a button is pressed."""
    r = tg("getUpdates", _t=wait + 15, offset=s["offset"], timeout=wait, allowed_updates=["callback_query"])
    if not r.get("ok"):
        print("getUpdates error:", r.get("description") or r.get("error"))
        tg("deleteWebhook")  # a webhook on this token blocks getUpdates
        time.sleep(3)
        r = tg("getUpdates", _t=wait + 15, offset=s["offset"], timeout=wait, allowed_updates=["callback_query"])
    print("updates:", len(r.get("result", [])), "ok:", r.get("ok"))
    for u in r.get("result", []):
        s["offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if not cq or cq["from"]["id"] != OWNER_ID:
            continue  # ignore everyone except the owner
        action, _, pid = cq["data"].partition(":")
        p = s["pending"]
        msg = cq["message"]
        if not p or p["id"] != pid:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Ескірген черновик")
            continue
        s["pending"] = None
        if action == "ok":
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Жарияланды")
            report = publish(p["text"])
            tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
               text=f"✅ Мақұлданды\n{report}")
        else:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Өткізілді")
            tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
               text="❌ Өткізіп жіберілді")


def maybe_draft(s, force=False):
    p = s["pending"]
    if not force and p and time.time() - p.get("ts", 0) < 6 * 3600:
        return  # a draft is still waiting for approval
    s["pending"] = None  # unanswered drafts expire after 6 hours
    now = datetime.now(TZ)
    for h in SLOT_HOURS:
        key = f"{now:%Y-%m-%d}@{h}"
        if force or (now.hour >= h and key not in s["done"]):
            facts = load_facts()
            if s["next_index"] >= len(facts):
                tg("sendMessage", chat_id=OWNER_ID, text="facts.txt аяқталды, жаңа деректер қосыңыз.")
                s["done"].append(key)
                return
            text = facts[s["next_index"]]
            pid = now.strftime("%H%M%S")
            kb = {"inline_keyboard": [[{"text": "✅ Жариялау", "callback_data": f"ok:{pid}"},
                                       {"text": "❌ Өткізу", "callback_data": f"no:{pid}"}]]}
            tg("sendMessage", chat_id=OWNER_ID, text=f"Черновик:\n\n{text}", reply_markup=kb)
            s["pending"] = {"id": pid, "text": text, "ts": time.time()}
            s["next_index"] += 1
            if not force:
                s["done"] = (s["done"] + [key])[-10:]
            return


if __name__ == "__main__":
    st = load_state()
    force = os.environ.get("FORCE") == "1"
    if force:
        info = tg("getWebhookInfo").get("result", {})
        print("webhook url set:", bool(info.get("url")), "| last error:", info.get("last_error_message"))
    deadline = time.time() + 8 * 60  # while a draft waits for approval, listen up to 8 minutes
    while True:
        handle_updates(st, wait=25 if st["pending"] else 0)
        maybe_draft(st, force)
        force = False
        save_state(st)
        if not st["pending"] or time.time() > deadline:
            break
    sys.exit(0)
