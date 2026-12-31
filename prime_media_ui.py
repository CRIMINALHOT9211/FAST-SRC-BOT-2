"""PRIME GHOST media service: global (admin-controlled) Video/PDF settings, their
Telegram menus and Help texts, saved bulk destinations and the bulk duplicate ledger.

Imported once by bot.py (see "PRIME GHOST MEDIA INTEGRATION"). Button objects, the admin
check and channel validation are injected, so this module has no Telethon dependency.
New tables only (pg_*) - existing tables are never touched.
"""

import asyncio
import html
import os
import re
import sqlite3
import time
import uuid

import prime_pdf_watermark as pdfwm
import prime_video_engine as video

DEFAULTS = {
    "video_on": "0",
    "intro_on": "0", "intro_path": "", "intro_secs": "3",
    "outro_on": "0", "outro_path": "", "outro_secs": "3",
    "trim_start": "0", "trim_end": "0",
    "wm_on": "0", "wm_text": "", "wm_motion": "bounce", "wm_pos": "BR", "wm_opacity": "70",
    "wm_rotate": "0", "wm_speed": "medium", "wm_size": "25", "enc_mode": "fast",
    "pdf_on": "0", "pdf_text": "", "pdf_url": "", "pdf_color": "#25D366",
}
CHOICES = {
    "wm_motion": ("bounce", "corners", "scroll", "static"),
    "wm_pos": ("TL", "TC", "TR", "CC", "BL", "BC", "BR"),
    "wm_speed": ("slow", "medium", "fast"),
    "enc_mode": ("fast", "quality"),
}
NUMBERS = {  # key: (min, max, label)
    "intro_secs": (1, 60, "Intro duration (seconds)"), "outro_secs": (1, 60, "Outro duration (seconds)"),
    "trim_start": (0, 3600, "Seconds to cut from the START (0 = off)"),
    "trim_end": (0, 3600, "Seconds to cut from the END (0 = off)"),
    "wm_opacity": (5, 100, "Watermark opacity %"), "wm_rotate": (-180, 180, "Tilt angle in degrees"),
    "wm_size": (5, 90, "Watermark width (% of video width)"),
}
MAX_MEDIA_BYTES = 20 * 1024 * 1024
_MIME_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "video/mp4": ".mp4"}
_VIDEO_EXT = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv")

HELP = {
    "video": ("🎬 Video Tools",
              "Changes are applied to videos saved through the bot while <b>Processing</b> is ON.\n"
              "Order: cut start/end → watermark on the video → add intro and outro.\n"
              "• Intro / Outro: JPG, PNG, GIF or MP4, max 20 MB.\n"
              "• Trim: exact seconds, e.g. Start 5 removes the first 5 seconds.\n"
              "• Watermark: bounce, corners, scroll or static; tilt and opacity are adjustable.\n"
              "Processing re-encodes the video, so long videos can take a long time on a small server.\n"
              "Encoding <b>fast</b> is quicker; <b>quality</b> is slower with a better picture."),
    "pdf": ("📄 PDF Tools",
            "Adds a coloured strip with your text on top of <b>every page</b>; tapping it opens your link.\n"
            "Example: text <code>Join @InfinityPrimeVault</code>, link <code>https://t.me/InfinityPrimeVault</code>, "
            "colour <code>#FF0100</code>.\nEnglish/Latin letters only (no emoji or Hindi)."),
    "dest": ("📢 Saved Channels",
             "Channels saved here appear as buttons in Bulk Save. The bot must be an admin with "
             "post permission. A channel ID looks like <code>-1001234567890</code>."),
    "bulk": ("📦 Bulk Save",
             "Send the First link, then the Last link, pick a destination and press <b>START SAVE</b>. "
             "No scan runs first. Deleted posts and posts already sent to that destination are counted "
             "separately. Turn <b>Skip duplicates</b> OFF to send them again."),
    "cap": ("📝 Caption Editor", "Edit captions: remove or replace words and lines, protect safe words, "
            "add prefix/suffix. Example: replace <code>OldName -&gt; NewName</code>."),
    "thumb": ("🖼 Thumbnail", "Choose an automatic or custom cover for videos and an optional text "
              "watermark on that cover. Send a photo when the bot asks for a custom thumbnail."),
    "btn": ("🔘 Inline Buttons", "Add link buttons under saved posts. Give a label and a URL such as "
            "<code>https://t.me/yourchannel</code>."),
    "rules": ("🧹 Remove / Replace", "Rules that delete or swap words and whole lines in captions. "
              "Example: <code>old line -&gt; new line</code>."),
    "affix": ("↕️ Prefix / Suffix", "Text added above (prefix) or below (suffix) every caption. "
              "You can keep several slots and attach links to words."),
    "filters": ("🧩 Filters & Formats", "Choose which message types the editing rules apply to and how "
                "text is formatted."),
    "rename": ("✏️ Rename / Files", "Filename suffix, word cleaner, Always-MP4, size limit, custom video "
               "and PDF thumbnails and the PDF cover page used by Private Save."),
    "gen": ("🎛 General", "Master switches for captions, thumbnail watermark and buttons. OFF keeps "
            "your configuration but stops applying it."),
}


