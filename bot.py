"""Facts bot: sends a draft (photo + source) to the owner in Telegram and, after
approval, publishes it to Threads. Runs from GitHub Actions.
Only the standard library is used. Secrets come from environment variables.

facts.txt line format:   fact text | source URL | image
  image = direct image URL (jpg/png)  or  wiki:Article_Title (main image of that
  English Wikipedia article). Image is optional. Source is strongly recommended."""
import hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

TG_TOKEN = os.environ["TG_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])          # only this Telegram user may approve
THREADS_TOKEN = os.environ.get("THREADS_TOKEN", "")
THREADS_USER_ID = os.environ.get("THREADS_USER_ID", "")

SLOT_HOURS = [9, 18]                            # local time, 2 posts/day
TZ = timezone(timedelta(hours=5))               # Almaty / UTC+5
STATE_FILE, FACTS_FILE = "state.json", "facts.txt"
UA = "FactsBot/1.0 (personal Threads facts account)"


def call(url, data=None, t=30):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, body, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=t) as r:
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
    items = []
    for line in open(FACTS_FILE, encoding="utf-8").read().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (3 - len(parts))
        items.append({"fact": parts[0], "source": parts[1], "image": parts[2]})
    return items


def fact_id(item):
    return hashlib.sha1(item["fact"].encode("utf-8")).hexdigest()[:10]


def resolve_image(spec):
    """Returns (image_url or None, credit text)."""
    if not spec:
        return None, ""
    if not spec.startswith("wiki:"):
        return spec, ""
    title = urllib.parse.quote(spec[5:].strip().replace(" ", "_"), safe="")
    j = call(f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}")
    orig, thumb = j.get("originalimage") or {}, j.get("thumbnail") or {}
    if thumb and orig.get("width", 0) >= 1000:
        url = re.sub(r"/\d+px-", "/1000px-", thumb["source"])
    else:
        url = orig.get("source")
    if not url or url.lower().endswith(".svg"):
        return None, ""
    return url, "📷 Wikipedia / Wikimedia Commons"


def compose(item, credit, limit):
    tail = ""
    if item["source"]:
        tail += f"\n\nДереккөз: {item['source']}"
    if credit:
        tail += f"\n{credit}"
    fact = item["fact"]
    if len(fact) + len(tail) > limit:
        fact = fact[: limit - len(tail) - 1] + "…"
    return fact + tail


def api_error(r):
    e = r.get("error")
    if isinstance(e, dict):
        return f"{e.get('code')} {e.get('message')}"[:250]
    return str(e)[:250]


def threads_post(text, image):
    base = f"https://graph.threads.net/v1.0/{THREADS_USER_ID}"
    data = {"media_type": "IMAGE" if image else "TEXT", "text": text, "access_token": THREADS_TOKEN}
    if image:
        data["image_url"] = image
    r = call(f"{base}/threads", data)
    if "id" not in r:
        return None, "контейнер: " + api_error(r)
    time.sleep(30)  # Threads recommends waiting before publishing a container
    r2 = call(f"{base}/threads_publish", {"creation_id": r["id"], "access_token": THREADS_TOKEN})
    if "id" not in r2:
        return None, "жариялау: " + api_error(r2)
    return r2["id"], ""


def publish(p):
    if not (THREADS_TOKEN and THREADS_USER_ID):
        return "Threads баптаулары жоқ"
    text = p["threads_text"]
    pid, err = threads_post(text, p.get("image"))
    if pid:
        return "Threads: ok"
    if p.get("image"):  # image problem? retry once as a text post
        pid, err2 = threads_post(text, None)
        if pid:
            return f"Threads: ok (суретсіз, сурет қатесі — {err})"
        err = f"{err} | суретсіз: {err2}"
    return "Threads қате (" + err + ")"


def edit_message(msg, text):
    text = text[:1000]
    if msg.get("photo"):
        tg("editMessageCaption", chat_id=msg["chat"]["id"], message_id=msg["message_id"], caption=text)
    else:
        tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text)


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
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Жарияланып жатыр…")
            report = publish(p)
            edit_message(msg, f"✅ Мақұлданды\n{report}")
            if not report.startswith("Threads: ok"):  # fallback: owner can paste it manually
                tg("sendMessage", chat_id=OWNER_ID, text="Threads-ке қолмен салу үшін мәтін:\n\n" + p["threads_text"])
        else:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Өткізілді")
            edit_message(msg, "❌ Өткізіп жіберілді")


def send_draft(s, item):
    image, credit = resolve_image(item["image"])
    text = compose(item, credit, 500)
    warn = "" if item["source"] else "⚠️ ДЕРЕККӨЗ ЖОҚ — жарияламай тұрып тексеріңіз!\n\n"
    pid = datetime.now(TZ).strftime("%H%M%S")
    kb = {"inline_keyboard": [[{"text": "✅ Жариялау", "callback_data": f"ok:{pid}"},
                               {"text": "❌ Өткізу", "callback_data": f"no:{pid}"}]]}
    preview = f"Черновик:\n\n{warn}{text}"[:1000]
    sent = {}
    if image:
        sent = tg("sendPhoto", chat_id=OWNER_ID, photo=image, caption=preview, reply_markup=kb)
        if not sent.get("ok"):
            print("sendPhoto error:", sent.get("description") or sent.get("error"))
            image = None
            preview += "\n\n(сурет жүктелмеді, мәтін ғана)"
    if not image:
        tg("sendMessage", chat_id=OWNER_ID, text=preview, reply_markup=kb)
    s["pending"] = {"id": pid, "threads_text": text, "image": image, "ts": time.time()}


def maybe_draft(s, force=False):
    p = s["pending"]
    if not force and p and time.time() - p.get("ts", 0) < 6 * 3600:
        return  # a draft is still waiting for approval
    s["pending"] = None  # unanswered drafts expire after 6 hours
    now = datetime.now(TZ)
    for h in SLOT_HOURS:
        key = f"{now:%Y-%m-%d}@{h}"
        if force or (now.hour >= h and key not in s["done"]):
            posted = s.setdefault("posted", [])
            fresh = [f for f in load_facts() if fact_id(f) not in posted]
            if not fresh:
                tg("sendMessage", chat_id=OWNER_ID, text="facts.txt аяқталды, жаңа деректер қосыңыз.")
                s["done"].append(key)
                return
            item = fresh[0]
            posted.append(fact_id(item))
            s["posted"] = posted[-500:]
            send_draft(s, item)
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
