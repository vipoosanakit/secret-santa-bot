"""
Secret Santa LINE bot
---------------------
Group commands (type these in the LINE group):
  join            - join the draw
  leave           - leave the draw (before drawing)
  list            - show joined members with numbers
  pair 1 3        - members 1 and 3 have a relationship -> they never get each other
  unpair 1 3      - remove that relationship
  pairs           - show all relationships
  organizer       - first person to type this becomes the organizer
  organizer 3     - organizer hands the role to member 3
  draw            - (organizer) randomly assign names and send each one privately
  reset           - (organizer) clear the result so you can draw again
  help            - show this help

Private chat with the bot:
  result          - get your assigned name again (free reply, no quota used)
"""

import json
import os
import random
import threading

from flask import Flask, abort, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

CHANNEL_SECRET = os.environ["LINE_CHANNEL_SECRET"]
CHANNEL_ACCESS_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
DATA_FILE = os.environ.get("DATA_FILE", "data.json")

app = Flask(__name__)
handler = WebhookHandler(CHANNEL_SECRET)
config = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
lock = threading.Lock()

HELP_TEXT = (
    "🎁 Secret Santa bot\n"
    "join – join the draw\n"
    "leave – leave the draw\n"
    "list – show members\n"
    "pair 1 3 – 1 and 3 won't get each other\n"
    "unpair 1 3 – remove that rule\n"
    "pairs – show rules\n"
    "organizer – become the organizer (first person only)\n"
    "organizer 3 – hand organizer role to member 3\n"
    "draw – assign & send names privately (organizer)\n"
    "reset – clear the result (organizer)\n\n"
    "⚠️ Everyone must add this bot as a friend first, "
    "or the bot can't message you privately."
)


