"""PRIME SRC V9.0 — Universal ID Input System & Smart Entity/Access Verifier.

Provides ONE reusable component across the entire bot for every context where
an ID is requested (Source ID, Destination ID, Private Chat ID, Group ID,
Channel ID, Forum ID, User ID, Bot ID, etc.):

A. Manual Input:
   - Numeric IDs (`123456789`, `-1001234567890`, `-987654321`)
   - Usernames (`@channel`, `channel`)
   - Public & private links (`t.me/channel`, `t.me/c/123456789/10`,
     `tg://openmessage?user_id=123456`, `tg://privatepost?channel=...`)

B. Telegram Picker (ReplyKeyboardMarkup using Telethon RequestPeer):
   - Compatible with BOTH Telethon >= 1.44 (`KeyboardButton` +
     `InputButtonTypeRequestPeer` + `KeyboardButtonStyle`) AND legacy
     Telethon 1.36–1.43 (`InputKeyboardButtonRequestPeer`).
   - Buttons: User, Bot, Group, Channel, Forum (matching PRIME GHOST ID BOT).

C. Direct ID Sharing (PRIME GHOST ID BOT & native Telegram peer sharing):
   - Extracts numeric IDs from `MessageActionRequestedPeerSentMe` /
     `MessageActionRequestedPeer` service messages.
   - Extracts numeric IDs from forwarded messages.
   - Extracts numeric IDs from PRIME GHOST ID BOT formatted text
     (e.g. `✅ User ID : 123456789`, `📢 Channel ID : -1001234567890`,
     `💬 Forum ID : -1009876543210`, `🤖 Bot ID : 987654321`).

Also includes:
- Automatic entity type detection (`user`, `bot`, `group`, `channel`, `forum`)
- Clone source-to-destination compatibility validation
- Real MTProto access & message-reading permission verification
- Temporary picker keyboard removal (`ReplyKeyboardHide`)
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from telethon import errors, types

logger = logging.getLogger("prime_id_input")

# Match PRIME GHOST ID BOT request IDs exactly
PICKER_REQ_USER = 1
PICKER_REQ_BOT = 3
PICKER_REQ_GROUP = 101
PICKER_REQ_CHANNEL = 102
PICKER_REQ_FORUM = 103

PICKER_LABELS: Dict[int, str] = {
    PICKER_REQ_USER: "user",
    2: "user",  # Premium user
    PICKER_REQ_BOT: "bot",
    PICKER_REQ_GROUP: "group",
    PICKER_REQ_CHANNEL: "channel",
    PICKER_REQ_FORUM: "forum",
    104: "group",
    105: "channel",
    106: "forum",
    201: "group",
    202: "channel",
    203: "forum",
}

CANCEL_TEXTS = {"❌ cancel", "cancel", "✖ cancel", "/cancel"}

# Regex for PRIME GHOST ID BOT shared text formats, e.g.:
# "✅ User ID : 123456789", "📢 Channel ID : -1001234567890", "💬 Forum ID : -100123", "🤖 Bot ID : 999"
_GHOST_ID_RE = re.compile(
    r"(?:user|premium\s+user|bot|group|owner\s+group|admin\s+group|"
    r"channel|owner\s+channel|admin\s+channel|forum|owner\s+forum|admin\s+forum|"
    r"chat|your)\s+id\s*[:=]\s*(-?\d{5,20})",
    re.IGNORECASE,
)

# Standard Telegram link patterns
_TME_PRIVATE_RE = re.compile(r"https?://(?:www\.)?t\.me/c/(\d+)(?:/\d+)*", re.IGNORECASE)
_TME_PUBLIC_RE = re.compile(r"https?://(?:www\.)?t\.me/(?:s/)?([a-zA-Z_][a-zA-Z0-9_]{3,})(?:/\d+)*", re.IGNORECASE)
_TG_OPENMSG_RE = re.compile(r"tg://openmessage\?(?:.*&)?user_id=(\d+)", re.IGNORECASE)
_TG_PRIVPOST_RE = re.compile(r"tg://privatepost\?(?:.*&)?channel=(\d+)", re.IGNORECASE)


def _make_style(color: Optional[str]):
    """Build Telethon KeyboardButtonStyle if available (Telethon >= 1.44)."""
    style_cls = getattr(types, "KeyboardButtonStyle", None)
    if style_cls is None or not color:
        return None
    try:
        if color == "danger":
            return style_cls(bg_danger=True)
        if color == "primary":
            return style_cls(bg_primary=True)
        if color == "success":
            return style_cls(bg_success=True)
    except Exception:
        return None
    return None


def _build_request_peer_button(label: str, button_id: int, peer_type: Any, color: Optional[str] = None):
    """Build a Telethon RequestPeer button compatible across Telethon 1.36–1.46+."""
    # Telethon >= 1.44 uses KeyboardButton + InputButtonTypeRequestPeer
    input_type_cls = getattr(types, "InputButtonTypeRequestPeer", None)
    kb_btn_cls = getattr(types, "KeyboardButton", None)
    if input_type_cls is not None and kb_btn_cls is not None:
        try:
            btn_type = input_type_cls(
                button_id=int(button_id),
                peer_type=peer_type,
                max_quantity=1,
                name_requested=True,
                username_requested=True,
            )
            style = _make_style(color)
            if style is not None:
                return kb_btn_cls(text=label, type=btn_type, style=style)
            return kb_btn_cls(text=label, type=btn_type)
        except Exception as exc:
            logger.debug("InputButtonTypeRequestPeer build fallback: %r", exc)

    # Legacy Telethon (1.36–1.43) uses InputKeyboardButtonRequestPeer / KeyboardButtonRequestPeer
    legacy_cls = getattr(types, "InputKeyboardButtonRequestPeer", None) or getattr(
        types, "KeyboardButtonRequestPeer", None
    )
    if legacy_cls is not None:
        try:
            return legacy_cls(
                text=label,
                button_id=int(button_id),
                peer_type=peer_type,
                max_quantity=1,
                name_requested=True,
                username_requested=True,
            )
        except TypeError:
            return legacy_cls(
                text=label,
                button_id=int(button_id),
                peer_type=peer_type,
                max_quantity=1,
            )

    return None


def _make_text_button(label: str, color: Optional[str] = None):
    """Plain text button compatible across Telethon versions."""
    btn_default_cls = getattr(types, "ButtonTypeDefault", None)
    kb_btn_cls = getattr(types, "KeyboardButton", None)
    if btn_default_cls is not None and kb_btn_cls is not None:
        try:
            style = _make_style(color)
            if style is not None:
                return kb_btn_cls(text=label, type=btn_default_cls(), style=style)
            return kb_btn_cls(text=label, type=btn_default_cls())
        except Exception:
            pass
    # Legacy fallback
    return types.KeyboardButton(text=label)


def build_picker_keyboard(
    *,
    allow_user: bool = True,
    allow_bot: bool = True,
    allow_group: bool = True,
    allow_channel: bool = True,
    allow_forum: bool = True,
    include_cancel: bool = True,
    placeholder: str = "Pick a chat or type ID / @username / link",
) -> Optional[types.ReplyKeyboardMarkup]:
    """Build the reusable Universal ID Picker ReplyKeyboardMarkup.

    Always leaves manual text input active in the message box.
    """
    rows: List[types.KeyboardButtonRow] = []

    user_row = []
    if allow_user and hasattr(types, "RequestPeerTypeUser"):
        b = _build_request_peer_button(
            "👤 User", PICKER_REQ_USER, types.RequestPeerTypeUser(bot=False), "primary"
        )
        if b:
            user_row.append(b)
    if allow_bot and hasattr(types, "RequestPeerTypeUser"):
        b = _build_request_peer_button(
            "🤖 Bot", PICKER_REQ_BOT, types.RequestPeerTypeUser(bot=True), "success"
        )
        if b:
            user_row.append(b)
    if user_row:
        rows.append(types.KeyboardButtonRow(buttons=user_row))

    gc_row = []
    if allow_group and hasattr(types, "RequestPeerTypeChat"):
        b = _build_request_peer_button(
            "👥 Group", PICKER_REQ_GROUP, types.RequestPeerTypeChat(forum=False), "primary"
        )
        if b:
            gc_row.append(b)
    if allow_channel and hasattr(types, "RequestPeerTypeBroadcast"):
        b = _build_request_peer_button(
            "📢 Channel", PICKER_REQ_CHANNEL, types.RequestPeerTypeBroadcast(), "success"
        )
        if b:
            gc_row.append(b)
    if gc_row:
        rows.append(types.KeyboardButtonRow(buttons=gc_row))

    bottom_row = []
    if allow_forum and hasattr(types, "RequestPeerTypeChat"):
        b = _build_request_peer_button(
            "💬 Forum", PICKER_REQ_FORUM, types.RequestPeerTypeChat(forum=True), "primary"
        )
        if b:
            bottom_row.append(b)
    if include_cancel:
        bottom_row.append(_make_text_button("❌ Cancel", "danger"))
    if bottom_row:
        rows.append(types.KeyboardButtonRow(buttons=bottom_row))

    if not rows:
        return None

    try:
        return types.ReplyKeyboardMarkup(
            rows=rows,
            resize=True,
            single_use=True,
            persistent=False,
            placeholder=placeholder[:64],
        )
    except TypeError:
        return types.ReplyKeyboardMarkup(rows=rows, resize=True, single_use=True)


def hide_picker_keyboard() -> types.ReplyKeyboardHide:
    """Return a ReplyKeyboardHide markup to dismiss the temporary picker keyboard."""
    return types.ReplyKeyboardHide(selective=False)


def format_id_prompt(
    title: str,
    context_hint: str = "",
    *,
    allow_user: bool = True,
    allow_bot: bool = True,
    allow_group: bool = True,
    allow_channel: bool = True,
    allow_forum: bool = True,
) -> str:
    """Standardized prompt text for every ID request across the bot."""
    targets = []
    if allow_user:
        targets.append("User")
    if allow_bot:
        targets.append("Bot")
    if allow_group:
        targets.append("Group")
    if allow_channel:
        targets.append("Channel")
    if allow_forum:
        targets.append("Forum")
    target_str = " / ".join(targets) if targets else "Chat"

    lines = [
        f"🆔 <b>{html.escape(title)}</b>",
        "",
    ]
    if context_hint:
        lines.append(context_hint)
        lines.append("")
    lines.extend([
        f"<b>Choose any input method ({target_str}):</b>",
        "• <b>Manual:</b> Type or paste a numeric ID, <code>@username</code>, or link",
        "• <b>Picker:</b> Tap a button on the keyboard below",
        "• <b>Direct Share:</b> Share/paste an ID from <b>PRIME GHOST ID BOT</b>",
        "",
        "<i>Selection alone does not grant access — your account's real MTProto access is verified next.</i>",
    ])
    return "\n".join(lines)


def _normalize_requested_peer(peer: Any) -> Tuple[Optional[str], str, str]:
    """Extract `(normalized_id_str, kind_hint, title)` from a RequestedPeer* or Peer* object."""
    if peer is None:
        return None, "", ""

    # RequestedPeerUser / PeerUser
    uid = getattr(peer, "user_id", None)
    if uid is not None:
        fn = (getattr(peer, "first_name", None) or "").strip()
        ln = (getattr(peer, "last_name", None) or "").strip()
        uname = (getattr(peer, "username", None) or "").strip()
        title = " ".join(x for x in (fn, ln) if x).strip() or (f"@{uname}" if uname else str(uid))
        return str(int(uid)), "user", title

    # RequestedPeerChannel / PeerChannel -> always -100 prefix
    chid = getattr(peer, "channel_id", None)
    if chid is not None:
        title = (getattr(peer, "title", None) or getattr(peer, "username", None) or str(chid)).strip()
        return f"-100{int(chid)}", "channel", title

    # RequestedPeerChat / PeerChat -> basic group negative ID
    cid = getattr(peer, "chat_id", None)
    if cid is not None:
        title = (getattr(peer, "title", None) or str(cid)).strip()
        return f"-{abs(int(cid))}", "group", title

    return None, "", ""


def parse_manual_or_shared_id(text: str) -> Optional[Dict[str, str]]:
    """Parse manual numeric ID, @username, link, or PRIME GHOST ID BOT shared text."""
    raw = (text or "").strip()
    if not raw:
        return None

    # 1) Direct share from PRIME GHOST ID BOT text
    gm = _GHOST_ID_RE.search(raw)
    if gm:
        uid_str = gm.group(1).strip()
        hint = ""
        low = raw.lower()
        if "bot id" in low:
            hint = "bot"
        elif "forum id" in low:
            hint = "forum"
        elif "channel id" in low:
            hint = "channel"
        elif "group id" in low:
            hint = "group"
        elif "user id" in low:
            hint = "user"
        return {"id": uid_str, "kind_hint": hint, "source": "ghost_text", "title": ""}

    # 2) Pure numeric ID (positive user/bot ID or negative group/channel ID)
    if re.fullmatch(r"-?\d{5,20}", raw):
        return {"id": raw, "kind_hint": "", "source": "manual", "title": ""}

    # 3) tg://openmessage?user_id=...
    m = _TG_OPENMSG_RE.search(raw)
    if m:
        return {"id": m.group(1), "kind_hint": "user", "source": "manual", "title": ""}

    # 4) tg://privatepost?channel=...
    m = _TG_PRIVPOST_RE.search(raw)
    if m:
        return {"id": f"-100{m.group(1)}", "kind_hint": "channel", "source": "manual", "title": ""}

    # 5) t.me/c/<id>/...
    m = _TME_PRIVATE_RE.search(raw)
    if m:
        return {"id": f"-100{m.group(1)}", "kind_hint": "", "source": "manual", "title": ""}

    # 6) t.me/<username>/...
    m = _TME_PUBLIC_RE.search(raw)
    if m and m.group(1).lower() not in ("c", "joinchat", "addstickers", "share", "proxy", "socks", "iv"):
        return {"id": f"@{m.group(1)}", "kind_hint": "", "source": "manual", "title": ""}

    # 7) @username
    if re.fullmatch(r"@[a-zA-Z_][a-zA-Z0-9_]{3,}", raw):
        return {"id": raw, "kind_hint": "", "source": "manual", "title": ""}

    # 8) Plain username (only if no spaces)
    if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{4,31}", raw):
        return {"id": f"@{raw}", "kind_hint": "", "source": "manual", "title": ""}

    return None


def is_picker_service_message(event_or_msg: Any) -> bool:
    """Return True if the Telethon event/message carries a Telegram picker response."""
    msg = getattr(event_or_msg, "message", event_or_msg)
    action = getattr(msg, "action", None)
    if action is None:
        return False
    cls_name = type(action).__name__
    return cls_name in ("MessageActionRequestedPeerSentMe", "MessageActionRequestedPeer")


def extract_id_from_event(event: Any) -> Optional[Dict[str, str]]:
    """Extract a target ID from ANY Universal ID Input event:
    - Telegram Picker (`MessageActionRequestedPeerSentMe` / `MessageActionRequestedPeer`)
    - Forwarded message (e.g., from user, bot, group, channel)
    - PRIME GHOST ID BOT shared text
    - Manual numeric ID, `@username`, or link

    Returns dict: `{"id": str, "kind_hint": str, "source": str, "title": str}` or `None`.
    """
    msg = getattr(event, "message", event)

    # 1) Native Telegram Picker response
    action = getattr(msg, "action", None)
    if action is not None and type(action).__name__ in (
        "MessageActionRequestedPeerSentMe",
        "MessageActionRequestedPeer",
    ):
        peers = getattr(action, "peers", None) or []
        if peers:
            btn_id = int(getattr(action, "button_id", 0) or 0)
            norm_id, peer_kind, title = _normalize_requested_peer(peers[0])
            if norm_id:
                kind_hint = PICKER_LABELS.get(btn_id, peer_kind)
                return {
                    "id": norm_id,
                    "kind_hint": kind_hint,
                    "source": "picker",
                    "title": title,
                }

    # 2) Text input (manual OR PRIME GHOST ID BOT share)
    txt = (getattr(msg, "raw_text", None) or getattr(msg, "text", None) or "").strip()
    if txt:
        parsed = parse_manual_or_shared_id(txt)
        if parsed is not None:
            return parsed

    # 3) Forwarded message fallback (when no text matched an ID)
    fwd = getattr(msg, "fwd_from", None)
    if fwd is not None:
        from_id = getattr(fwd, "from_id", None)
        if from_id is not None:
            norm_id, peer_kind, title = _normalize_requested_peer(from_id)
            if norm_id:
                return {
                    "id": norm_id,
                    "kind_hint": peer_kind,
                    "source": "forward",
                    "title": getattr(fwd, "from_name", "") or title,
                }

    return None


def detect_entity_type(entity: Any) -> Tuple[str, bool, str]:
    """Automatically detect `(kind, is_forum, title)` for ANY Telegram entity.

    `kind` is one of: ``'forum'``, ``'channel'``, ``'group'``, ``'bot'``, ``'user'``.
    """
    if isinstance(entity, types.User):
        fn = (getattr(entity, "first_name", None) or "").strip()
        ln = (getattr(entity, "last_name", None) or "").strip()
        uname = (getattr(entity, "username", None) or "").strip()
        title = " ".join(x for x in (fn, ln) if x).strip() or (f"@{uname}" if uname else str(entity.id))
        if getattr(entity, "bot", False):
            return "bot", False, title
        return "user", False, title

    title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(getattr(entity, "id", "Chat"))
    is_forum = bool(getattr(entity, "forum", False))
    if is_forum:
        return "forum", True, title
    if isinstance(entity, types.Channel) and getattr(entity, "broadcast", False):
        return "channel", False, title
    return "group", False, title


def normalize_entity_id(entity: Any, fallback_ref: str = "") -> str:
    """Return canonical Telegram numeric ID string for a resolved entity."""
    if isinstance(entity, types.Channel):
        eid = int(entity.id)
        return str(eid) if str(eid).startswith("-100") else f"-100{eid}"
    if isinstance(entity, types.Chat):
        return f"-{abs(int(entity.id))}"
    if isinstance(entity, types.User):
        return str(int(entity.id))
    return str(fallback_ref)


def check_clone_compatibility(src_kind: str, dst_kind: str) -> Tuple[bool, str]:
    """Validate whether a source -> destination entity type combination is supported.

    Returns `(supported, note_or_error)`.
    """
    s = (src_kind or "").lower()
    d = (dst_kind or "").lower()

    valid_src = {"channel", "group", "forum", "user", "bot"}
    valid_dst = {"channel", "group", "forum"}

    if s not in valid_src:
        return False, f"Unsupported source entity type: <code>{html.escape(s or 'unknown')}</code>."

    if d in ("bot", "user"):
        return (
            False,
            f"Cannot use a <b>{d.upper()}</b> as a Clone destination. "
            "Choose a <b>Channel</b>, <b>Group</b>, or <b>Forum</b> where the bot is an Admin.",
        )

    if d not in valid_dst:
        return False, f"Unsupported destination entity type: <code>{html.escape(d or 'unknown')}</code>."

    if s == "forum" and d == "forum":
        return True, "Forum → Forum: topics will be mapped and preserved automatically."
    if s == "forum" and d in ("channel", "group"):
        return True, f"Forum → {d.title()}: destination is not a forum, so topic posts will be flattened."
    if s in ("user", "bot"):
        return (
            True,
            f"{s.title()} DM → {d.title()}: supported only for messages accessible to your logged-in account.",
        )
    return True, f"{s.title()} → {d.title()}: fully supported."


async def verify_source_access(
    uclient: Any,
    bot_client: Any,
    chat_ref: str,
    resolve_fn: Any,
) -> Dict[str, Any]:
    """Resolve a source entity and verify actual MTProto message-reading access.

    Never claims that an ID alone grants access to private/restricted history.
    """
    ref_str = str(chat_ref).strip()
    ref_for_lookup: Any = int(ref_str) if re.fullmatch(r"-?\d+", ref_str) else ref_str

    entity = None
    used_client = None
    last_err = ""

    # Try user session first (needed for private groups/channels/user DMs/bot DMs)
    candidates = []
    if uclient is not None:
        candidates.append(("user_session", uclient))
    if bot_client is not None:
        candidates.append(("bot", bot_client))

    for client_label, cl in candidates:
        try:
            ent = await resolve_fn(cl, ref_for_lookup)
            if ent is not None:
                entity = ent
                used_client = cl
                break
        except errors.FloodWaitError as fw:
            last_err = f"Telegram FloodWait ({getattr(fw, 'seconds', '?')}s). Try again shortly."
            break
        except Exception as exc:
            last_err = f"{type(exc).__name__}"

    if entity is None or used_client is None:
        detail = f" ({html.escape(last_err)})" if last_err else ""
        return {
            "ok": False,
            "error": (
                "Cannot access this source with the connected account"
                f"{detail}.\n"
                "An ID alone does not grant access to private conversations — "
                "ensure your logged-in Telegram account can open this chat (or has existing chat history with this user/bot)."
            ),
        }

    kind, is_forum, title = detect_entity_type(entity)
    norm_id = normalize_entity_id(entity, ref_str)

    # Verify actual message-reading permission via a lightweight 1-message read
    can_read = False
    has_messages = False
    read_err = ""
    try:
        async for _m in used_client.iter_messages(entity, limit=1):
            has_messages = True
            can_read = True
            break
        # Empty history without exception still means read call succeeded
        if not read_err:
            can_read = True
    except errors.ChannelPrivateError:
        read_err = "This channel/group is private and your connected account is not a member (or was banned)."
    except errors.ChatAdminRequiredError:
        read_err = "Administrator privileges are required to read this chat."
    except errors.UserIsBlockedError:
        read_err = "This user/bot is blocked."
    except errors.FloodWaitError as fw:
        read_err = f"Telegram FloodWait ({getattr(fw, 'seconds', '?')}s) while verifying read access."
    except Exception as exc:
        read_err = f"Message history is not readable ({type(exc).__name__})."

    if not can_read:
        return {
            "ok": False,
            "entity": entity,
            "kind": kind,
            "is_forum": is_forum,
            "title": title,
            "id": norm_id,
            "error": read_err or "Connected account lacks message-reading permission for this chat.",
        }

    return {
        "ok": True,
        "entity": entity,
        "client": used_client,
        "kind": kind,
        "is_forum": is_forum,
        "title": title,
        "id": norm_id,
        "has_messages": has_messages,
        "via": "user_session" if used_client is uclient else "bot",
    }