class MediaError(Exception):
    pass


def kind_of(message):
    """'video' / 'pdf' for files we can process, else None (GIFs, stickers, round videos skipped)."""
    doc = getattr(getattr(message, "media", None), "document", None)
    if doc is None:
        return None
    attrs = getattr(doc, "attributes", None) or []
    names = {type(a).__name__ for a in attrs}
    if "DocumentAttributeAnimated" in names or "DocumentAttributeSticker" in names:
        return None
    if any(getattr(a, "round_message", False) for a in attrs):
        return None
    mime = str(getattr(doc, "mime_type", "") or "").lower()
    fname = next((str(a.file_name) for a in attrs if getattr(a, "file_name", None)), "").lower()
    if mime == "application/pdf" or fname.endswith(".pdf"):
        return "pdf"
    if mime.startswith("video/") or fname.endswith(_VIDEO_EXT):
        return "video"
    return None


class MediaService:
    def __init__(self, db_path, base_dir, button, is_admin, check_channel, font_provider=None):
        self.db_path = db_path
        self.media_dir = os.path.join(base_dir, "media_assets")
        self.button = button              # button(text, callback_data_str, style)
        self.is_admin = is_admin
        self.check_channel = check_channel          # async (int) -> (entity, error)
        self.font_provider = font_provider
        self._ready = False
        self._cache = None

    # ------------------------------------------------------------ storage
    def _sql(self, query, args=()):
        con = sqlite3.connect(self.db_path, timeout=15)
        try:
            with con:
                if not self._ready:
                    con.execute("CREATE TABLE IF NOT EXISTS pg_global_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    con.execute("CREATE TABLE IF NOT EXISTS pg_saved_destinations (chat_id INTEGER PRIMARY KEY, "
                                "title TEXT NOT NULL, added_by INTEGER NOT NULL, added_at REAL NOT NULL)")
                    con.execute("CREATE TABLE IF NOT EXISTS pg_bulk_sent (dest_key TEXT NOT NULL, source TEXT NOT NULL, "
                                "msg_id INTEGER NOT NULL, ts REAL NOT NULL, PRIMARY KEY (dest_key, source, msg_id))")
                    self._ready = True
                return con.execute(query, args).fetchall()
        finally:
            con.close()

    def settings(self):
        if self._cache is None:
            data = dict(DEFAULTS)
            data.update(dict(self._sql("SELECT key, value FROM pg_global_settings")))
            self._cache = data
        return self._cache

    def set(self, key, value):
        if key not in DEFAULTS:
            raise KeyError(key)
        self._sql("INSERT INTO pg_global_settings (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        self._cache = None

    def on(self, key):
        return self.settings()[key] == "1"

    # saved destinations
    def destinations(self):
        return self._sql("SELECT chat_id, title FROM pg_saved_destinations ORDER BY added_at")

    def save_destination(self, chat_id, title, uid):
        self._sql("INSERT INTO pg_saved_destinations (chat_id, title, added_by, added_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
                  (int(chat_id), str(title)[:100], int(uid), time.time()))

    def delete_destination(self, chat_id):
        self._sql("DELETE FROM pg_saved_destinations WHERE chat_id=?", (int(chat_id),))

    # duplicate ledger
    def sent_ids(self, dest_key, source, ids):
        found = set()
        for i in range(0, len(ids), 500):
            part = list(ids[i:i + 500])
            marks = ",".join("?" * len(part))
            found.update(r[0] for r in self._sql(
                f"SELECT msg_id FROM pg_bulk_sent WHERE dest_key=? AND source=? AND msg_id IN ({marks})",
                (dest_key, str(source), *part)))
        return found

    def mark_sent(self, dest_key, source, msg_id):
        self._sql("INSERT OR IGNORE INTO pg_bulk_sent VALUES (?,?,?,?)",
                  (dest_key, str(source), int(msg_id), time.time()))

    # ------------------------------------------------------------ processing
    def video_active(self):
        s = self.settings()
        return s["video_on"] == "1" and (
            s["intro_on"] == "1" or s["outro_on"] == "1" or float(s["trim_start"]) > 0
            or float(s["trim_end"]) > 0 or (s["wm_on"] == "1" and bool(s["wm_text"].strip())))

    def pdf_active(self):
        s = self.settings()
        return s["pdf_on"] == "1" and bool(s["pdf_text"].strip())

    def needs(self, message):
        kind = kind_of(message)
        if (kind == "video" and self.video_active()) or (kind == "pdf" and self.pdf_active()):
            return kind
        return None

    async def process(self, path, kind, cancel_checker=None, on_progress=None):
        """-> processed file path (own sub-folder, same base name) or `path` when not needed.
        Raises MediaError; the caller must then NOT upload anything."""
        s = dict(self.settings())
        loop = asyncio.get_running_loop()
        if kind == "video" and self.video_active():
            cfg = dict(s)
            for key in ("intro_on", "outro_on", "wm_on"):
                cfg[key] = s[key] == "1"
            for key in ("wm_opacity", "wm_rotate", "wm_size"):
                cfg[key] = int(float(s[key]))
            cfg["wm_pos"] = s["wm_pos"]
            font = None
            if cfg["wm_on"] and self.font_provider:
                font = await loop.run_in_executor(None, self.font_provider)
            try:
                return await video.process_video(path, cfg, font, cancel_checker, on_progress)
            except video.VideoProcessingError as e:
                raise MediaError(f"video processing: {e}") from e
        if kind == "pdf" and self.pdf_active():
            folder = os.path.join(os.path.dirname(os.path.abspath(path)), "pgp_" + uuid.uuid4().hex[:10])
            os.makedirs(folder)
            out = os.path.join(folder, os.path.basename(path))
            if not out.lower().endswith(".pdf"):
                out += ".pdf"
            try:
                await loop.run_in_executor(
                    None, pdfwm.apply_watermark, path, out, s["pdf_text"], s["pdf_url"], s["pdf_color"])
            except Exception as e:
                if os.path.exists(out):
                    os.remove(out)
                os.rmdir(folder)
                raise MediaError(f"PDF watermark: {type(e).__name__}: {str(e)[:120]}") from e
            return out
        return path

    # ------------------------------------------------------------ menus
    def _tog(self, label, key, screen):
        state = self.on(key)
        return self.button(f"{label}: {'🟢 ON' if state else '🔴 OFF'}",
                           f"pm:t:{key}:{0 if state else 1}:{screen}", "success" if state else "danger")

    def _help(self, cat, screen, is_open):
        return self.button("❓ Help ✖" if is_open else "❓ Help",
                           f"pm:{screen}:{0 if is_open else 1}", "success" if is_open else "primary")

    @staticmethod
    def help_block(cat):
        title, body = HELP[cat]
        return f"\n\n<blockquote expandable><b>{title}</b>\n{body}</blockquote>"

    def video_menu(self, help_open=False):
        s, b = self.settings(), self.button
        file_state = lambda k: "✅ set" if s[k] and os.path.isfile(s[k]) else "— none"
        text = ("🎬 <b>VIDEO TOOLS</b> (applies to all users)\n━━━━━━━━━━━━━━━━━━\n"
                f"Intro: {file_state('intro_path')} · {s['intro_secs']}s\n"
                f"Outro: {file_state('outro_path')} · {s['outro_secs']}s\n"
                f"Trim: start {s['trim_start']}s · end {s['trim_end']}s\n"
                f"Watermark: <code>{html.escape(s['wm_text']) or '—'}</code>\n"
                f"{s['wm_motion']} · {s['wm_speed']} · {s['wm_pos']} · opacity {s['wm_opacity']}% · "
                f"tilt {s['wm_rotate']}° · size {s['wm_size']}%")
        rows = [[self._tog("⚡ Processing", "video_on", "v")]]
        for key, label in (("intro", "Intro"), ("outro", "Outro")):
            rows.append([self._tog(f"🎞 {label}", key + "_on", "v"), b(f"⏱ {label} secs", f"pm:in:{key}_secs", "primary")])
            rows.append([b(f"📤 Upload {label}", f"pm:up:{key}", "primary"), b(f"🗑 Delete {label}", f"pm:del:{key}", "danger")])
        rows += [
            [b("✂️ Trim start", "pm:in:trim_start", "primary"), b("✂️ Trim end", "pm:in:trim_end", "primary")],
            [self._tog("💧 Watermark", "wm_on", "v"), b("✏️ WM text", "pm:in:wm_text", "primary")],
            [b(f"🌀 {s['wm_motion']}", "pm:cyc:wm_motion", "primary"), b(f"📍 {s['wm_pos']}", "pm:cyc:wm_pos", "primary")],
            [b(f"🚀 {s['wm_speed']}", "pm:cyc:wm_speed", "primary"), b("🌫 Opacity", "pm:in:wm_opacity", "primary")],
            [b(f"⚡ Encoding: {s['enc_mode']}", "pm:cyc:enc_mode", "primary")],
            [b("🔄 Rotation", "pm:in:wm_rotate", "primary"), b("📏 Size", "pm:in:wm_size", "primary")],
            [b("💾 Save", "pm:save:v", "success"), b("♻️ Reset", "pm:rst:v", "danger")],
            [self._help("video", "v", help_open), b("🔙 Settings", "ed:menu", "primary")],
        ]
        return (text + (self.help_block("video") if help_open else "")), rows

    def pdf_menu(self, help_open=False):
        s, b = self.settings(), self.button
        text = ("📄 <b>PDF TOOLS</b> (applies to all users)\n━━━━━━━━━━━━━━━━━━\n"
                f"Text: <code>{html.escape(s['pdf_text']) or '—'}</code>\n"
                f"Link: <code>{html.escape(s['pdf_url']) or '—'}</code>\n"
                f"Colour: <code>{s['pdf_color']}</code> (white text)")
        rows = [[self._tog("💧 PDF Watermark", "pdf_on", "p")],
                [b("✏️ Text", "pm:in:pdf_text", "primary"), b("🔗 Link", "pm:in:pdf_url", "primary")]]
        swatches = [b(("✔️ " if s["pdf_color"].upper() == code else "") + name, f"pm:col:{code[1:]}",
                      "success" if s["pdf_color"].upper() == code else "primary") for code, name in pdfwm.PRESETS]
        rows += [swatches[i:i + 2] for i in range(0, len(swatches), 2)]
        rows += [[b("🎨 Custom HEX", "pm:in:pdf_color", "primary"), b("🗑 Clear link", "pm:clr:pdf_url", "danger")],
                 [b("💾 Save", "pm:save:p", "success"), b("♻️ Reset", "pm:rst:p", "danger")],
                 [self._help("pdf", "p", help_open), b("🔙 Settings", "ed:menu", "primary")]]
        return (text + (self.help_block("pdf") if help_open else "")), rows

    def dest_menu(self, help_open=False):
        b, items = self.button, self.destinations()
        text = "📢 <b>SAVED BULK CHANNELS</b>\n━━━━━━━━━━━━━━━━━━\n" + (
            "\n".join(f"• {html.escape(t)} <code>{c}</code>" for c, t in items) or "No channels saved yet.")
        rows = [[b(f"🗑 {t[:28]}", f"pm:ddel:{c}", "danger")] for c, t in items]
        rows += [[b("➕ Add channel", "pm:dadd", "success"), self._help("dest", "d", help_open)],
                 [b("🔙 Settings", "ed:menu", "primary")]]
        return (text + (self.help_block("dest") if help_open else "")), rows

    def help_menu(self, open_cat=""):
        b = self.button
        buttons = [b(title, f"pm:help:{'-' if cat == open_cat else cat}",
                     "success" if cat == open_cat else "primary") for cat, (title, _) in HELP.items()]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([b("🔙 Settings", "ed:menu", "primary")])
        text = "❓ <b>HELP</b>\nTap a topic to open it; tap again to close."
        return text + (self.help_block(open_cat) if open_cat in HELP else ""), rows

    def _screen(self, name, help_open=False):
        return {"v": self.video_menu, "p": self.pdf_menu, "d": self.dest_menu}[name](help_open)

    # ------------------------------------------------------------ callbacks
    def dispatch(self, uid, data):
        """data = callback data starting 'pm:'. -> (text, rows, toast, wizard) ; text None = alert only."""
        parts = data.split(":")
        act, args = parts[1], parts[2:]
        if act == "help":
            return (*self.help_menu(args[0] if args else ""), "", None)
        if not self.is_admin(uid):
            return None, None, "Admin only.", None
        toast = ""
        if act in ("v", "p", "d"):
            return (*self._screen(act, bool(args and args[0] == "1")), "", None)
        if act == "t":
            self.set(args[0], args[1])
            if args[0] == "wm_on" and args[1] == "1" and not self.settings()["wm_text"]:
                toast = "Set the watermark text too."
            if args[0] == "pdf_on" and args[1] == "1" and not self.settings()["pdf_text"]:
                toast = "Set the watermark text too."
            if args[0] in ("intro_on", "outro_on") and args[1] == "1" and not self.settings()[args[0][:5] + "_path"]:
                self.set(args[0], "0")
                toast = "Upload the media first."
            return (*self._screen(args[2]), toast, None)
        if act == "cyc":
            options = CHOICES[args[0]]
            current = self.settings()[args[0]]
            index = options.index(current) if current in options else -1
            self.set(args[0], options[(index + 1) % len(options)])
            return (*self.video_menu(), "", None)
        if act == "col":
            self.set("pdf_color", "#" + args[0])
            return (*self.pdf_menu(), "✅ Colour saved", None)
        if act == "clr" and args[0] == "pdf_url":
            self.set("pdf_url", "")
            return (*self.pdf_menu(), "Link removed", None)
        if act == "save":
            return (*self._screen(args[0]), "✅ Settings saved (changes save instantly)", None)
        if act == "rst":
            rows = [[self.button("✅ Yes, reset", f"pm:rsty:{args[0]}", "danger"),
                     self.button("❌ No", f"pm:{args[0]}", "primary")]]
            what = "video (including uploaded intro/outro)" if args[0] == "v" else "PDF watermark"
            return f"♻️ Reset all {what} settings?", rows, "", None
        if act == "rsty":
            keys = [k for k in DEFAULTS if k.startswith("pdf_") == (args[0] == "p")]
            if args[0] == "v":
                self.delete_media("intro")
                self.delete_media("outro")
            for key in keys:
                self.set(key, DEFAULTS[key])
            return (*self._screen(args[0]), "✅ Reset", None)
        if act == "del":
            self.delete_media(args[0])
            return (*self.video_menu(), "🗑 Deleted", None)
        if act == "ddel":
            self.delete_destination(int(args[0]))
            return (*self.dest_menu(), "🗑 Removed", None)

        back = [[self.button("❌ Cancel", "pm:v" if act in ("in", "up") else "pm:d", "danger")]]
        if act == "in":
            key = args[0]
            if key.startswith("pdf_"):
                back = [[self.button("❌ Cancel", "pm:p", "danger")]]
            if key in NUMBERS:
                low, high, label = NUMBERS[key]
                prompt = f"✏️ {label}\nSend a number from {low} to {high}."
            else:
                prompt = {"wm_text": "✏️ Send the video watermark text (max 60 characters).",
                          "pdf_text": "✏️ Send the PDF watermark text (max 80 characters).",
                          "pdf_url": "🔗 Send the link, e.g. <code>https://t.me/yourchannel</code>",
                          "pdf_color": "🎨 Send a HEX colour, e.g. <code>#FF0100</code>"}[key]
            return prompt, back, "", {"key": key}
        if act == "up":
            return ("📤 Send the media now: <b>JPG, PNG, GIF or MP4</b>, max 20 MB.", back, "",
                    {"key": "upload", "slot": args[0]})
        if act == "dadd":
            return "📢 Send the channel ID, e.g. <code>-1001234567890</code>", back, "", {"key": "dest"}
        return None, None, "Unknown action.", None

    def delete_media(self, slot):
        path = self.settings()[slot + "_path"]
        if path and os.path.isfile(path):
            os.remove(path)
        self.set(slot + "_path", "")
        self.set(slot + "_on", "0")

    # ------------------------------------------------------------ text / media input
    async def handle_input(self, uid, wizard, message):
        """-> (ok, text, rows). ok=False keeps the wizard open so the admin can retry."""
        key = wizard.get("key")
        if not self.is_admin(uid):
            return True, "Admin only.", None
        text = (getattr(message, "raw_text", "") or "").strip()
        if key == "upload":
            return await self._handle_upload(wizard["slot"], message)
        if key == "dest":
            try:
                chat_id = int(text)
            except ValueError:
                return False, "❌ Send a numeric channel ID.", None
            entity, error = await self.check_channel(chat_id)
            if error:
                return False, f"❌ {html.escape(error)}", None
            self.save_destination(chat_id, getattr(entity, "title", "") or str(chat_id), uid)
            return (True, *self.dest_menu())
        if key in NUMBERS:
            low, high, _ = NUMBERS[key]
            try:
                number = float(text)
                if not low <= number <= high:
                    raise ValueError
            except ValueError:
                return False, f"❌ Send a number from {low} to {high}.", None
            self.set(key, f"{number:g}")
            return (True, *self.video_menu())
        if not text:
            return False, "❌ Send text.", None
        if key == "wm_text":
            if len(text) > 60 or "\n" in text:
                return False, "❌ One line, max 60 characters.", None
            self.set(key, text)
            return (True, *self.video_menu())
        if key == "pdf_text":
            if len(text) > 80 or "\n" in text:
                return False, "❌ One line, max 80 characters.", None
            bad = pdfwm.unsupported_chars(text)
            if bad:
                return False, f"❌ The PDF font cannot draw: {html.escape(bad)}", None
        elif key == "pdf_url":
            if not re.match(r"^(https?://|tg://)\S+$", text) or not text.isascii():
                return False, "❌ Link must start with https://, http:// or tg://", None
        elif key == "pdf_color":
            match = re.fullmatch(r"#?([0-9A-Fa-f]{6})", text)
            if not match:
                return False, "❌ Use 6 HEX digits, e.g. #FF0100", None
            text = "#" + match.group(1).upper()
        else:
            return True, "Expired.", None
        self.set(key, text)
        return (True, *self.pdf_menu())

    async def _handle_upload(self, slot, message):
        doc = getattr(getattr(message, "media", None), "document", None)
        if getattr(message, "photo", None):
            ext, size = ".jpg", 0
        elif doc is not None:
            ext = _MIME_EXT.get(str(getattr(doc, "mime_type", "")).lower())
            size = int(getattr(doc, "size", 0) or 0)
        else:
            ext, size = None, 0
        if not ext:
            return False, "❌ Unsupported. Send a JPG, PNG, GIF or MP4 file.", None
        if size > MAX_MEDIA_BYTES:
            return False, "❌ File is larger than 20 MB.", None
        os.makedirs(self.media_dir, exist_ok=True)
        path = os.path.abspath(os.path.join(self.media_dir, f"{slot}_{uuid.uuid4().hex[:8]}{ext}"))
        try:
            saved = await message.download_media(file=path)
            if not saved or os.path.getsize(path) > MAX_MEDIA_BYTES:
                raise MediaError("download failed or too large")
            info = await video.probe(path)
            if not info["width"]:
                raise MediaError("not a readable picture/video")
        except Exception as e:
            if os.path.exists(path):
                os.remove(path)
            return False, f"❌ Could not use that file: {html.escape(str(e)[:120])}", None
        old = self.settings()[slot + "_path"]
        if old and old != path and os.path.isfile(old):
            os.remove(old)
        self.set(slot + "_path", path)
        self.set(slot + "_on", "1")
        return (True, *self.video_menu())