# ---------------- storage ----------------
def load_data():
    if not os.path.exists(DATA_FILE):
        return {}
    with open(DATA_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_data(data):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def get_group(data, group_id):
    return data.setdefault(
        group_id, {"members": [], "blocks": [], "assignments": {}}
    )


# ---------------- matching ----------------
def make_assignments(user_ids, blocks):
    """
    Return {giver: receiver} so that:
      - every person gives to exactly one person and receives exactly once
      - nobody gets themselves
      - people in a blocked pair never get each other (both directions)
    Returns None if impossible.
    """
    forbidden = {u: {u} for u in user_ids}
    for a, b in blocks:
        if a in forbidden and b in forbidden:
            forbidden[a].add(b)
            forbidden[b].add(a)

    givers = list(user_ids)
    random.shuffle(givers)
    # Assign most-restricted people first so the search is fast
    givers.sort(key=lambda u: len(forbidden[u]), reverse=True)
    result, taken = {}, set()

    def backtrack(i):
        if i == len(givers):
            return True
        g = givers[i]
        options = [r for r in user_ids if r not in taken and r not in forbidden[g]]
        random.shuffle(options)
        for r in options:
            result[g] = r
            taken.add(r)
            if backtrack(i + 1):
                return True
            taken.discard(r)
            del result[g]
        return False

    return dict(result) if backtrack(0) else None


# ---------------- LINE helpers ----------------
def reply(api, event, text):
    api.reply_message(
        ReplyMessageRequest(reply_token=event.reply_token, messages=[TextMessage(text=text)])
    )


def member_name(group, uid):
    for m in group["members"]:
        if m["id"] == uid:
            return m["name"]
    return "?"


def parse_two_numbers(parts, group):
    try:
        a, b = int(parts[1]), int(parts[2])
    except (IndexError, ValueError):
        return None, "Usage: pair 1 3 (numbers from 'list')"
    n = len(group["members"])
    if not (1 <= a <= n and 1 <= b <= n):
        return None, f"Numbers must be between 1 and {n}. Type 'list' to see them."
    if a == b:
        return None, "Pick two different people."
    return (group["members"][a - 1]["id"], group["members"][b - 1]["id"]), None


# ---------------- webhook ----------------
@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@app.route("/", methods=["GET"])
def health():
    return "Secret Santa bot is running"


@handler.add(MessageEvent, message=TextMessageContent)
def on_message(event):
    text = event.message.text.strip()
    parts = text.lower().split()
    if not parts:
        return
    cmd = parts[0]
    source = event.source

    with ApiClient(config) as client:
        api = MessagingApi(client)

        # ----- private chat -----
        if source.type == "user":
            if cmd == "result":
                with lock:
                    data = load_data()
                found = []
                for g in data.values():
                    target = g["assignments"].get(source.user_id)
                    if target:
                        found.append(member_name(g, target))
                if found:
                    reply(api, event, "🎁 You got: " + ", ".join(found))
                else:
                    reply(api, event, "You don't have a name yet. Wait for the draw in your group.")
            else:
                reply(api, event, "Hi! Type 'result' here to see your Secret Santa name after the draw.")
            return

        if source.type != "group":
            return
        group_id, user_id = source.group_id, source.user_id

        with lock:
            data = load_data()
            group = get_group(data, group_id)
            drawn = bool(group["assignments"])

            organizer = group.get("organizer")
            is_organizer = organizer == user_id

            if cmd == "help":
                reply(api, event, HELP_TEXT)

            elif cmd == "organizer":
                if len(parts) == 1:
                    # Claim the organizer role if nobody has it yet
                    if organizer is None:
                        try:
                            name = api.get_group_member_profile(group_id, user_id).display_name
                        except Exception:
                            name = "You"
                        group["organizer"] = user_id
                        group["organizer_name"] = name
                        save_data(data)
                        return reply(api, event, f"👑 {name} is now the organizer.")
                    return reply(api, event, f"👑 Organizer: {group.get('organizer_name', '?')}")
                # organizer 3 -> hand over to member number 3
                if not is_organizer:
                    return reply(api, event, "Only the organizer can hand over the role.")
                try:
                    idx = int(parts[1])
                    if idx < 1:
                        raise IndexError
                    new = group["members"][idx - 1]
                except (ValueError, IndexError):
                    return reply(api, event, "Usage: organizer 3 (number from 'list')")
                group["organizer"] = new["id"]
                group["organizer_name"] = new["name"]
                save_data(data)
                reply(api, event, f"👑 {new['name']} is now the organizer.")

            elif cmd in ("draw", "reset") and organizer is None:
                reply(api, event, "Nobody is the organizer yet. "
                                  "The organizer should type 'organizer' first.")

            elif cmd in ("draw", "reset") and not is_organizer:
                reply(api, event, f"Only the organizer ({group.get('organizer_name', '?')}) "
                                  f"can {cmd}.")

            elif cmd == "join":
                if drawn:
                    return reply(api, event, "The draw is done. Type 'reset' to start again.")
                if any(m["id"] == user_id for m in group["members"]):
                    return reply(api, event, "You already joined 🙂")
                try:
                    name = api.get_group_member_profile(group_id, user_id).display_name
                except Exception:
                    name = f"Member {len(group['members']) + 1}"
                group["members"].append({"id": user_id, "name": name})
                save_data(data)
                reply(api, event, f"✅ {name} joined ({len(group['members'])} people).\n"
                                  "Make sure you've added this bot as a friend!")

            elif cmd == "leave":
                if drawn:
                    return reply(api, event, "The draw is done. Type 'reset' first.")
                before = len(group["members"])
                group["members"] = [m for m in group["members"] if m["id"] != user_id]
                group["blocks"] = [b for b in group["blocks"] if user_id not in b]
                save_data(data)
                reply(api, event, "👋 You left the draw." if len(group["members"]) < before
                      else "You weren't in the draw.")

            elif cmd == "list":
                if not group["members"]:
                    return reply(api, event, "No one has joined yet. Type 'join'.")
                lines = [f"{i}. {m['name']}" for i, m in enumerate(group["members"], 1)]
                reply(api, event, "👥 Members:\n" + "\n".join(lines))

            elif cmd in ("pair", "unpair"):
                if drawn:
                    return reply(api, event, "The draw is done. Type 'reset' first.")
                ids, err = parse_two_numbers(parts, group)
                if err:
                    return reply(api, event, err)
                a, b = ids
                exists = [x for x in group["blocks"] if set(x) == {a, b}]
                na, nb = member_name(group, a), member_name(group, b)
                if cmd == "pair":
                    if exists:
                        return reply(api, event, f"{na} & {nb} are already paired.")
                    group["blocks"].append([a, b])
                    save_data(data)
                    reply(api, event, f"💞 {na} & {nb} won't get each other.")
                else:
                    group["blocks"] = [x for x in group["blocks"] if set(x) != {a, b}]
                    save_data(data)
                    reply(api, event, f"Removed the rule for {na} & {nb}." if exists
                          else "That rule didn't exist.")

            elif cmd == "pairs":
                if not group["blocks"]:
                    return reply(api, event, "No relationships set.")
                lines = [f"• {member_name(group, a)} & {member_name(group, b)}"
                         for a, b in group["blocks"]]
                reply(api, event, "💞 Relationships:\n" + "\n".join(lines))

            elif cmd == "draw":
                if drawn:
                    return reply(api, event, "Already drawn! Type 'reset' to draw again.")
                ids = [m["id"] for m in group["members"]]
                if len(ids) < 3:
                    return reply(api, event, "Need at least 3 people to draw.")
                result = make_assignments(ids, group["blocks"])
                if result is None:
                    return reply(api, event, "❌ Impossible with the current relationships. "
                                             "Remove some with 'unpair'.")
                failed = []
                for giver, receiver in result.items():
                    try:
                        api.push_message(PushMessageRequest(
                            to=giver,
                            messages=[TextMessage(text=f"🎁 Your Secret Santa is: {member_name(group, receiver)}\n"
                                                       "Keep it secret! 🤫")],
                        ))
                    except Exception:
                        failed.append(member_name(group, giver))
                group["assignments"] = result
                save_data(data)
                msg = f"🎉 Done! {len(ids)} names sent privately."
                if failed:
                    msg += ("\n\n⚠️ Couldn't message: " + ", ".join(failed) +
                            "\nAdd the bot as a friend, then send it 'result' in private chat.")
                reply(api, event, msg)

            elif cmd == "reset":
                group["assignments"] = {}
                save_data(data)
                reply(api, event, "🔄 Result cleared. Members and relationships are kept. "
                                  "Type 'draw' to draw again.")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
