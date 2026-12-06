"""
Secret Santa LINE bot
---------------------
Group commands (type these in the LINE group):
  join            - join the draw
  leave           - leave the draw (before drawing)
  add @A @B       - (organizer) add people by @mentioning them
  remove @A       - (organizer) remove people by @mentioning them
  list            - show joined members with numbers
  pair 1 3, 2 5   - 1&3 and 2&5 never get each other (commas or new lines)
  pair 1 2 4      - everyone in the group (1, 2, 4) never gets each other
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
import re
from itertools import combinations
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
    "add @name @name – organizer adds people\n"
    "remove @name – organizer removes people\n"
    "list – show members\n"
    "pair 1 3, 2 5 – 1&3 and 2&5 won't get each other\n"
    "pair 1 2 4 – 1, 2 and 4 won't get each other (family)\n"
    "unpair 1 3 – remove a rule (same format)\n"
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


def parse_pairs(text, group):
    """
    Parse the text after 'pair'/'unpair' into a list of (id_a, id_b) pairs.
    Groups are separated by commas or new lines. Every person in one group is
    paired with everyone else in that group, so:
      "1 3"          -> 1&3
      "1 3, 2 5"     -> 1&3, 2&5
      "1 2 4"        -> 1&2, 1&4, 2&4   (e.g. a family of three)
    """
    n = len(group["members"])
    chunks = [c for c in re.split(r"[,\n;/]+", text) if c.strip()]
    if not chunks:
        return None, "Usage: pair 1 3, 2 5 (numbers from 'list')"
    pairs = []
    for chunk in chunks:
        nums = [int(x) for x in re.findall(r"\d+", chunk)]
        if len(nums) < 2:
            return None, f"'{chunk.strip()}' needs at least 2 numbers."
        bad = [x for x in nums if not 1 <= x <= n]
        if bad:
            return None, f"Numbers must be between 1 and {n}. Type 'list' to see them."
        if len(set(nums)) < len(nums):
            return None, f"'{chunk.strip()}' has the same number twice."
        for a, b in combinations(nums, 2):
            pairs.append((group["members"][a - 1]["id"], group["members"][b - 1]["id"]))
    return pairs, None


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

            elif cmd in ("add", "remove"):
                # Organizer adds/removes people by @mentioning them: add @Ann @Bob
                if organizer is None:
                    return reply(api, event, "Nobody is the organizer yet. "
                                             "The organizer should type 'organizer' first.")
                if not is_organizer:
                    return reply(api, event, f"Only the organizer ({group.get('organizer_name', '?')}) "
                                             f"can {cmd} people.")
                if drawn:
                    return reply(api, event, "The draw is done. Type 'reset' first.")
                mention = getattr(event.message, "mention", None)
                mentionees = [m for m in (mention.mentionees if mention else [])
                              if getattr(m, "type", "") == "user" and not getattr(m, "is_self", False)]
                if not mentionees:
                    return reply(api, event, f"Usage: {cmd} @name @name … "
                                             "(tap @ and pick people from the group)")
                done, skipped, failed = [], [], []
                for m in mentionees:
                    tag = event.message.text[m.index:m.index + m.length].lstrip("@")
                    uid = m.user_id
                    if not uid:
                        failed.append(tag)
                        continue
                    exists = any(x["id"] == uid for x in group["members"])
                    if cmd == "add":
                        if exists:
                            skipped.append(tag)
                            continue
                        try:
                            name = api.get_group_member_profile(group_id, uid).display_name
                        except Exception:
                            name = tag
                        group["members"].append({"id": uid, "name": name})
                        done.append(name)
                    else:
                        if not exists:
                            skipped.append(tag)
                            continue
                        group["members"] = [x for x in group["members"] if x["id"] != uid]
                        group["blocks"] = [b for b in group["blocks"] if uid not in b]
                        done.append(tag)
                save_data(data)
                lines = []
                if done:
                    lines.append(("✅ Added: " if cmd == "add" else "👋 Removed: ") + ", ".join(done))
                if skipped:
                    lines.append(("Already in: " if cmd == "add" else "Not in the draw: ") + ", ".join(skipped))
                if failed:
                    lines.append("⚠️ Couldn't " + cmd + ": " + ", ".join(failed) +
                                 "\nThey need to add this bot as a friend first, "
                                 "or they can type 'join' themselves.")
                lines.append(f"👥 {len(group['members'])} people in the draw. Type 'list' to see numbers.")
                reply(api, event, "\n\n".join(lines))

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
                pairs, err = parse_pairs(text[len(cmd):], group)
                if err:
                    return reply(api, event, err)
                done, skipped = [], []
                for a, b in pairs:
                    label = f"{member_name(group, a)} & {member_name(group, b)}"
                    exists = any(set(x) == {a, b} for x in group["blocks"])
                    if cmd == "pair":
                        if exists:
                            skipped.append(label)
                        else:
                            group["blocks"].append([a, b])
                            done.append(label)
                    else:
                        if exists:
                            group["blocks"] = [x for x in group["blocks"] if set(x) != {a, b}]
                            done.append(label)
                        else:
                            skipped.append(label)
                save_data(data)
                if cmd == "pair":
                    msg = ("💞 Won't get each other:\n" + "\n".join(f"• {d}" for d in done)) if done else ""
                    if skipped:
                        msg += ("\n\n" if msg else "") + "Already paired: " + ", ".join(skipped)
                else:
                    msg = ("Removed:\n" + "\n".join(f"• {d}" for d in done)) if done else ""
                    if skipped:
                        msg += ("\n\n" if msg else "") + "No rule existed for: " + ", ".join(skipped)
                reply(api, event, msg)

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
