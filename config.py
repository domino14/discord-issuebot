"""Loads config.toml and environment secrets."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Repo:
    key: str            # short name the agent uses, e.g. "liwords"
    full_name: str      # "owner/repo" on GitHub
    description: str    # what lives in this repo; helps the agent route reports


@dataclass
class EmailConfig:
    address: str            # the bot's mailbox; replies come from here
    username: str           # IMAP/SMTP login, usually the same as address
    password: str           # from EMAIL_PASSWORD in .env (Gmail: an app password)
    allowed_senders: set[str]  # lowercased addresses whose mail the bot acts on
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587    # 587 = STARTTLS, 465 = SSL
    poll_seconds: int = 60
    # The mail server whose Authentication-Results header is trusted to say the sender is
    # genuine (DMARC/DKIM). Empty disables the check, which lets anyone forge your address.
    auth_server: str = "mx.google.com"
    allow_pr: bool = False  # may an emailed request ask Claude Code for a PR?


@dataclass
class Config:
    discord_token: str
    anthropic_api_key: str
    github_token: str
    allowed_user_ids: set[int]
    pr_user_ids: set[int]
    repos: dict[str, Repo]
    # Discord channel name or ID -> repo keys reports there usually belong to. "*" is the
    # default for every other channel and for email.
    channel_repos: dict[str, list[str]] = field(default_factory=dict)
    email: EmailConfig | None = None
    model: str = "claude-haiku-5-5"
    default_labels: list[str] = field(default_factory=list)
    context_messages: int = 15
    max_agent_turns: int = 12
    session_ttl_hours: int = 24
    dry_run: bool = False
    extra_instructions: str = ""


def _ids(values) -> set[int]:
    return {int(v) for v in (values or [])}


def load_config(path: str | os.PathLike = "config.toml") -> Config:
    data = tomllib.loads(Path(path).read_text())

    repos: dict[str, Repo] = {}
    for key, r in (data.get("repos") or {}).items():
        full = r["github"]
        if full.count("/") != 1:
            raise ValueError(f"repos.{key}.github must look like 'owner/repo', got {full!r}")
        repos[key] = Repo(key=key, full_name=full, description=r.get("description", ""))
    if not repos:
        raise ValueError("config.toml needs at least one [repos.<name>] section")

    access = data.get("access", {})
    allowed = _ids(access.get("allowed_user_ids"))
    if not allowed:
        raise ValueError("access.allowed_user_ids is empty; add your Discord user ID")

    bot = data.get("bot", {})

    channel_repos: dict[str, list[str]] = {}
    for channel, keys in (data.get("channel_repos") or {}).items():
        keys = [keys] if isinstance(keys, str) else list(keys)
        unknown = [k for k in keys if k not in repos]
        if unknown:
            raise ValueError(f"channel_repos.{channel} names unknown repo(s): {', '.join(unknown)}")
        channel_repos[str(channel).lower().lstrip("#")] = keys

    def env(name: str) -> str:
        val = os.environ.get(name, "").strip()
        if not val:
            raise ValueError(f"Missing environment variable {name} (put it in .env)")
        return val

    email_cfg = None
    mail = data.get("email") or {}
    if mail.get("enabled", False):
        senders = {a.strip().lower() for a in mail.get("allowed_senders", []) if a.strip()}
        if not senders:
            raise ValueError("email.allowed_senders is empty; add the address you send from")
        address = mail["address"]
        email_cfg = EmailConfig(
            address=address,
            username=mail.get("username", address),
            password=env("EMAIL_PASSWORD"),
            allowed_senders=senders,
            imap_host=mail.get("imap_host", "imap.gmail.com"),
            imap_port=int(mail.get("imap_port", 993)),
            smtp_host=mail.get("smtp_host", "smtp.gmail.com"),
            smtp_port=int(mail.get("smtp_port", 587)),
            poll_seconds=max(15, int(mail.get("poll_seconds", 60))),
            auth_server=mail.get("auth_server", "mx.google.com"),
            allow_pr=bool(mail.get("allow_pr", False)),
        )

    return Config(
        discord_token=env("DISCORD_TOKEN"),
        anthropic_api_key=env("ANTHROPIC_API_KEY"),
        github_token=env("GITHUB_TOKEN"),
        allowed_user_ids=allowed,
        pr_user_ids=_ids(access.get("pr_user_ids")),
        repos=repos,
        channel_repos=channel_repos,
        email=email_cfg,
        model=bot.get("model", "claude-haiku-5-5"),
        default_labels=list(bot.get("default_labels", [])),
        context_messages=int(bot.get("context_messages", 15)),
        max_agent_turns=int(bot.get("max_agent_turns", 12)),
        session_ttl_hours=int(bot.get("session_ttl_hours", 24)),
        dry_run=os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
        or bool(bot.get("dry_run", False)),
        extra_instructions=bot.get("extra_instructions", ""),
    )
