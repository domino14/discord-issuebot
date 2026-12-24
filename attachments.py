"""Turns attachments into content Claude can read: screenshots, text files, emails.

Images become image blocks. Text files (including the message.txt Discord makes from a
long paste) and saved emails (.eml) become text. Images inside an email are included too.
The email helpers here are shared with email_intake.py.
"""

from __future__ import annotations

import base64
import email
import email.policy
import html
import io
import re
from email.message import EmailMessage
from email.utils import parseaddr

import discord

try:  # optional: shrinks big phone photos, fixes their rotation, converts odd formats
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}  # what the API accepts
MAX_IMAGES = 4  # per request; each costs at most ~4.8K input tokens on Haiku 5.5
MAX_IMAGE_BYTES = 3_750_000  # base64 of this stays under the API's 5 MB per-image limit
MAX_DOWNLOAD_BYTES = 30_000_000 if Image else MAX_IMAGE_BYTES  # Pillow can shrink bigger ones
MAX_EDGE = 2576  # the model's largest useful image side; bigger is downscaled anyway
MIN_EMAIL_PIXELS = 200 * 200  # smaller images in emails are signature logos and icons
MIN_EMAIL_BYTES = 4_000  # the same filter when Pillow isn't installed
MAX_FILE_BYTES = 2_000_000  # text and email files
MAX_TEXT_CHARS = 20_000  # per file, after extraction
TEXT_SUFFIXES = (".txt", ".log", ".md", ".json", ".csv")
EMAIL_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def clip(text: str) -> str:
    text = text.strip()
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n[... cut, {len(text) - MAX_TEXT_CHARS:,} more characters]"


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    return re.sub(r"\n{3,}", "\n\n", text)


def redact(text: str) -> str:
    """Bug reports end up in public issues: keep reporters' email addresses out of them."""
    return EMAIL_ADDRESS.sub("[email address]", text)


def sender_name(value: str) -> str:
    name, addr = parseaddr(value or "")
    return name or (addr.split("@")[0] if addr else "unknown sender")


def parse_bytes(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=email.policy.default)


def body_text(msg: EmailMessage) -> str:
    """The message's own body (plain text preferred), without its attachments."""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        body = part.get_content()
    except (LookupError, ValueError):
        body = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        body = _html_to_text(body)
    return body.strip()


def headline(msg: EmailMessage) -> str:
    head = [f"From: {sender_name(str(msg['From'] or ''))}"]
    head += [f"{h}: {msg[h]}" for h in ("Date", "Subject") if msg[h]]
    return "\n".join(head)


def attached_emails(msg: EmailMessage) -> list[EmailMessage]:
    """Emails attached to this one, e.g. by "forward as attachment" (one level deep)."""
    out = []
    for part in msg.walk():
        if part is not msg and part.get_content_type() == "message/rfc822":
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) else inner
            if isinstance(inner, EmailMessage):
                out.append(inner)
    return out


def email_images(msg: EmailMessage) -> list[tuple[str, str, bytes]]:
    """Every image anywhere in the email, attached emails included: (filename, type, bytes)."""
    out = []
    for part in msg.walk():
        if part.get_content_maintype() == "image":
            data = part.get_payload(decode=True)
            if data:
                out.append((part.get_filename() or "inline image", part.get_content_type(), data))
    return out


def parse_email(raw: bytes) -> tuple[str, list[tuple[str, str, bytes]]]:
    """For an .eml file: returns (readable text, images)."""
    root = parse_bytes(raw)
    texts = [f"Email:\n{headline(root)}\n\n{body_text(root)}"]
    texts += [f"Forwarded email inside it:\n{headline(m)}\n\n{body_text(m)}" for m in attached_emails(root)]
    return redact("\n\n".join(texts)), email_images(root)


