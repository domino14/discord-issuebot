"""Email intake: email or forward a bug report to the bot's mailbox, get a GitHub issue back.

Polls the mailbox over IMAP, triages mail from allowed senders the same way as a Discord
tag, and replies by email with what it did. Reply to that email to continue (answer its
question, "wrong repo, move it to macondo", "file it anyway").

Only mail that comes from an address in email.allowed_senders AND that the receiving mail
server vouches for (DMARC or aligned DKIM pass) is acted on; everything else is ignored
without a reply, so a forged From address gets nothing.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import re
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from anthropic import AsyncAnthropic

from agent import Request, Session, repo_hint, run_triage
from attachments import (
    Collector,
    attached_emails,
    body_text,
    clip,
    email_images,
    headline,
    parse_bytes,
    redact,
    sender_name,
)
from config import Config, EmailConfig
from github_api import GitHub

log = logging.getLogger("issuebot.email")
MAX_PER_POLL = 10
MAX_EMAIL_BYTES = 40_000_000

# Where a forwarded message starts in the body (Gmail, Apple Mail, Outlook, Thunderbird).
FORWARD_START = re.compile(
    r"^[ \t]*(?:-{2,}\s*Forwarded message\s*-{2,}|Begin forwarded message:|"
    r"-{2,}\s*Original Message\s*-{2,}|-{2,}\s*Forwarded Message\s*-{2,}|_{10,})[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# Where the quoted history starts in a reply.
QUOTE_START = re.compile(r"^(?:On\b[^\n]*(?:\n[^\n]*)?wrote:[ \t]*$|>)", re.MULTILINE)


@dataclass
class Inbound:
    message_id: str
    refs: list[str]  # In-Reply-To + References: what this email answers
    sender: str  # lowercased address
    name: str
    subject: str
    date: str
    note: str  # the sender's own words
    report: str  # forwarded content, if any
    images: list[tuple[str, str, bytes]] = field(default_factory=list)
    automated: bool = False
    authenticated: bool = False


def split_forward(body: str) -> tuple[str, str]:
    m = FORWARD_START.search(body)
    return (body[: m.start()].strip(), body[m.start() :].strip()) if m else (body.strip(), "")


def strip_quoted(body: str) -> str:
    m = QUOTE_START.search(body)
    return (body[: m.start()] if m else body).strip()


def is_authenticated(msg: EmailMessage, sender: str, auth_server: str) -> bool:
    """Trust only the receiving server's own Authentication-Results (the first one carrying
    its name; anything below it could have been written by the sender)."""
    if not auth_server:
        return True
    domain = sender.rpartition("@")[2]
    for value in msg.get_all("Authentication-Results") or []:
        serv, _, results = " ".join(str(value).split()).partition(";")
        if serv.strip().lower() != auth_server.lower():
            continue
        results = results.lower()
        if re.search(r"\bdmarc=pass\b", results):
            return True
        for clause in re.findall(r"\bdkim=pass\b[^;]*", results):
            if re.search(rf"header\.[di]=@?(?:[\w-]+\.)*{re.escape(domain)}\b", clause):
                return True
        return False
    return False


def read_inbound(raw: bytes, cfg: EmailConfig) -> Inbound:
    msg = parse_bytes(raw)
    _, addr = parseaddr(str(msg["From"] or ""))
    addr = addr.lower()
    note, report = split_forward(body_text(msg))
    for inner in attached_emails(msg):  # "forward as attachment"
        report += f"\n\nForwarded email (attached):\n{headline(inner)}\n\n{body_text(inner)}"
    refs = " ".join(str(msg[h] or "") for h in ("In-Reply-To", "References")).split()
    auto = str(msg["Auto-Submitted"] or "no").lower() != "no" or str(
        msg["Precedence"] or ""
    ).lower() in ("bulk", "junk", "list")
    return Inbound(
        message_id=str(msg["Message-ID"] or "").strip(),
        refs=refs,
        sender=addr,
        name=sender_name(str(msg["From"] or "")),
        subject=str(msg["Subject"] or "(no subject)"),
        date=str(msg["Date"] or ""),
        note=note,
        report=report.strip(),
        images=email_images(msg),
        automated=auto or addr == cfg.address.lower(),
        authenticated=is_authenticated(msg, addr, cfg.auth_server),
    )


class EmailIntake:
    def __init__(self, cfg: Config, claude: AsyncAnthropic, gh: GitHub):
        assert cfg.email is not None
        self.cfg = cfg
        self.mail = cfg.email
        self.claude = claude
        self.gh = gh
        self.sessions: dict[str, Session] = {}  # Message-ID (ours or theirs) -> conversation

    # --- mailbox I/O (blocking; run in a thread) ---------------------------------------

    def _fetch_unseen(self) -> list[bytes]:
        """Downloads unread mail and marks it read straight away, so a message that crashes
        the bot isn't retried forever."""
        out = []
        with imaplib.IMAP4_SSL(self.mail.imap_host, self.mail.imap_port, timeout=30) as imap:
            imap.login(self.mail.username, self.mail.password)
            imap.select("INBOX")
            _, data = imap.uid("search", None, "UNSEEN")
            for uid in data[0].split()[:MAX_PER_POLL]:
                imap.uid("store", uid, "+FLAGS", "(\\Seen)")
                _, parts = imap.uid("fetch", uid, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw and len(raw) <= MAX_EMAIL_BYTES:
                    out.append(raw)
                elif raw:
                    log.warning("Skipped an email of %.1f MB", len(raw) / 1e6)
        return out

    def _send(self, msg: EmailMessage):
        ctx = ssl.create_default_context()
        if self.mail.smtp_port == 465:
            smtp = smtplib.SMTP_SSL(self.mail.smtp_host, 465, context=ctx, timeout=30)
        else:
            smtp = smtplib.SMTP(self.mail.smtp_host, self.mail.smtp_port, timeout=30)
            smtp.starttls(context=ctx)
        with smtp:
            smtp.login(self.mail.username, self.mail.password)
            smtp.send_message(msg)

    # --- loop ----------------------------------------------------------------------------

    async def run(self):
        log.info("Email intake: checking %s every %ss", self.mail.address, self.mail.poll_seconds)
        while True:
            try:
                raws = await asyncio.to_thread(self._fetch_unseen)
            except Exception:  # noqa: BLE001 - keep polling through network blips
                log.exception("Checking the mailbox failed")
                raws = []
            for raw in raws:
                try:
                    await self.handle(raw)
                except Exception:  # noqa: BLE001
                    log.exception("Handling an email failed")
            await asyncio.sleep(self.mail.poll_seconds)

    def _expire(self):
        cutoff = time.time() - self.cfg.session_ttl_hours * 3600
        for k in [k for k, s in self.sessions.items() if s.updated < cutoff]:
            del self.sessions[k]

    async def handle(self, raw: bytes):
        mail = read_inbound(raw, self.mail)
        if mail.automated:
            log.info("Ignored automated email from %s: %s", mail.sender, mail.subject)
            return
        if mail.sender not in self.mail.allowed_senders:
            log.info("Ignored email from %s: not in email.allowed_senders", mail.sender)
            return
        if not mail.authenticated:
            log.warning(
                "Ignored email claiming to be from %s: %s did not vouch for it (DMARC/DKIM)",
                mail.sender, self.mail.auth_server,
            )
            return
        self._expire()

        files = Collector()
        for filename, media_type, data in mail.images:
            files.add_image(f"attached to the email ({filename})", media_type, data, skip_small=True)

        session = next((self.sessions[r] for r in mail.refs if r in self.sessions), None)
        if session is not None:
            text = redact(clip(strip_quoted(mail.note))) or "(see attachments)"
            followup = [{"type": "text", "text": text}, *files.content()] if files.blocks or files.notes else text
            log.info("Email follow-up from %s: %s", mail.sender, mail.subject)
        else:
            session = Session(req=self._request(mail, files.content()), transcript=[])
            followup = None
            log.info("Email request from %s: %s", mail.sender, mail.subject)

        async with session.lock:
            try:
                result = await run_triage(
                    self.claude, self.cfg, self.gh, session.req,
                    history=session.transcript or None, followup=followup,
                )
                reply = result.reply
                session.transcript = result.transcript
                session.updated = time.time()
                for a in result.actions:
                    log.info(a)
                log.info("usage: %s", result.usage)
            except Exception:  # noqa: BLE001
                log.exception("Triage failed")
                reply = "Something went wrong talking to Claude or GitHub. Check the bot logs."

        sent_id = await self._reply(mail, reply)
        for key in (mail.message_id, sent_id):
            if key:
                self.sessions[key] = session

    def _request(self, mail: Inbound, attachments: list[dict]) -> Request:
        sections = [
            f"Source: an email to the issue bot (subject: {mail.subject!r}, sent {mail.date}). "
            "There is no Discord link.",
            "Maintainer's request:\n" + (redact(clip(mail.note)) or "(no extra instructions)"),
        ]
        if mail.report:
            sections.append("The forwarded report:\n" + redact(clip(mail.report)))
        else:
            sections.append("Nothing was forwarded: the maintainer's email above is the report itself.")
        return Request(
            requester_name=mail.name,
            requester_id=0,
            jump_url="",
            context_text="\n\n".join(sections),
            attachments=attachments,
            can_request_pr=self.mail.allow_pr,
            repo_hint=repo_hint(self.cfg),
        )

    async def _reply(self, mail: Inbound, text: str) -> str:
        msg = EmailMessage()
        msg["From"] = formataddr(("Issue bot", self.mail.address))
        msg["To"] = mail.sender
        subject = mail.subject if mail.subject.lower().startswith("re:") else f"Re: {mail.subject}"
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.mail.address.rpartition("@")[2] or None)
        if mail.message_id:
            msg["In-Reply-To"] = mail.message_id
            msg["References"] = " ".join([*mail.refs, mail.message_id])
        msg["Auto-Submitted"] = "auto-replied"
        msg.set_content(text)
        try:
            await asyncio.to_thread(self._send, msg)
        except Exception:  # noqa: BLE001
            log.exception("Sending the reply to %s failed", mail.sender)
            return ""
        return str(msg["Message-ID"])
