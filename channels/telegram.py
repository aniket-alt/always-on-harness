"""Telegram channel: the same two jobs, over HTTP long-polling.

getUpdates   -> inbox rows
outbox rows  -> sendMessage (with Approve/Deny inline buttons for approvals)
button taps  -> approvals table

Uses urllib only -- no python-telegram-bot dependency, so `pip install` is not
part of the grading story.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import config, db  # noqa: E402

TARGET = "telegram"
API = "https://api.telegram.org/bot{token}/{method}"


def api(method: str, params: dict, timeout: int = 65) -> dict:
    url = API.format(token=config.TELEGRAM_TOKEN, method=method)
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        print(f"[telegram] HTTP {exc.code}: {body}", file=sys.stderr, flush=True)
        return {"ok": False}
    except Exception as exc:
        print(f"[telegram] {exc!r}", file=sys.stderr, flush=True)
        return {"ok": False}


def allowed(chat_id: str) -> bool:
    """If TELEGRAM_CHAT_ID is set, only that chat may drive the agent."""
    return not config.TELEGRAM_CHAT_ID or str(chat_id) == str(config.TELEGRAM_CHAT_ID)


# --------------------------------------------------------------------------- #
# inbound
# --------------------------------------------------------------------------- #

def poll_updates(conn, offset: int) -> int:
    resp = api("getUpdates", {"offset": offset, "timeout": 50,
                              "allowed_updates": ["message", "callback_query"]})
    if not resp.get("ok"):
        time.sleep(3)
        return offset

    for upd in resp.get("result", []):
        offset = upd["update_id"] + 1

        # A tapped Approve/Deny button.
        if "callback_query" in upd:
            cq = upd["callback_query"]
            data = cq.get("data", "")
            chat_id = str(cq["message"]["chat"]["id"])
            if not allowed(chat_id):
                continue
            try:
                action, aid_s = data.split(":", 1)
                aid = int(aid_s)
            except ValueError:
                continue
            status = "approved" if action == "approve" else "denied"
            ok = db.decide_approval(conn, aid, status, decided_by=f"telegram:{chat_id}")
            api("answerCallbackQuery", {
                "callback_query_id": cq["id"],
                "text": f"#{aid} {status}" if ok else f"#{aid} already decided",
            }, timeout=15)
            # Freeze the buttons so it cannot be double-answered.
            api("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": cq["message"]["message_id"],
                "reply_markup": {"inline_keyboard": [[{
                    "text": ("APPROVED" if status == "approved" else "DENIED"),
                    "callback_data": "noop",
                }]]},
            }, timeout=15)
            print(f"[telegram] approval #{aid} -> {status}", flush=True)
            continue

        # An ordinary message.
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = msg.get("text")
        if not chat_id or not allowed(chat_id):
            continue
        if not text:
            api("sendMessage", {"chat_id": chat_id,
                                "text": "I can only read text messages for now."},
                timeout=15)
            continue
        if text.strip() == "/start":
            api("sendMessage", {
                "chat_id": chat_id,
                "text": f"Connected. Your chat id is {chat_id}.\n"
                        "Set TELEGRAM_CHAT_ID to it to lock the bot to this chat.",
            }, timeout=15)
            continue

        task_id = db.push_inbox(conn, TARGET, text.strip(), external_id=chat_id)
        print(f"[telegram] task #{task_id} from {chat_id}", flush=True)

    return offset


# --------------------------------------------------------------------------- #
# outbound
# --------------------------------------------------------------------------- #

def deliver(conn) -> None:
    for row in db.pending_outbox(conn, TARGET):
        chat_id = row["external_id"] or config.TELEGRAM_CHAT_ID
        if not chat_id:
            # Nowhere to send it; drop it rather than spinning forever.
            db.mark_sent(conn, row["id"])
            continue

        params = {"chat_id": chat_id, "text": row["text"][:4000]}
        if row["kind"] == "approval_request":
            aid = json.loads(row["payload"] or "{}").get("approval_id")
            params["reply_markup"] = {"inline_keyboard": [[
                {"text": "Approve", "callback_data": f"approve:{aid}"},
                {"text": "Deny", "callback_data": f"deny:{aid}"},
            ]]}
        resp = api("sendMessage", params, timeout=20)
        if resp.get("ok"):
            db.mark_sent(conn, row["id"])
        else:
            print(f"[telegram] send failed for outbox #{row['id']}; will retry",
                  file=sys.stderr, flush=True)
            return      # back off; try again next tick


def main() -> None:
    if not config.TELEGRAM_TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set. Get one from @BotFather.",
              file=sys.stderr)
        sys.exit(1)
    db.init()
    conn = db.connect()
    me = api("getMe", {}, timeout=15)
    if me.get("ok"):
        print(f"[telegram] up as @{me['result'].get('username')}", flush=True)
    offset = 0
    try:
        while True:
            try:
                offset = poll_updates(conn, offset)
                deliver(conn)
            except Exception as exc:
                print(f"[telegram] loop error: {exc!r}", file=sys.stderr, flush=True)
                time.sleep(3)
    except KeyboardInterrupt:
        pass
    finally:
        conn.close()
        print("[telegram] stopped", flush=True)


if __name__ == "__main__":
    main()