def normalize_image(media_type: str, data: bytes) -> tuple[str, bytes, tuple[int, int] | None]:
    """With Pillow: rotate phone photos upright, shrink oversized images, convert formats the
    API doesn't take. Returns (media_type, data, (width, height) or None if unknown).

    The type comes from the image itself: the API refuses a request whose image isn't the type
    it's labeled as, and Discord and mail programs sometimes label a PNG as a JPEG."""
    if Image is None:
        return media_type, data, None
    try:
        with Image.open(io.BytesIO(data)) as im:
            size = im.size
            # MPO is a JPEG with extra pictures after the first one, from some phones
            media_type = "image/jpeg" if im.format == "MPO" else im.get_format_mimetype() or media_type
            if getattr(im, "is_animated", False) and media_type in IMAGE_TYPES:
                return media_type, data, size
            rotated = im.getexif().get(0x0112, 1) not in (0, 1)
            too_big = len(data) > MAX_IMAGE_BYTES or max(size) > MAX_EDGE
            if media_type in IMAGE_TYPES and not rotated and not too_big:
                return media_type, data, size
            out = ImageOps.exif_transpose(im)
            out.thumbnail((MAX_EDGE, MAX_EDGE))
            if out.mode not in ("RGB", "L"):
                out = out.convert("RGB")
            buf = io.BytesIO()
            out.save(buf, "JPEG", quality=85)
            return "image/jpeg", buf.getvalue(), out.size
    except Exception:  # noqa: BLE001 - not an image Pillow can read (e.g. HEIC); leave as is
        return media_type, data, None


class Collector:
    """Accumulates content blocks (labels, text and images) from several sources."""

    def __init__(self, max_images: int = MAX_IMAGES):
        self.blocks: list[dict] = []
        self.notes: list[str] = []  # things skipped, so the agent can mention them
        self.images = 0
        self.max_images = max_images

    def _full(self, label: str) -> bool:
        if self.images >= self.max_images:
            self.notes.append(f"{label}: skipped, already have {self.max_images} images")
            return True
        return False

    def add_image(self, label: str, media_type: str, data: bytes, skip_small: bool = False):
        if self._full(label):
            return
        media_type, data, size = normalize_image(media_type.lower(), data)
        if skip_small and (size[0] * size[1] < MIN_EMAIL_PIXELS if size else len(data) < MIN_EMAIL_BYTES):
            return  # a logo or icon: not worth a slot, and not worth a note
        if media_type not in IMAGE_TYPES:
            self.notes.append(f"{label}: skipped, unsupported format {media_type} (ask for PNG or JPEG)")
            return
        if len(data) > MAX_IMAGE_BYTES:
            self.notes.append(f"{label}: skipped, too large ({len(data) / 1e6:.1f} MB)")
            return
        self.images += 1
        self.blocks.append({"type": "text", "text": f"Image {self.images}, {label}:"})
        self.blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.standard_b64encode(data).decode("ascii"),
                },
            }
        )

    def add_text(self, label: str, text: str):
        self.blocks.append({"type": "text", "text": f"{label}:\n{clip(text)}"})

    async def add_message(self, m: discord.Message):
        for a in m.attachments:
            await self.add_attachment(m.author.display_name, a)

    async def add_attachment(self, owner: str, a: discord.Attachment):
        label = f"attached by {owner} ({a.filename})"
        ctype = (a.content_type or "").split(";")[0].strip().lower()
        name = a.filename.lower()
        try:
            if ctype.startswith("image/"):
                if self._full(label):
                    return
                if (a.size or 0) > MAX_DOWNLOAD_BYTES:
                    self.notes.append(f"{label}: skipped, too large ({a.size / 1e6:.1f} MB)")
                    return
                self.add_image(label, ctype, await a.read())
            elif name.endswith(".eml") or ctype == "message/rfc822":
                if a.size > MAX_FILE_BYTES * 10:
                    self.notes.append(f"Email {label}: skipped, too large")
                    return
                text, images = parse_email(await a.read())
                self.add_text(f"Email file {label}", text)
                for filename, media_type, data in images:
                    self.add_image(f"from the email {a.filename} ({filename})", media_type, data, skip_small=True)
            elif ctype.startswith("text/") or name.endswith(TEXT_SUFFIXES):
                if a.size > MAX_FILE_BYTES:
                    self.notes.append(f"Text file {label}: skipped, too large")
                    return
                self.add_text(f"Text file {label}", (await a.read()).decode("utf-8", "replace"))
        except discord.HTTPException as e:
            self.notes.append(f"{label}: could not download (Discord error {e.status})")
        except Exception as e:  # noqa: BLE001 - a bad file shouldn't sink the whole request
            self.notes.append(f"{label}: could not read ({type(e).__name__})")

    def content(self) -> list[dict]:
        blocks = list(self.blocks)
        if self.notes:
            blocks.append({"type": "text", "text": "Attachments not included:\n" + "\n".join(self.notes)})
        return blocks
