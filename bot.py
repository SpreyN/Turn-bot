"""Turordningsboten: visar i Discord vems tur det är, kodarens eller granskarens.

Boten läser pull requests i ett annat GitHub-repo och lägger ingen kod där.
Varje koll jämför läget med förra kollen och:

  ny PR / granskning begärd igen   -> granskarens tur: taggas i sin kanal
  kodaren kommenterar efter en
  granskning                       -> granskarens tur igen
  nytt commit pushas i PR:en       -> granskarens tur igen: taggas i sin
                                      kanal med de nya commitsen
  granskaren granskar eller
  kommenterar                      -> kodarens tur: taggas i sin kanal med
                                      granskarens instruktioner
  PR godkänns                      -> kodarens tur: merga
  PR stängs                        -> kort meddelande, turen räknas om
  någon skriver i en mergad/stängd
  PR                               -> den andras tur: taggas i sin kanal
  kodaren eller granskaren
  reagerar med ✅ på ett meddelande
  i någon av kanalerna             -> den andras tur, tills nästa sak
                                      händer på GitHub

Profilbilden byts till den som har turen. Spärras bytet av Discord försöker
boten igen vid nästa koll.

Allt som pekar ut ett projekt (repo, personer, kanaler) läses från
hemligheten BOT_CONFIG och skrivs aldrig ut i loggar. Läget mellan kollarna
sparas krypterat, så det går inte att läsa ens om filen läcker.

Bara Pythons standardbibliotek används.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DISCORD_API = "https://discord.com/api/v10"
GITHUB_API = "https://api.github.com"
USER_AGENT = "DiscordBot (turn-bot, 1.0)"

CODER = "coder"
REVIEWER = "reviewer"

# Faser för en enskild PR.
DRAFT = "draft"
WAITING_FOR_REVIEWER = "review"
WAITING_FOR_CODER = "fix"
APPROVED = "approved"

EMBED_DESCRIPTION_LIMIT = 4096
EMBED_TITLE_LIMIT = 256

COLORS = {CODER: 0x3B82F6, REVIEWER: 0xF59E0B, "done": 0x22C55E}

REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED", "COMMENTED"}

CONFIG_HELP = """BOT_CONFIG ska vara JSON, till exempel:
{
  "watch_repo": "agare/repo",
  "coder":    {"name": "Namn", "discord_id": "123", "channel_id": "456"},
  "reviewer": {"name": "Namn", "discord_id": "789", "channel_id": "012"}
}"""


@dataclass
class Person:
    name: str
    discord_id: str
    channel_id: str


@dataclass
class Config:
    discord_token: str
    github_token: str
    watch_repo: str
    people: dict  # roll -> Person
    state_file: Path
    dry_run: bool = False

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        dry_run = env.get("TURN_BOT_DRY_RUN", "") == "1"
        missing = [n for n in ("DISCORD_BOT_TOKEN", "WATCH_REPO_TOKEN", "BOT_CONFIG") if not env.get(n)]
        if missing and not dry_run:
            raise SystemExit(f"Saknade hemligheter: {', '.join(missing)}. Se README.md.")
        try:
            raw = json.loads(env.get("BOT_CONFIG") or "{}")
            people = {
                role: Person(str(raw[role]["name"]), str(raw[role]["discord_id"]), str(raw[role]["channel_id"]))
                for role in (CODER, REVIEWER)
            }
            watch_repo = str(raw["watch_repo"])
        except (ValueError, KeyError, TypeError):
            raise SystemExit("BOT_CONFIG har fel format.\n" + CONFIG_HELP) from None
        return cls(
            discord_token=env.get("DISCORD_BOT_TOKEN", ""),
            github_token=env.get("WATCH_REPO_TOKEN", ""),
            watch_repo=watch_repo,
            people=people,
            state_file=Path(env.get("STATE_FILE") or "state.bin"),
            dry_run=dry_run,
        )

    def name(self, role: str) -> str:
        return self.people[role].name

    def mention(self, role: str) -> str:
        return f"<@{self.people[role].discord_id}>"


@dataclass
class Message:
    role: str
    content: str
    embed: dict | None = None


# --------------------------------------------------------------------------
# Meddelanden
# --------------------------------------------------------------------------

def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def login(obj: dict | None) -> str:
    return ((obj or {}).get("user") or {}).get("login", "")


def how_to_review(cfg: Config) -> str:
    coder = cfg.name(CODER)
    return (
        f"**Så skickar du instruktionerna till {coder}**\n"
        "1. Öppna PR:en och gå till fliken **Files changed**.\n"
        "2. Klicka på **+** vid en rad för att kommentera just den raden.\n"
        "3. Klicka **Review changes** (Submit review) uppe till höger, skriv en "
        "sammanfattning och välj:\n"
        "   • **Request changes** om något ska fixas\n"
        "   • **Approve** om allt ser bra ut\n"
        "4. Klicka **Submit review**. Sammanfattningen och alla radkommentarer "
        f"skickas då automatiskt till {coder}, och turen går över dit."
    )


def how_to_hand_back(cfg: Config) -> str:
    reviewer = cfg.name(REVIEWER)
    return (
        "**När du har fixat**\n"
        "Pusha ändringarna och skriv en kommentar på PR:en om vad du har fixat "
        f"(eller klicka på 🔄 **Re-request review** bredvid {reviewer}s namn). "
        f"Då går turen tillbaka till {reviewer}."
    )


def review_request_message(cfg: Config, pr: dict, reason: str) -> Message:
    number, title, url = pr["number"], pr.get("title", ""), pr["html_url"]
    summary = truncate(pr.get("body") or "", 600)
    parts = []
    if summary:
        parts.append("> " + summary.replace("\n", "\n> "))
    parts.append(f"[Öppna PR #{number} på GitHub]({url})")
    parts.append(how_to_review(cfg))
    embed = {
        "title": truncate(f"PR #{number}: {title}", EMBED_TITLE_LIMIT),
        "url": url,
        "color": COLORS[REVIEWER],
        "description": truncate("\n\n".join(parts), EMBED_DESCRIPTION_LIMIT),
        "footer": {"text": f"Av {login(pr) or '?'} · {reason}"},
    }
    content = f"🟠 {cfg.mention(REVIEWER)} din tur! PR #{number} väntar på granskning."
    return Message(REVIEWER, content, embed)


def format_review_comments(comments: list[dict]) -> str:
    lines = []
    for c in comments:
        body = (c.get("body") or "").strip()
        if not body:
            continue
        line = c.get("line") or c.get("original_line")
        where = f"`{c.get('path', '?')}`" + (f" rad {line}" if line else "")
        if c.get("html_url"):
            where = f"[{where}]({c['html_url']})"
        lines.append(f"• {where}: {truncate(body, 500)}")
    return "\n".join(lines)


def review_message(cfg: Config, pr: dict, review: dict, comments: list[dict]) -> Message | None:
    reviewer_login = login(review)
    state = (review.get("state") or "").upper()
    number, title = pr["number"], pr.get("title", "")
    url = review.get("html_url") or pr["html_url"]
    body = (review.get("body") or "").strip()
    inline = format_review_comments(comments)
    reviewer = cfg.name(REVIEWER)

    if state == "APPROVED":
        content = f"✅ {cfg.mention(CODER)} PR #{number} är godkänd av {reviewer}. Din tur: merga den!"
        parts = [f"> {truncate(body, 1500)}"] if body else []
        parts.append(f"[Öppna PR #{number}]({pr['html_url']})")
        embed = {
            "title": truncate(f"Godkänd: PR #{number}: {title}", EMBED_TITLE_LIMIT),
            "url": pr["html_url"],
            "color": COLORS["done"],
            "description": truncate("\n\n".join(parts), EMBED_DESCRIPTION_LIMIT),
            "footer": {"text": f"Granskad av {reviewer_login}"},
        }
        return Message(CODER, content, embed)

    if state not in ("CHANGES_REQUESTED", "COMMENTED"):
        return None
    if state == "COMMENTED" and not body and not inline:
        return None

    hand_back = how_to_hand_back(cfg)
    heading = "Ändringar begärda" if state == "CHANGES_REQUESTED" else "Kommentarer från granskningen"
    parts = [f"**{heading}**", body or "_Ingen sammanfattning, se radkommentarerna._"]
    if inline:
        parts.append("**Radkommentarer**\n" + inline)
    parts.append(hand_back)
    description = "\n\n".join(parts)
    if len(description) > EMBED_DESCRIPTION_LIMIT:
        tail = f"\n\n… fler kommentarer finns [på GitHub]({url}).\n\n{hand_back}"
        description = truncate("\n\n".join(parts[:-1]), EMBED_DESCRIPTION_LIMIT - len(tail)) + tail
    embed = {
        "title": truncate(f"PR #{number}: {title}", EMBED_TITLE_LIMIT),
        "url": url,
        "color": COLORS[CODER],
        "description": description,
        "footer": {"text": f"Granskad av {reviewer_login}"},
    }
    content = f"🔵 {cfg.mention(CODER)} din tur! {reviewer} har granskat PR #{number}, här är vad som ska fixas."
    return Message(CODER, content, embed)


def comment_message(cfg: Config, pr: dict, comment: dict) -> Message:
    number, title = pr["number"], pr.get("title", "")
    url = comment.get("html_url") or pr["html_url"]
    reviewer = cfg.name(REVIEWER)
    hand_back = how_to_hand_back(cfg)
    tail = f"\n\n[Öppna kommentaren på GitHub]({url})\n\n{hand_back}"
    body = truncate(comment.get("body") or "", EMBED_DESCRIPTION_LIMIT - len(tail) - 10)
    embed = {
        "title": truncate(f"PR #{number}: {title}", EMBED_TITLE_LIMIT),
        "url": url,
        "color": COLORS[CODER],
        "description": body + tail,
        "footer": {"text": f"Kommentar av {login(comment)}"},
    }
    content = f"🔵 {cfg.mention(CODER)} din tur! {reviewer} har kommenterat PR #{number}."
    return Message(CODER, content, embed)


def waiting_summary_message(cfg: Config, prs: list[dict]) -> Message:
    prs = sorted(prs, key=lambda p: p["number"])
    lines = [f"• [PR #{p['number']}: {truncate(p.get('title', ''), 120)}]({p['html_url']})" for p in prs]
    embed = {
        "title": f"{len(prs)} PR:er väntar på granskning" if len(prs) > 1 else "1 PR väntar på granskning",
        "color": COLORS[REVIEWER],
        "description": truncate("\n".join(lines) + "\n\n" + how_to_review(cfg), EMBED_DESCRIPTION_LIMIT),
    }
    content = f"🟠 {cfg.mention(REVIEWER)} din tur! Det finns PR:er som väntar på din granskning."
    return Message(REVIEWER, content, embed)


def pushed_message(cfg: Config, pr: dict, old_sha: str, commits: list[dict]) -> Message:
    """Kodaren har pushat nya commits: granskaren ska titta igen."""
    number, title, url = pr["number"], pr.get("title", ""), pr["html_url"]
    new_sha = (pr.get("head") or {}).get("sha") or ""
    shas = [c.get("sha") for c in commits]
    # Commits efter det som granskades sist. Finns det gamla inte kvar
    # (t.ex. efter force push) visas bara det senaste.
    fresh = commits[shas.index(old_sha) + 1:] if old_sha in shas else commits[-1:]
    lines = []
    for c in fresh[-10:]:
        first_line = ((c.get("commit") or {}).get("message") or "").strip().split("\n")[0]
        sha = (c.get("sha") or "")[:7]
        link = f"[`{sha}`]({c['html_url']})" if c.get("html_url") else f"`{sha}`"
        lines.append(f"• {link} {truncate(first_line, 200)}")
    if len(fresh) > 10:
        lines.insert(0, f"… och {len(fresh) - 10} äldre")
    n = len(fresh) or 1
    parts = [f"**{'Nytt commit' if n == 1 else f'{n} nya commits'}**"]
    if lines:
        parts.append("\n".join(lines))
    diff_url = f"{url}/files/{old_sha}..{new_sha}" if old_sha and new_sha else f"{url}/files"
    parts.append(f"[Se bara det som ändrats sedan sist]({diff_url}) · [Öppna PR #{number}]({url})")
    parts.append(how_to_review(cfg))
    embed = {
        "title": truncate(f"PR #{number}: {title}", EMBED_TITLE_LIMIT),
        "url": url,
        "color": COLORS[REVIEWER],
        "description": truncate("\n\n".join(parts), EMBED_DESCRIPTION_LIMIT),
        "footer": {"text": f"Pushat av {login(pr) or '?'} · nytt commit"},
    }
    what = "ett nytt commit" if n == 1 else f"{n} nya commits"
    content = (f"🟠 {cfg.mention(REVIEWER)} din tur! {cfg.name(CODER)} har pushat {what} "
               f"i PR #{number}, granska igen.")
    return Message(REVIEWER, content, embed)


def closed_activity_message(cfg: Config, pr: dict, item: dict, inline: list[dict]) -> Message | None:
    """Någon har skrivit i en PR som redan är mergad eller stängd."""
    role = item["role"]
    to = REVIEWER if role == CODER else CODER
    obj = item["obj"]
    number, title, url = pr["number"], pr.get("title", ""), pr["html_url"]
    link = obj.get("html_url") or url
    status = "mergad" if pr.get("merged_at") else "stängd"
    # En enskild radkommentar visas med fil och rad, inte som brödtext.
    body = "" if item["kind"] == "inline" else (obj.get("body") or "").strip()
    inline_text = format_review_comments(inline)
    if not body and not inline_text:
        return None
    parts = []
    if body:
        parts.append(body)
    if inline_text:
        parts.append("**Radkommentarer**\n" + inline_text)
    tail = f"\n\n[Öppna på GitHub]({link})"
    description = truncate("\n\n".join(parts), EMBED_DESCRIPTION_LIMIT - len(tail)) + tail
    embed = {
        "title": truncate(f"PR #{number} ({status}): {title}", EMBED_TITLE_LIMIT),
        "url": link,
        "color": COLORS[to],
        "description": description,
        "footer": {"text": f"Av {login(obj) or '?'} · i {status} PR"},
    }
    dot = "🟠" if to == REVIEWER else "🔵"
    content = (f"{dot} {cfg.mention(to)} din tur! {cfg.name(role)} har skrivit i PR #{number} "
               f"som redan är {status}.")
    return Message(to, content, embed)


def closed_message(cfg: Config, number: int, merged: bool, turn: str) -> Message:
    verb = "mergad 🎉" if merged else "stängd"
    if turn == REVIEWER:
        content = (
            f"PR #{number} är {verb}. {cfg.mention(REVIEWER)} det finns fler PR:er "
            f"som väntar på dig: https://github.com/{cfg.watch_repo}/pulls"
        )
    else:
        content = f"PR #{number} är {verb}. {cfg.mention(CODER)} din tur att koda vidare!"
    return Message(turn, content)


# --------------------------------------------------------------------------
# Läget för PR:er (ren logik, testas utan nätverk)
# --------------------------------------------------------------------------

def is_bot(obj: dict | None) -> bool:
    user = (obj or {}).get("user") or {}
    return user.get("type") == "Bot" or user.get("login", "").endswith("[bot]")


def reviewer_reviews(pr: dict, reviews: list[dict]) -> list[dict]:
    """Inskickade granskningar från någon annan än PR:ens författare."""
    author = login(pr)
    return [
        r for r in reviews
        if (r.get("state") or "").upper() in REVIEW_STATES and login(r) != author and not is_bot(r)
    ]


def reviewer_comments(pr: dict, comments: list[dict]) -> list[dict]:
    """Vanliga PR-kommentarer från någon annan än författaren (inte botar)."""
    author = login(pr)
    return [c for c in comments if login(c) and login(c) != author and not is_bot(c) and (c.get("body") or "").strip()]


def pr_phase(pr: dict, reviews: list[dict], comments: list[dict] | None = None,
             requested_at: list[str] | None = None, pushed_at: str = "") -> str:
    """Vems tur det är i en PR, utifrån vem som skrev senast.

    - Granskaren skriver (granskning eller kommentar) -> kodarens tur.
    - Kodaren skriver efter det, begär granskning igen eller pushar ett nytt
      commit -> granskarens tur.
    - Granskarens senaste granskning är Approve -> kodaren ska merga, och
      kommentarer efteråt ändrar inget (om inte granskning begärs igen).

    requested_at: tidpunkter då granskning begärdes (från PR:ens tidslinje).
    pushed_at: när boten senast såg ett nytt commit i PR:en. Räknas som att
    kodaren begärt granskning igen, även efter en Approve.
    """
    if pr.get("draft"):
        return DRAFT
    comments = comments or []
    requested_at = requested_at or []
    author = login(pr)

    reviewer_times = [r.get("submitted_at") or "" for r in reviewer_reviews(pr, reviews)]
    reviewer_times += [c.get("created_at") or "" for c in reviewer_comments(pr, comments)]
    if not reviewer_times:
        return WAITING_FOR_REVIEWER
    last_reviewer = max(reviewer_times)

    author_times = [r.get("submitted_at") or "" for r in reviews if login(r) == author]
    author_times += [c.get("created_at") or "" for c in comments if login(c) == author]
    last_request = max(requested_at + [pushed_at], default="")
    last_author = max(author_times + [last_request], default="")

    others = reviewer_reviews(pr, reviews)
    if others and others[-1]["state"].upper() == "APPROVED":
        approved_at = others[-1].get("submitted_at") or ""
        if last_request <= approved_at:
            return APPROVED
    return WAITING_FOR_REVIEWER if last_author > last_reviewer else WAITING_FOR_CODER


def pr_activity(pr: dict, reviews: list[dict], comments: list[dict],
                inline: list[dict] | None = None) -> list[dict]:
    """Alla inlägg i en PR (granskningar, kommentarer och radkommentarer),
    botar borträknade.

    role säger vem som skrev: PR:ens författare är kodaren, andra granskaren.
    """
    author = login(pr)
    items = []
    for r in reviews:
        if (r.get("state") or "").upper() in REVIEW_STATES and login(r) and not is_bot(r):
            items.append({"kind": "review", "id": r["id"], "at": r.get("submitted_at") or "",
                          "role": CODER if login(r) == author else REVIEWER, "obj": r})
    for c in comments:
        if login(c) and not is_bot(c) and (c.get("body") or "").strip():
            items.append({"kind": "comment", "id": c["id"], "at": c.get("created_at") or "",
                          "role": CODER if login(c) == author else REVIEWER, "obj": c})
    for c in inline or []:
        if login(c) and not is_bot(c) and (c.get("body") or "").strip():
            items.append({"kind": "inline", "id": c["id"], "at": c.get("created_at") or "",
                          "role": CODER if login(c) == author else REVIEWER, "obj": c})
    return sorted(items, key=lambda i: i["at"])


def closed_phase(pr: dict, items: list[dict]) -> str:
    """Turen i en stängd PR: den som inte skrev sist efter stängningen.

    Har ingen skrivit något efter stängningen påverkar PR:en inte turen."""
    closed_at = pr.get("closed_at") or ""
    after = [i for i in items if i["at"] > closed_at]
    if not after:
        return ""
    return WAITING_FOR_REVIEWER if after[-1]["role"] == CODER else WAITING_FOR_CODER


CLOSED_WINDOW_DAYS = 30


def iso_minus(now: str, seconds: int) -> str:
    t = calendar.timegm(time.strptime(now, "%Y-%m-%dT%H:%M:%SZ")) - seconds
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def poll_closed(cfg: Config, gh, state: dict, open_numbers: set, now: str,
                first_run: bool) -> tuple[list[Message], dict]:
    """Bevakar PR:er som är mergade eller stängda (senaste 30 dagarna).

    Allt som skrivs i dem efter stängningen skickas till den andra personen.
    Bara PR:er som ändrats sedan förra kollen hämtas, så att GitHubs gräns
    för antal anrop räcker.
    """
    old = state.get("closed")
    # Läge från före den här funktionen: plocka upp det som skrivits senaste
    # dygnet, så att det som just missades skickas en gång.
    cutoff = state.get("closed_checked_at") or iso_minus(now, 24 * 3600)
    since = iso_minus(now, CLOSED_WINDOW_DAYS * 24 * 3600)
    new: dict = {}
    messages: list[Message] = []
    for pr in gh.closed_prs(since):
        key = str(pr["number"])
        if pr["number"] in open_numbers or not pr.get("closed_at"):
            continue
        prev = (old or {}).get(key)
        updated = pr.get("updated_at") or ""
        if prev and prev.get("updated_at") == updated:
            new[key] = prev
            continue
        items = pr_activity(pr, gh.reviews(pr["number"]), gh.comments(pr["number"]),
                            gh.pr_review_comments(pr["number"]))
        last = {kind: max((i["id"] for i in items if i["kind"] == kind), default=0)
                for kind in ("review", "comment", "inline")}
        new[key] = {"updated_at": updated, "last_review_id": last["review"],
                    "last_comment_id": last["comment"], "last_inline_id": last["inline"],
                    "phase": closed_phase(pr, items)}
        if first_run:
            continue
        start = max(pr["closed_at"], cutoff)

        def is_fresh(item):
            # Varje sorts inlägg följs med sina egna id:n. Läge sparat innan
            # radkommentarer följdes: ta bara det som skrivits sedan förra kollen.
            seen = f"last_{item['kind']}_id"
            if prev and seen in prev:
                return item["id"] > prev[seen]
            return item["at"] > start

        fresh = [i for i in items if is_fresh(i)]
        # Radkommentarer som hör till en ny granskning skickas med den.
        fresh_reviews = {i["id"] for i in fresh if i["kind"] == "review"}
        fresh = [i for i in fresh
                 if i["kind"] != "inline" or i["obj"].get("pull_request_review_id") not in fresh_reviews]
        for item in fresh:
            if item["kind"] == "review":
                inline = gh.review_comments(pr["number"], item["id"])
            elif item["kind"] == "inline":
                inline = [item["obj"]]
            else:
                inline = []
            msg = closed_activity_message(cfg, pr, item, inline)
            if msg:
                messages.append(msg)
    return messages, new


def whose_turn(phases) -> str:
    return REVIEWER if any(p == WAITING_FOR_REVIEWER for p in phases) else CODER


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def poll(cfg: Config, gh, state: dict, now: str | None = None) -> tuple[list[Message], str, dict]:
    """Jämför PR:erna nu med förra kollen.

    Returnerar (meddelanden att skicka, vems tur, nytt läge). Första kollen
    (tomt läge) skickar bara en sammanfattning av PR:er som redan väntar på
    granskning.
    """
    now = now or utc_now()
    first_run = not state.get("initialized")
    old_prs = state.get("prs", {})
    new_prs: dict = {}
    messages: list[Message] = []
    waiting_at_start: list[dict] = []

    for pr in gh.open_prs():
        number = pr["number"]
        prev = old_prs.get(str(number))
        reviews = gh.reviews(number)
        comments = gh.comments(number)

        # Nytt commit = PR:ens senaste commit (head) har bytts sedan förra
        # kollen. Tidpunkten sparas så att turen går till granskaren även om
        # granskningen skedde utanför GitHub.
        head_sha = (pr.get("head") or {}).get("sha") or ""
        old_sha = (prev or {}).get("head_sha") or ""
        pushed = bool(not first_run and old_sha and head_sha and head_sha != old_sha)
        pushed_at = now if pushed else (prev or {}).get("pushed_at") or ""
        # Boten ser pushen först vid kollen, men har granskaren redan granskat
        # just det här commitet var pushen före granskningen. Annars kan en
        # push och en Approve mellan två kollar ge en onödig omgranskning.
        on_head = [r.get("submitted_at") or "" for r in reviewer_reviews(pr, reviews)
                   if head_sha and r.get("commit_id") == head_sha and r.get("submitted_at")]
        if pushed_at and on_head:
            pushed_at = min([pushed_at] + on_head)

        phase = pr_phase(pr, reviews, comments, gh.review_requests(number), pushed_at)
        others = reviewer_reviews(pr, reviews)
        last_id = max((r["id"] for r in others), default=0)
        their_comments = reviewer_comments(pr, comments)
        last_comment_id = max((c["id"] for c in their_comments), default=0)
        new_prs[str(number)] = {"phase": phase, "last_review_id": last_id, "last_comment_id": last_comment_id,
                                "head_sha": head_sha, "pushed_at": pushed_at}
        if first_run:
            if phase == WAITING_FOR_REVIEWER:
                waiting_at_start.append(pr)
            continue

        seen_id = prev["last_review_id"] if prev else 0
        fresh = [r for r in others if r["id"] > seen_id]
        if not prev:
            seen_comment = 0
        elif "last_comment_id" in prev:
            seen_comment = prev["last_comment_id"]
        else:
            # Läge sparat innan kommentarer räknades: räkna bara kommentarer
            # som kom efter kodarens senaste inlägg, så att gamla inte skickas.
            author = login(pr)
            author_last = max([r.get("submitted_at") or "" for r in reviews if login(r) == author]
                              + [c.get("created_at") or "" for c in comments if login(c) == author], default="")
            seen_comment = max((c["id"] for c in their_comments if (c.get("created_at") or "") <= author_last), default=0)
        fresh_comments = [c for c in their_comments if c["id"] > seen_comment]

        # Granskarens inlägg först, så att inget tappas om kodaren hunnit
        # svara innan nästa koll.
        for review in fresh:
            msg = review_message(cfg, pr, review, gh.review_comments(number, review["id"]))
            if msg:
                messages.append(msg)
        for comment in fresh_comments:
            messages.append(comment_message(cfg, pr, comment))
        fresh = fresh or fresh_comments

        if phase == WAITING_FOR_REVIEWER:
            prev_phase = prev["phase"] if prev else None
            if prev_phase is None:
                messages.append(review_request_message(cfg, pr, "ny PR"))
            elif prev_phase == DRAFT:
                messages.append(review_request_message(cfg, pr, "redo för granskning"))
            elif pushed:
                messages.append(pushed_message(cfg, pr, old_sha, gh.commits(number)))
            elif prev_phase != WAITING_FOR_REVIEWER or fresh:
                reason = "redo för ny granskning"
                messages.append(review_request_message(cfg, pr, reason))

    closed_msgs, new_closed = poll_closed(cfg, gh, state, {int(n) for n in new_prs}, now, first_run)
    messages += closed_msgs
    turn = whose_turn([p["phase"] for p in new_prs.values()] + [p["phase"] for p in new_closed.values()])

    # Första kollen: berätta en gång om PR:er som redan väntar, så att inget
    # som öppnades innan boten startade blir liggande obemärkt.
    if first_run and waiting_at_start:
        messages.append(waiting_summary_message(cfg, waiting_at_start))

    if not first_run:
        for number, prev in old_prs.items():
            if number in new_prs or prev["phase"] == DRAFT:
                continue
            merged = bool(gh.pull(int(number)).get("merged"))
            messages.append(closed_message(cfg, int(number), merged, turn))

    new_state = {"initialized": True, "prs": new_prs, "closed": new_closed, "closed_checked_at": now,
                 "avatar": state.get("avatar")}
    return messages, turn, new_state


# --------------------------------------------------------------------------
# Lämna över turen med ✅ i Discord
# --------------------------------------------------------------------------
# Allt händer inte på GitHub. Reagerar kodaren eller granskaren med ✅ på
# ett meddelande (vilket som helst, inte bara botens) i någon av de två
# kanalerna går turen över till den andra, som taggas precis som vid en
# GitHub-händelse. Turen gäller tills nästa sak händer på GitHub.

CHECK_MARK = "✅"
REACTION_WINDOW = 50  # så många av de senaste meddelandena per kanal kollas
HANDLED = -1  # meddelandet har redan lämnat över turen en gång


def other(role: str) -> str:
    return REVIEWER if role == CODER else CODER


def role_of(cfg: Config, user_id) -> str | None:
    for role, person in cfg.people.items():
        if person.discord_id == str(user_id):
            return role
    return None


def check_mark_count(msg: dict) -> int:
    """Antal ✅ på meddelandet från andra än boten själv."""
    for r in msg.get("reactions") or []:
        emoji = r.get("emoji") or {}
        if emoji.get("name") == CHECK_MARK and not emoji.get("id"):
            return int(r.get("count") or 0) - (1 if r.get("me") else 0)
    return 0


def scan_channel(cfg: Config, msgs: list[dict], prev: dict | None, reactors) -> tuple[list, dict]:
    """Letar efter nya ✅ från kodaren eller granskaren.

    prev: vad som sågs förra gången (meddelande-id -> antal ✅, eller HANDLED).
    None betyder att kanalen inte kollats förut: då räknas alla ✅ som gamla.
    reactors(msg) ger användarna som reagerat med ✅.
    Returnerar ([(roll som reagerade, meddelande)], nytt sett-läge).
    """
    seen: dict = {}
    found = []
    for msg in sorted(msgs, key=lambda m: int(m["id"])):
        mid = str(msg["id"])
        count = check_mark_count(msg)
        old = (prev or {}).get(mid)
        if old == HANDLED or (prev is None and count > 0):
            seen[mid] = HANDLED
            continue
        if count <= 0:
            continue
        if old == count:
            seen[mid] = count
            continue
        roles = {role_of(cfg, u.get("id")) for u in reactors(msg) if not u.get("bot")} - {None}
        if len(roles) == 1:
            found.append((roles.pop(), msg))
            seen[mid] = HANDLED
        elif roles:
            # Båda har reagerat sedan förra kollen: oklart vem som var först.
            seen[mid] = HANDLED
        else:
            seen[mid] = count
    return found, seen


def handover_message(cfg: Config, from_role: str, msg: dict, link: str) -> Message:
    to = other(from_role)
    parts = []
    text = (msg.get("content") or "").strip()
    if text:
        parts.append("> " + truncate(text, 600).replace("\n", "\n> "))
    if link:
        parts.append(f"[Gå till meddelandet]({link})")
    parts.append(f"Reagera med {CHECK_MARK} på ett meddelande i någon av kanalerna för att lämna "
                 f"tillbaka turen till {cfg.name(from_role)}.")
    embed = {
        "title": "Turen lämnades över",
        "color": COLORS[to],
        "description": truncate("\n\n".join(parts), EMBED_DESCRIPTION_LIMIT),
        "footer": {"text": f"{CHECK_MARK} av {cfg.name(from_role)}"},
    }
    if link:
        embed["url"] = link
    dot = "🟠" if to == REVIEWER else "🔵"
    content = f"{dot} {cfg.mention(to)} din tur! {cfg.name(from_role)} lämnade över turen med {CHECK_MARK}."
    return Message(to, content, embed)


def check_reactions(cfg: Config, discord, old: dict | None) -> tuple[list, dict]:
    """Kollar båda kanalerna. Returnerar ([(roll, meddelande, kanal)], nytt läge).

    Går det inte att läsa en kanal behålls dess gamla läge till nästa koll."""
    old = old or {}
    new: dict = {}
    found = []
    for channel in sorted({p.channel_id for p in cfg.people.values()}):
        try:
            msgs = discord.recent_messages(channel)
            hits, new[channel] = scan_channel(cfg, msgs, old.get(channel), lambda m: discord.check_reactors(channel, m["id"]))
        except HttpError as err:
            print(f"Kunde inte läsa reaktioner: {err}.", file=sys.stderr)
            if channel in old:
                new[channel] = old[channel]
            continue
        found += [(role, msg, channel) for role, msg in hits]
    found.sort(key=lambda f: int(f[1]["id"]))
    return found, new


# --------------------------------------------------------------------------
# Krypterat läge
# --------------------------------------------------------------------------
# Läget innehåller PR-nummer och vems tur det är. Det krypteras med en nyckel
# som härleds ur Discord-token, så den som får tag på filen (t.ex. via en
# cache) kan inte läsa den. Byts token börjar boten bara om från tomt läge.

def _key(secret: str) -> bytes:
    return hashlib.sha256(b"turn-bot-state-v1:" + secret.encode()).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_state(state: dict, secret: str) -> bytes:
    key = _key(secret)
    nonce = os.urandom(16)
    plain = json.dumps(state, sort_keys=True).encode()
    cipher = bytes(a ^ b for a, b in zip(plain, _keystream(key, nonce, len(plain))))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return base64.b64encode(nonce + tag + cipher)


def decrypt_state(blob: bytes, secret: str) -> dict:
    try:
        raw = base64.b64decode(blob, validate=True)
    except ValueError:
        return {}
    if len(raw) < 48:
        return {}
    key = _key(secret)
    nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
    if not hmac.compare_digest(tag, hmac.new(key, nonce + cipher, hashlib.sha256).digest()):
        return {}
    plain = bytes(a ^ b for a, b in zip(cipher, _keystream(key, nonce, len(cipher))))
    try:
        return json.loads(plain)
    except ValueError:
        return {}


def load_state(cfg: Config) -> dict:
    try:
        return decrypt_state(cfg.state_file.read_bytes(), cfg.discord_token)
    except FileNotFoundError:
        return {}


def save_state(cfg: Config, state: dict) -> None:
    tmp = cfg.state_file.with_suffix(".tmp")
    tmp.write_bytes(encrypt_state(state, cfg.discord_token))
    tmp.replace(cfg.state_file)


# --------------------------------------------------------------------------
# Nätverk
# --------------------------------------------------------------------------

class HttpError(Exception):
    """Fel från GitHub eller Discord. Meddelandet innehåller bara statuskoden,
    aldrig adresser eller svarstext, så att inget avslöjas i publika loggar."""

    def __init__(self, service: str, status: int):
        super().__init__(f"{service} svarade {status}")
        self.status = status


def http(service: str, method: str, url: str, headers: dict, payload=None, raw=False):
    data = None
    headers = {"User-Agent": USER_AGENT, **headers}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as err:
        raise HttpError(service, err.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise HttpError(service, 0) from None
    if raw:
        return body
    return json.loads(body) if body else None


class GitHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {cfg.github_token}",
        }

    def _get(self, path: str):
        return http("GitHub", "GET", f"{GITHUB_API}/repos/{self.cfg.watch_repo}{path}", self.headers)

    def _get_all(self, path: str, max_pages: int = 10) -> list[dict]:
        sep = "&" if "?" in path else "?"
        items: list[dict] = []
        for page in range(1, max_pages + 1):
            batch = self._get(f"{path}{sep}per_page=100&page={page}") or []
            items += batch
            if len(batch) < 100:
                break
        return items

    def open_prs(self) -> list[dict]:
        return self._get("/pulls?state=open&per_page=100") or []

    def closed_prs(self, since: str) -> list[dict]:
        """Stängda PR:er som ändrats sedan since, senast ändrad först."""
        items = self._get("/pulls?state=closed&sort=updated&direction=desc&per_page=50") or []
        return [p for p in items if (p.get("updated_at") or "") >= since]

    def reviews(self, number: int) -> list[dict]:
        return self._get_all(f"/pulls/{number}/reviews")

    def review_comments(self, number: int, review_id: int) -> list[dict]:
        try:
            return self._get(f"/pulls/{number}/reviews/{review_id}/comments?per_page=100") or []
        except HttpError:
            return []

    def comments(self, number: int) -> list[dict]:
        return self._get_all(f"/issues/{number}/comments")

    def pr_review_comments(self, number: int) -> list[dict]:
        """Alla radkommentarer i PR:en, även svar i gamla trådar."""
        return self._get_all(f"/pulls/{number}/comments")

    def commits(self, number: int) -> list[dict]:
        """PR:ens commits, äldst först."""
        try:
            return self._get_all(f"/pulls/{number}/commits", max_pages=3)
        except HttpError:
            return []

    def review_requests(self, number: int) -> list[str]:
        """Tidpunkter då granskning begärdes, från PR:ens tidslinje."""
        events = self._get_all(f"/issues/{number}/timeline")
        return [e.get("created_at") or "" for e in events if e.get("event") == "review_requested"]

    def pull(self, number: int) -> dict:
        return self._get(f"/pulls/{number}") or {}


class Discord:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.headers = {"Authorization": f"Bot {cfg.discord_token}"}
        self._guilds: dict = {}

    def send(self, person: Person, content: str, embed: dict | None):
        payload = {"content": content, "allowed_mentions": {"parse": [], "users": [person.discord_id]}}
        if embed:
            payload["embeds"] = [embed]
        if self.cfg.dry_run:
            print(f"[dry run] meddelande:\n{json.dumps(payload, ensure_ascii=False, indent=2)}")
            return
        http("Discord", "POST", f"{DISCORD_API}/channels/{person.channel_id}/messages", self.headers, payload)

    def recent_messages(self, channel_id: str) -> list[dict]:
        if self.cfg.dry_run and not self.cfg.discord_token:
            return []
        return http("Discord", "GET", f"{DISCORD_API}/channels/{channel_id}/messages?limit={REACTION_WINDOW}",
                    self.headers) or []

    def check_reactors(self, channel_id: str, message_id: str) -> list[dict]:
        emoji = urllib.parse.quote(CHECK_MARK)
        return http("Discord", "GET", f"{DISCORD_API}/channels/{channel_id}/messages/{message_id}"
                    f"/reactions/{emoji}?limit=100", self.headers) or []

    def message_link(self, channel_id: str, message_id: str) -> str:
        if channel_id not in self._guilds:
            try:
                info = http("Discord", "GET", f"{DISCORD_API}/channels/{channel_id}", self.headers) or {}
                self._guilds[channel_id] = info.get("guild_id") or "@me"
            except HttpError:
                return ""
        return f"https://discord.com/channels/{self._guilds[channel_id]}/{channel_id}/{message_id}"

    def acknowledge(self, channel_id: str, message_id: str) -> None:
        """Visar på meddelandet att turen har lämnats över (🔁). Kräver Add
        Reactions; går det inte gör det inget."""
        if self.cfg.dry_run:
            return
        emoji = urllib.parse.quote("🔁")
        try:
            http("Discord", "PUT", f"{DISCORD_API}/channels/{channel_id}/messages/{message_id}"
                 f"/reactions/{emoji}/@me", self.headers)
        except HttpError:
            pass

    def set_avatar_like(self, person: Person) -> None:
        if self.cfg.dry_run:
            print("[dry run] byter profilbild")
            return
        user = http("Discord", "GET", f"{DISCORD_API}/users/{person.discord_id}", self.headers)
        avatar_hash = user.get("avatar")
        if avatar_hash:
            image_url = f"https://cdn.discordapp.com/avatars/{person.discord_id}/{avatar_hash}.png?size=512"
        else:
            image_url = f"https://cdn.discordapp.com/embed/avatars/{(int(person.discord_id) >> 22) % 6}.png"
        image = http("Discord", "GET", image_url, {}, raw=True)
        data_uri = "data:image/png;base64," + base64.b64encode(image).decode()
        http("Discord", "PATCH", f"{DISCORD_API}/users/@me", self.headers, {"avatar": data_uri})


# --------------------------------------------------------------------------
# Körning
# --------------------------------------------------------------------------
# Loggarna är medvetet tysta: i ett publikt repo kan vem som helst läsa dem.
# Inga namn, PR-nummer, id:n eller turordning skrivs ut.

def run_once(cfg: Config, gh, discord, state: dict) -> dict:
    messages, github_turn, new_state = poll(cfg, gh, state)
    handovers, new_state["reactions"] = check_reactions(cfg, discord, state.get("reactions"))

    # En överlämning med ✅ gäller tills något nytt händer på GitHub.
    manual = state.get("manual")
    if manual and (messages or manual.get("github_turn") != github_turn):
        manual = None
    for role, msg, channel in handovers:
        link = discord.message_link(channel, msg["id"])
        messages.append(handover_message(cfg, role, msg, link))
        manual = {"turn": other(role), "github_turn": github_turn}
    new_state["manual"] = manual
    turn = manual["turn"] if manual else github_turn

    for msg in messages:
        discord.send(cfg.people[msg.role], msg.content, msg.embed)
    for _, msg, channel in handovers:
        discord.acknowledge(channel, msg["id"])

    if new_state.get("avatar") != turn:
        try:
            discord.set_avatar_like(cfg.people[turn])
            new_state["avatar"] = turn
        except HttpError:
            # Discord tillåter bara ett par byten per tiotal minuter. Läget
            # sparas utan bytet, så nästa koll försöker igen.
            pass
    return new_state


def check(cfg: Config, gh, discord) -> bool:
    try:
        save_state(cfg, run_once(cfg, gh, discord, load_state(cfg)))
        return True
    except HttpError as err:
        print(f"Kollen misslyckades: {err}.", file=sys.stderr)
    except Exception as err:  # noqa: BLE001 - visa aldrig detaljer i publika loggar
        print(f"Kollen misslyckades: {type(err).__name__}.", file=sys.stderr)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Visar i Discord vems tur det är.")
    parser.add_argument("--loop", type=int, metavar="SEKUNDER",
                        help="kolla om och om igen med så här många sekunders mellanrum")
    parser.add_argument("--for", dest="duration", type=int, metavar="SEKUNDER",
                        help="sluta loopa efter så här många sekunder")
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    gh, discord = GitHub(cfg), Discord(cfg)
    if not args.loop:
        return 0 if check(cfg, gh, discord) else 1

    end = time.monotonic() + args.duration if args.duration else None
    while end is None or time.monotonic() < end:
        check(cfg, gh, discord)
        time.sleep(args.loop)
    print("Klart.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
