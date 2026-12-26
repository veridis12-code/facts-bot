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
PREPARE_HOUR = 8                                # at 08:00 both posts are sent for one approval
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
        return {"offset": 0, "day": None, "posted": []}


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


def edit_ctl(msg, text):
    tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text)


def run_due(s):
    """Publishes the approved posts whose time has come. Safe to call repeatedly."""
    d = s.get("day")
    now = datetime.now(TZ)
    if not d or d["date"] != f"{now:%Y-%m-%d}" or not d["approved"] or d["skipped"]:
        return
    for it in d["items"]:
        if now.hour < it["hour"] or it["done"] or it["tries"] >= 3:
            continue
        it["tries"] += 1
        report = publish(it)
        if report.startswith("Threads: ok"):
            it["done"] = True
            tg("sendMessage", chat_id=OWNER_ID, text=f"✅ {it['hour']}:00 жарияланды. {report}")
        else:
            tg("sendMessage", chat_id=OWNER_ID, text=f"⚠️ {it['hour']}:00: {report}")
            if it["tries"] >= 3:
                tg("sendMessage", chat_id=OWNER_ID, text="Threads-ке қолмен салу үшін мәтін:\n\n" + it["threads_text"])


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
        action, _, date = cq["data"].partition(":")
        d = s.get("day")
        if not d or d["date"] != date or action not in ("dayok", "dayno"):
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Ескірген пакет")
            continue
        if action == "dayok":
            d["approved"], d["skipped"] = True, False
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Мақұлданды")
            edit_ctl(cq["message"], "✅ Мақұлданды: 09:00 және 18:00 Threads-ке жарияланады.")
        else:
            d["approved"], d["skipped"] = False, True
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Өткізілді")
            edit_ctl(cq["message"], "❌ Бүгін жарияланбайды.")
    run_due(s)


def send_item(item, n):
    image, credit = resolve_image(item["image"])
    text = compose(item, credit, 500)
    warn = "" if item["source"] else "⚠️ ДЕРЕККӨЗ ЖОҚ — тексеріңіз!\n\n"
    preview = f"{'🌅' if n == 0 else '🌆'} {SLOT_HOURS[n]}:00\n\n{warn}{text}"[:1000]
    if image:
        sent = tg("sendPhoto", chat_id=OWNER_ID, photo=image, caption=preview)
        if not sent.get("ok"):
            print("sendPhoto error:", sent.get("description") or sent.get("error"))
            image = None
            preview += "\n\n(сурет жүктелмеді, мәтін ғана)"
    if not image:
        tg("sendMessage", chat_id=OWNER_ID, text=preview)
    return {"hour": SLOT_HOURS[n], "threads_text": text, "image": image, "done": False, "tries": 0}


def prepare_day(s, force=False):
    """At 08:00 sends today's 2 facts and ONE approval message for both."""
    now = datetime.now(TZ)
    date = f"{now:%Y-%m-%d}"
    d = s.get("day")
    if not force and (now.hour < PREPARE_HOUR or (d and d["date"] == date)):
        return
    posted = s.setdefault("posted", [])
    fresh = [f for f in load_facts() if fact_id(f) not in posted]
    if len(fresh) < len(SLOT_HOURS):
        tg("sendMessage", chat_id=OWNER_ID, text="facts.txt аяқталуға жақын, жаңа деректер қосыңыз.")
        if not fresh:
            s["day"] = {"date": date, "approved": False, "skipped": True, "items": []}
            return
    items = []
    for n, f in enumerate(fresh[: len(SLOT_HOURS)]):
        posted.append(fact_id(f))
        items.append(send_item(f, n))
    s["posted"] = posted[-1000:]
    kb = {"inline_keyboard": [[{"text": "✅ Екеуін мақұлдау", "callback_data": f"dayok:{date}"}],
                              [{"text": "❌ Бүгін жарияламау", "callback_data": f"dayno:{date}"}]]}
    r = tg("sendMessage", chat_id=OWNER_ID, reply_markup=kb,
           text="📅 Бүгінгі 2 дерек (09:00 және 18:00). Мақұлдасаң, екеуі де өз уақытында жарияланады.")
    s["day"] = {"date": date, "approved": False, "skipped": False, "items": items,
                "ctl": r.get("result", {}).get("message_id")}


if __name__ == "__main__":
    st = load_state()
    force = os.environ.get("FORCE") == "1"
    if force:
        info = tg("getWebhookInfo").get("result", {})
        print("webhook url set:", bool(info.get("url")), "| last error:", info.get("last_error_message"))
    deadline = time.time() + 8 * 60  # while approval is awaited, listen up to 8 minutes
    while True:
        prepare_day(st, force)
        force = False
        d = st.get("day")
        waiting = bool(d and not d["approved"] and not d["skipped"] and d["date"] == f"{datetime.now(TZ):%Y-%m-%d}")
        handle_updates(st, wait=25 if waiting else 0)
        run_due(st)
        save_state(st)
        d = st.get("day")
        still = bool(d and not d["approved"] and not d["skipped"] and d["date"] == f"{datetime.now(TZ):%Y-%m-%d}")
        if not still or time.time() > deadline:
            break
    sys.exit(0)
