"""Turordningsboten: vad som skickas när PR:ernas läge ändras mellan körningar.

Inget går ut på nätet: GitHub och Discord ersätts med enkla attrapper.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot  # noqa: E402
from bot import CODER, REVIEWER, Config, HttpError, poll, run_once  # noqa: E402

# Påhittade värden: inga riktiga id:n eller repon i testerna.
CODER_ID = "111"
REVIEWER_ID = "222"
BOT_CONFIG = json.dumps({
    "watch_repo": "exempel/repo",
    "coder": {"name": "Kodaren", "discord_id": CODER_ID, "channel_id": "1001"},
    "reviewer": {"name": "Granskaren", "discord_id": REVIEWER_ID, "channel_id": "1002"},
})
CFG = Config.from_env({"TURN_BOT_DRY_RUN": "1", "BOT_CONFIG": BOT_CONFIG})


def pr(number=1, author="kodaren", **extra):
    base = {
        "number": number,
        "title": "Ny funktion",
        "html_url": f"https://github.com/o/r/pull/{number}",
        "user": {"login": author},
        "body": "Lägger till X",
        "draft": False,
        "requested_reviewers": [],
    }
    base.update(extra)
    return base


def review(id_, state, body="", who="granskare", at="2026-01-01T10:00:00Z"):
    return {"id": id_, "state": state, "body": body, "user": {"login": who}, "submitted_at": at,
            "html_url": f"https://github.com/o/r/pull/1#pullrequestreview-{id_}"}


class FakeGitHub:
    def __init__(self, prs=(), reviews=None, comments=None, merged=(), issue_comments=None, requests=None,
                 commits=None, closed=(), inline=None):
        self.prs = list(prs)
        self.inline_map = inline or {}
        self.closed = list(closed)
        self.commit_map = commits or {}
        self.request_map = requests or {}
        self.issue_comment_map = issue_comments or {}
        self.review_map = reviews or {}
        self.comment_map = comments or {}
        self.merged = set(merged)

    def open_prs(self):
        return self.prs

    def closed_prs(self, since):
        return [p for p in self.closed if p.get("updated_at", "") >= since]

    def reviews(self, number):
        return self.review_map.get(number, [])

    def review_comments(self, number, review_id):
        return self.comment_map.get(review_id, [])

    def pr_review_comments(self, number):
        return self.inline_map.get(number, [])

    def review_requests(self, number):
        return self.request_map.get(number, [])

    def commits(self, number):
        return self.commit_map.get(number, [])

    def comments(self, number):
        return self.issue_comment_map.get(number, [])

    def pull(self, number):
        return {"merged": number in self.merged}


class FakeDiscord:
    def __init__(self, avatar_errors=(), channels=None, reactors=None):
        self.sent = []
        self.avatars = []
        self.avatar_errors = list(avatar_errors)
        self.channels = channels or {}  # kanal -> meddelanden, eller ett fel
        self.reactor_map = reactors or {}  # meddelande-id -> användare
        self.reactor_calls = 0
        self.acks = []

    def recent_messages(self, channel_id):
        msgs = self.channels.get(channel_id, [])
        if isinstance(msgs, Exception):
            raise msgs
        return msgs

    def check_reactors(self, channel_id, message_id):
        self.reactor_calls += 1
        return self.reactor_map.get(message_id, [])

    def message_link(self, channel_id, message_id):
        return f"https://discord.com/channels/9/{channel_id}/{message_id}"

    def acknowledge(self, channel_id, message_id):
        self.acks.append(message_id)

    def send(self, person, content, embed):
        self.sent.append((person.channel_id, content, embed, [person.discord_id]))

    def set_avatar_like(self, person):
        if self.avatar_errors:
            raise self.avatar_errors.pop(0)
        self.avatars.append(person.discord_id)


def step(gh, state, now="2026-01-01T12:00:00Z"):
    """En körning av poll; returnerar (meddelanden, tur, nytt läge)."""
    return poll(CFG, gh, state, now)


def commit(sha, message):
    return {"sha": sha, "commit": {"message": message}, "html_url": f"https://github.com/o/r/commit/{sha}"}


def at(sha):
    return {"head": {"sha": sha}}


EMPTY = {"initialized": True, "prs": {}}


class PollTests(unittest.TestCase):
    def test_first_run_summarises_prs_already_waiting(self):
        msgs, turn, state = step(FakeGitHub([pr(14), pr(13)]), {})
        self.assertEqual(turn, REVIEWER)
        self.assertTrue(state["initialized"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].role, REVIEWER)
        self.assertIn(f"<@{REVIEWER_ID}>", msgs[0].content)
        desc = msgs[0].embed["description"]
        self.assertLess(desc.index("#13"), desc.index("#14"))
        # Nästa koll: inget nytt, inget dubbelt.
        msgs, _, _ = step(FakeGitHub([pr(14), pr(13)]), state)
        self.assertEqual(msgs, [])

    def test_first_run_is_quiet_when_nothing_waits(self):
        reviews = {1: [review(9, "CHANGES_REQUESTED", "Fixa")]}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=reviews), {})
        self.assertEqual(msgs, [])
        self.assertEqual(turn, CODER)

    def test_new_pr_tags_reviewer_with_instructions(self):
        msgs, turn, _ = step(FakeGitHub([pr()]), EMPTY)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].role, REVIEWER)
        self.assertIn(f"<@{REVIEWER_ID}>", msgs[0].content)
        self.assertIn("Request changes", msgs[0].embed["description"])

    def test_nothing_new_sends_nothing(self):
        gh = FakeGitHub([pr()])
        _, _, state = step(gh, EMPTY)
        msgs, _, _ = step(gh, state)
        self.assertEqual(msgs, [])

    def test_draft_waits_until_ready(self):
        _, turn, state = step(FakeGitHub([pr(draft=True)]), EMPTY)
        self.assertEqual(turn, CODER)
        msgs, _, _ = step(FakeGitHub([pr()]), state)
        self.assertEqual(msgs[0].role, REVIEWER)
        self.assertIn("redo för granskning", msgs[0].embed["footer"]["text"])

    def test_changes_requested_sends_instructions_to_coder(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        gh = FakeGitHub(
            [pr()],
            reviews={1: [review(9, "CHANGES_REQUESTED", "Byt namn på funktionen")]},
            comments={9: [{"path": "app.py", "line": 12, "body": "Saknar felhantering"}]},
        )
        msgs, turn, _ = step(gh, state)
        self.assertEqual(turn, CODER)
        self.assertEqual(len(msgs), 1)
        desc = msgs[0].embed["description"]
        self.assertIn(f"<@{CODER_ID}>", msgs[0].content)
        self.assertIn("Byt namn på funktionen", desc)
        self.assertIn("`app.py` rad 12", desc)
        self.assertIn("Re-request review", desc)

    def test_rerequest_goes_back_to_reviewer(self):
        reviews = {1: [review(9, "CHANGES_REQUESTED", "Fixa")]}
        _, _, state = step(FakeGitHub([pr()], reviews=reviews), {"initialized": True, "prs": {"1": {"phase": "review", "last_review_id": 0}}})
        gh = FakeGitHub([pr()], reviews=reviews, requests={1: ["2026-01-01T11:00:00Z"]})
        msgs, turn, _ = step(gh, state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual([m.role for m in msgs], [REVIEWER])
        self.assertIn("ny granskning", msgs[0].embed["footer"]["text"])

    def test_review_and_rerequest_between_runs_sends_both(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        gh = FakeGitHub([pr()], reviews={1: [review(9, "CHANGES_REQUESTED", "Fixa")]},
                        requests={1: ["2026-01-01T11:00:00Z"]})
        msgs, turn, _ = step(gh, state)
        self.assertEqual([m.role for m in msgs], [CODER, REVIEWER])
        self.assertEqual(turn, REVIEWER)

    def test_approval_tells_coder_to_merge(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        msgs, turn, _ = step(FakeGitHub([pr()], reviews={1: [review(9, "APPROVED")]}), state)
        self.assertEqual(turn, CODER)
        self.assertIn("merga", msgs[0].content)

    def test_authors_own_comments_are_ignored(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        gh = FakeGitHub([pr()], reviews={1: [review(9, "COMMENTED", "Fixat", who="kodaren")]})
        msgs, turn, _ = step(gh, state)
        self.assertEqual(msgs, [])
        self.assertEqual(turn, REVIEWER)

    def test_merged_last_pr_is_coder_turn(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        msgs, turn, new_state = step(FakeGitHub([], merged={1}), state)
        self.assertEqual(turn, CODER)
        self.assertIn("mergad", msgs[0].content)
        self.assertEqual(new_state["prs"], {})

    def test_closed_with_others_waiting_is_reviewers_turn(self):
        _, _, state = step(FakeGitHub([pr(1), pr(2)]), EMPTY)
        msgs, turn, _ = step(FakeGitHub([pr(2)]), state)
        self.assertEqual(turn, REVIEWER)
        self.assertIn("stängd", msgs[0].content)
        self.assertEqual(msgs[0].role, REVIEWER)

    def test_long_review_fits_discord_limit(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        gh = FakeGitHub([pr()], reviews={1: [review(9, "CHANGES_REQUESTED", "x" * 5000)]},
                        comments={9: [{"path": "a.py", "line": i, "body": "y" * 400} for i in range(30)]})
        msgs, _, _ = step(gh, state)
        self.assertLessEqual(len(msgs[0].embed["description"]), bot.EMBED_DESCRIPTION_LIMIT)
        self.assertIn("Re-request review", msgs[0].embed["description"])


class HandBackTests(unittest.TestCase):
    """Kodaren lämnar tillbaka turen genom att kommentera efter granskningen."""

    def setUp(self):
        self.reviewed = {1: [review(9, "CHANGES_REQUESTED", "Fixa", at="2026-01-01T10:00:00Z")]}
        _, _, self.state = step(FakeGitHub([pr()]), EMPTY)
        msgs, turn, self.state = step(FakeGitHub([pr()], reviews=self.reviewed), self.state)
        self.assertEqual(turn, CODER)

    def test_pr_comment_after_review_goes_back_to_reviewer(self):
        comment = {"user": {"login": "kodaren"}, "created_at": "2026-01-01T11:00:00Z", "body": "Fixat"}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=self.reviewed, issue_comments={1: [comment]}), self.state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual([m.role for m in msgs], [REVIEWER])
        self.assertIn("ny granskning", msgs[0].embed["footer"]["text"])

    def test_inline_reply_after_review_goes_back_to_reviewer(self):
        reviews = {1: self.reviewed[1] + [review(10, "COMMENTED", "", who="kodaren", at="2026-01-01T11:00:00Z")]}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=reviews), self.state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual([m.role for m in msgs], [REVIEWER])

    def test_comment_before_review_does_not_count(self):
        comment = {"user": {"login": "kodaren"}, "created_at": "2026-01-01T09:00:00Z", "body": "Klar"}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=self.reviewed, issue_comments={1: [comment]}), self.state)
        self.assertEqual(turn, CODER)
        self.assertEqual(msgs, [])

    def test_reviewers_extra_comment_keeps_coders_turn(self):
        comment = {"id": 3, "user": {"login": "granskare"}, "created_at": "2026-01-01T11:00:00Z", "body": "En sak till"}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=self.reviewed, issue_comments={1: [comment]}), self.state)
        self.assertEqual(turn, CODER)

    def test_comment_after_approval_keeps_coders_turn(self):
        reviews = {1: [review(9, "APPROVED", at="2026-01-01T10:00:00Z")]}
        comment = {"user": {"login": "kodaren"}, "created_at": "2026-01-01T11:00:00Z", "body": "Tack"}
        _, turn, _ = step(FakeGitHub([pr()], reviews=reviews, issue_comments={1: [comment]}), self.state)
        self.assertEqual(turn, CODER)

    def test_new_review_after_answer_goes_to_coder_again(self):
        comment = {"user": {"login": "kodaren"}, "created_at": "2026-01-01T11:00:00Z", "body": "Fixat"}
        _, _, state = step(FakeGitHub([pr()], reviews=self.reviewed, issue_comments={1: [comment]}), self.state)
        reviews = {1: self.reviewed[1] + [review(11, "CHANGES_REQUESTED", "En sak till", at="2026-01-01T12:00:00Z")]}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=reviews, issue_comments={1: [comment]}), state)
        self.assertEqual(turn, CODER)
        self.assertEqual([m.role for m in msgs], [CODER])


class ReviewerCommentTests(unittest.TestCase):
    """Granskarens vanliga PR-kommentar ger kodaren turen, med kommentaren."""

    def test_reviewer_comment_gives_coder_the_turn(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        comment = {"id": 5, "user": {"login": "granskare"}, "created_at": "2026-01-01T12:00:00Z",
                   "body": "Kolla backupen", "html_url": "https://github.com/o/r/pull/1#c5"}
        msgs, turn, _ = step(FakeGitHub([pr()], issue_comments={1: [comment]}), state)
        self.assertEqual(turn, CODER)
        self.assertEqual([m.role for m in msgs], [CODER])
        self.assertIn("Kolla backupen", msgs[0].embed["description"])
        self.assertIn("kommenterat", msgs[0].content)

    def test_reviewer_comment_after_coder_answer_goes_to_coder(self):
        # Samma ordning som i verkligheten: granskning, kodarens svar, ny kommentar.
        reviews = {1: [review(9, "COMMENTED", "Godkänt för staging", at="2026-01-01T10:00:00Z")]}
        answer = {"id": 4, "user": {"login": "kodaren"}, "created_at": "2026-01-01T11:00:00Z", "body": "Status"}
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        _, turn, state = step(FakeGitHub([pr()], reviews=reviews, issue_comments={1: [answer]}), state)
        self.assertEqual(turn, REVIEWER)
        comment = {"id": 5, "user": {"login": "granskare"}, "created_at": "2026-01-01T12:00:00Z", "body": "Behövs innan merge"}
        msgs, turn, _ = step(FakeGitHub([pr()], reviews=reviews, issue_comments={1: [answer, comment]}), state)
        self.assertEqual(turn, CODER)
        self.assertEqual([m.role for m in msgs], [CODER])

    def test_bot_comments_are_ignored(self):
        _, _, state = step(FakeGitHub([pr()]), EMPTY)
        comment = {"id": 5, "user": {"login": "ci[bot]", "type": "Bot"}, "created_at": "2026-01-01T12:00:00Z", "body": "CI ok"}
        msgs, turn, _ = step(FakeGitHub([pr()], issue_comments={1: [comment]}), state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual(msgs, [])

    def test_old_state_without_comment_ids_only_sends_unanswered(self):
        old_c = {"id": 5, "user": {"login": "granskare"}, "created_at": "2026-01-01T09:00:00Z", "body": "Gammal"}
        answer = {"id": 6, "user": {"login": "kodaren"}, "created_at": "2026-01-01T10:00:00Z", "body": "Svar"}
        new_c = {"id": 7, "user": {"login": "granskare"}, "created_at": "2026-01-01T11:00:00Z", "body": "Ny"}
        old = {"initialized": True, "prs": {"1": {"phase": "review", "last_review_id": 0}}}
        msgs, turn, state = step(FakeGitHub([pr()], issue_comments={1: [old_c, answer, new_c]}), old)
        self.assertEqual(turn, CODER)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Ny", msgs[0].embed["description"])
        self.assertNotIn("Gammal", msgs[0].embed["description"])
        self.assertEqual(state["prs"]["1"]["last_comment_id"], 7)

    def test_rerequest_after_approval_goes_to_reviewer(self):
        reviews = {1: [review(9, "APPROVED", at="2026-01-01T10:00:00Z")]}
        _, turn, _ = step(FakeGitHub([pr()], reviews=reviews, requests={1: ["2026-01-01T11:00:00Z"]}), EMPTY)
        self.assertEqual(turn, REVIEWER)


def comment(id_, who, at, body="Hej"):
    return {"id": id_, "user": {"login": who}, "created_at": at, "body": body,
            "html_url": f"https://github.com/o/r/pull/16#issuecomment-{id_}"}


def merged_pr(number=16, updated="2026-03-01T12:00:00Z"):
    return pr(number, closed_at="2026-03-01T10:00:00Z", merged_at="2026-03-01T10:00:00Z", updated_at=updated)


NOW = "2026-03-01T12:01:00Z"


class ClosedPrTests(unittest.TestCase):
    def base_state(self, closed=None):
        state = {"initialized": True, "prs": {}, "avatar": CODER, "closed_checked_at": "2026-03-01T11:00:00Z"}
        state["closed"] = closed if closed is not None else {}
        return state

    def test_coder_comment_on_merged_pr_tags_reviewer(self):
        gh = FakeGitHub(closed=[merged_pr()], issue_comments={16: [comment(5, "kodaren", "2026-03-01T11:30:00Z")]})
        msgs, turn, state = poll(CFG, gh, self.base_state(), now=NOW)
        self.assertEqual([m.role for m in msgs], [REVIEWER])
        self.assertIn("mergad", msgs[0].content)
        self.assertEqual(turn, REVIEWER)
        # Inget nytt: inget skickas igen.
        msgs, turn, _ = poll(CFG, gh, state, now=NOW)
        self.assertEqual(msgs, [])
        self.assertEqual(turn, REVIEWER)

    def test_reviewer_reply_on_merged_pr_tags_coder(self):
        c1 = comment(5, "kodaren", "2026-03-01T11:30:00Z")
        gh = FakeGitHub(closed=[merged_pr()], issue_comments={16: [c1]})
        _, _, state = poll(CFG, gh, self.base_state(), now=NOW)
        gh.closed = [merged_pr(updated="2026-03-01T12:05:00Z")]
        gh.issue_comment_map = {16: [c1, comment(6, "granskare", "2026-03-01T12:04:00Z")]}
        msgs, turn, _ = poll(CFG, gh, state, now="2026-03-01T12:06:00Z")
        self.assertEqual([m.role for m in msgs], [CODER])
        self.assertEqual(turn, CODER)

    def test_review_on_merged_pr_is_sent_with_inline_comments(self):
        r = review(9, "COMMENTED", "", at="2026-03-01T11:30:00Z")
        inline = [{"path": "a.py", "line": 3, "body": "Fixa detta"}]
        gh = FakeGitHub(closed=[merged_pr()], reviews={16: [r]}, comments={9: inline})
        msgs, _, _ = poll(CFG, gh, self.base_state(), now=NOW)
        self.assertEqual([m.role for m in msgs], [CODER])
        self.assertIn("Fixa detta", msgs[0].embed["description"])

    def test_comments_before_merge_are_not_resent(self):
        gh = FakeGitHub(closed=[merged_pr()], issue_comments={16: [comment(5, "kodaren", "2026-03-01T09:00:00Z")]})
        msgs, turn, _ = poll(CFG, gh, self.base_state(), now=NOW)
        self.assertEqual(msgs, [])
        self.assertEqual(turn, CODER)

    def test_old_state_picks_up_last_day_once(self):
        gh = FakeGitHub(closed=[merged_pr()], issue_comments={16: [comment(5, "kodaren", "2026-03-01T11:30:00Z")]})
        state = {"initialized": True, "prs": {}, "avatar": CODER}
        msgs, _, state = poll(CFG, gh, state, now=NOW)
        self.assertEqual(len(msgs), 1)
        msgs, _, _ = poll(CFG, gh, state, now=NOW)
        self.assertEqual(msgs, [])

    def test_unchanged_closed_pr_is_not_fetched_again(self):
        gh = FakeGitHub(closed=[merged_pr()])
        _, _, state = poll(CFG, gh, self.base_state(), now=NOW)
        gh.reviews = lambda n: self.fail("hämtade igen")
        poll(CFG, gh, state, now=NOW)

    def inline(self, id_, who, at, body, review_id):
        return {"id": id_, "user": {"login": who}, "created_at": at, "body": body, "path": "a.py", "line": 3,
                "pull_request_review_id": review_id,
                "html_url": f"https://github.com/o/r/pull/16#discussion_r{id_}"}

    def test_reply_in_old_inline_thread_on_merged_pr_tags_other(self):
        # Tråd från före merge, sedan ett nytt svar i den efter merge utan
        # att någon ny granskning syns.
        thread = [self.inline(50, "granskare", "2026-03-01T09:00:00Z", "Varför?", 7),
                  self.inline(51, "kodaren", "2026-03-01T09:30:00Z", "Därför", 8)]
        gh = FakeGitHub(closed=[merged_pr()], inline={16: thread})
        msgs, _, state = poll(CFG, gh, self.base_state(), now=NOW)
        self.assertEqual(msgs, [])
        gh.closed = [merged_pr(updated="2026-03-01T12:05:00Z")]
        gh.inline_map = {16: thread + [self.inline(52, "granskare", "2026-03-01T12:04:00Z", "Fixa ändå", 900)]}
        msgs, turn, state = poll(CFG, gh, state, now="2026-03-01T12:06:00Z")
        self.assertEqual([m.role for m in msgs], [CODER])
        self.assertIn("Fixa ändå", msgs[0].embed["description"])
        self.assertIn("a.py", msgs[0].embed["description"])
        self.assertEqual(turn, CODER)
        # Samma svar skickas inte igen.
        gh.closed = [merged_pr(updated="2026-03-01T12:07:00Z")]
        msgs, _, _ = poll(CFG, gh, state, now="2026-03-01T12:08:00Z")
        self.assertEqual(msgs, [])

    def test_inline_comment_in_new_review_is_sent_once(self):
        c = self.inline(53, "granskare", "2026-03-01T11:30:00Z", "Bara en gång", 9)
        r = review(9, "COMMENTED", "", at="2026-03-01T11:30:00Z")
        gh = FakeGitHub(closed=[merged_pr()], reviews={16: [r]}, comments={9: [c]}, inline={16: [c]})
        msgs, _, _ = poll(CFG, gh, self.base_state(), now=NOW)
        self.assertEqual(len(msgs), 1)
        self.assertIn("Bara en gång", msgs[0].embed["description"])

    def test_state_without_inline_ids_does_not_resend_old_inline(self):
        old = self.inline(50, "granskare", "2026-03-01T10:30:00Z", "Gammal", 7)
        gh = FakeGitHub(closed=[merged_pr()], inline={16: [old]})
        state = self.base_state({"16": {"updated_at": "x", "last_review_id": 0, "last_comment_id": 0,
                                        "phase": ""}})
        msgs, _, state = poll(CFG, gh, state, now=NOW)
        self.assertEqual(msgs, [])
        self.assertEqual(state["closed"]["16"]["last_inline_id"], 50)

    def test_first_run_is_quiet_for_closed_prs(self):
        gh = FakeGitHub(closed=[merged_pr()], issue_comments={16: [comment(5, "kodaren", "2026-03-01T11:30:00Z")]})
        msgs, _, _ = poll(CFG, gh, {}, now=NOW)
        self.assertEqual(msgs, [])


class RunOnceTests(unittest.TestCase):
    def test_new_commit_tags_reviewer_even_without_review_on_github(self):
        # Granskningen skedde utanför GitHub: inget att se där, bara ett nytt commit.
        _, _, state = step(FakeGitHub([pr(**at("aaa1111"))]), EMPTY)
        gh = FakeGitHub([pr(**at("bbb2222"))],
                        commits={1: [commit("aaa1111", "Första"), commit("bbb2222", "Fixa det Josh sa\n\ndetaljer")]})
        msgs, turn, state = step(gh, state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].role, REVIEWER)
        self.assertIn(f"<@{REVIEWER_ID}>", msgs[0].content)
        self.assertIn("nytt commit", msgs[0].content)
        desc = msgs[0].embed["description"]
        self.assertIn("Fixa det Josh sa", desc)
        self.assertNotIn("detaljer", desc)
        self.assertNotIn("Första", desc)
        self.assertIn("/files/aaa1111..bbb2222", desc)
        # Samma commit nästa koll: inget dubbelt.
        msgs, _, _ = step(gh, state, now="2026-01-01T12:01:00Z")
        self.assertEqual(msgs, [])

    def test_new_commit_after_review_gives_reviewer_the_turn(self):
        reviews = {1: [review(9, "CHANGES_REQUESTED", "Fixa")]}
        _, turn, state = step(FakeGitHub([pr(**at("aaa1111"))], reviews=reviews),
                              {"initialized": True, "prs": {"1": {"phase": "fix", "last_review_id": 9,
                                                                  "last_comment_id": 0, "head_sha": "aaa1111"}}})
        self.assertEqual(turn, CODER)
        gh = FakeGitHub([pr(**at("ccc3333"))], reviews=reviews,
                        commits={1: [commit("aaa1111", "a"), commit("bbb2222", "b"), commit("ccc3333", "c")]})
        msgs, turn, state = step(gh, state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual([m.role for m in msgs], [REVIEWER])
        self.assertIn("2 nya commits", msgs[0].content)
        # Turen ligger kvar hos granskaren tills hen svarar.
        _, turn, _ = step(gh, state, now="2026-01-01T12:05:00Z")
        self.assertEqual(turn, REVIEWER)

    def test_new_commit_after_approval_asks_for_new_review(self):
        reviews = {1: [review(9, "APPROVED")]}
        _, turn, state = step(FakeGitHub([pr(**at("aaa1111"))], reviews=reviews), EMPTY)
        self.assertEqual(turn, CODER)
        msgs, turn, _ = step(FakeGitHub([pr(**at("bbb2222"))], reviews=reviews), state)
        self.assertEqual(turn, REVIEWER)
        self.assertEqual([m.role for m in msgs], [REVIEWER])

    def test_push_and_approval_of_new_commit_between_runs_is_approved(self):
        # Push och Approve av det nya commitet hinner ske mellan två kollar.
        _, _, state = step(FakeGitHub([pr(**at("aaa1111"))]), EMPTY)
        approved = dict(review(9, "APPROVED", at="2026-01-01T12:03:00Z"), commit_id="bbb2222")
        gh = FakeGitHub([pr(**at("bbb2222"))], reviews={1: [approved]},
                        commits={1: [commit("aaa1111", "a"), commit("bbb2222", "b")]})
        msgs, turn, state = step(gh, state, now="2026-01-01T12:05:00Z")
        self.assertEqual([m.role for m in msgs], [CODER])
        self.assertIn("godkänd", msgs[0].content)
        self.assertEqual(turn, CODER)
        self.assertEqual(state["prs"]["1"]["phase"], bot.APPROVED)
        msgs, turn, _ = step(gh, state, now="2026-01-01T12:06:00Z")
        self.assertEqual(msgs, [])
        self.assertEqual(turn, CODER)

    def test_approval_of_previous_commit_then_push_between_runs_asks_for_review(self):
        _, _, state = step(FakeGitHub([pr(**at("aaa1111"))]), EMPTY)
        approved = dict(review(9, "APPROVED", at="2026-01-01T12:02:00Z"), commit_id="aaa1111")
        gh = FakeGitHub([pr(**at("bbb2222"))], reviews={1: [approved]},
                        commits={1: [commit("aaa1111", "a"), commit("bbb2222", "b")]})
        msgs, turn, state = step(gh, state, now="2026-01-01T12:05:00Z")
        self.assertEqual([m.role for m in msgs], [CODER, REVIEWER])
        self.assertIn("nytt commit", msgs[1].content)
        self.assertEqual(turn, REVIEWER)

    def test_force_push_shows_latest_commit(self):
        _, _, state = step(FakeGitHub([pr(**at("aaa1111"))]), EMPTY)
        gh = FakeGitHub([pr(**at("ddd4444"))], commits={1: [commit("xxx0000", "x"), commit("ddd4444", "Omskrivet")]})
        msgs, _, _ = step(gh, state)
        desc = msgs[0].embed["description"]
        self.assertIn("Omskrivet", desc)
        self.assertNotIn("`xxx0000`", desc)

    def test_state_without_head_sha_does_not_announce_commit(self):
        # Läge sparat innan commits räknades: första kollen sparar bara commit.
        old = {"initialized": True, "prs": {"1": {"phase": "review", "last_review_id": 0, "last_comment_id": 0}}}
        msgs, _, state = step(FakeGitHub([pr(**at("aaa1111"))]), old)
        self.assertEqual(msgs, [])
        self.assertEqual(state["prs"]["1"]["head_sha"], "aaa1111")

    def test_commit_on_draft_is_quiet(self):
        _, _, state = step(FakeGitHub([pr(draft=True, **at("aaa1111"))]), EMPTY)
        msgs, turn, _ = step(FakeGitHub([pr(draft=True, **at("bbb2222"))]), state)
        self.assertEqual(msgs, [])
        self.assertEqual(turn, CODER)

    def test_sends_to_right_channel_and_mentions_only_that_person(self):
        discord = FakeDiscord()
        state = run_once(CFG, FakeGitHub([pr()]), discord, EMPTY)
        channel, _, _, users = discord.sent[0]
        self.assertEqual(channel, "1002")
        self.assertEqual(users, [REVIEWER_ID])
        self.assertEqual(discord.avatars, [REVIEWER_ID])
        self.assertEqual(state["avatar"], REVIEWER)

    def test_avatar_not_changed_when_already_right(self):
        discord = FakeDiscord()
        run_once(CFG, FakeGitHub([]), discord, {**EMPTY, "avatar": CODER})
        self.assertEqual(discord.avatars, [])

    def test_rate_limited_avatar_is_retried_next_run(self):
        discord = FakeDiscord([HttpError("Discord", 429)])
        state = run_once(CFG, FakeGitHub([]), discord, EMPTY)
        self.assertIsNone(state["avatar"])
        state = run_once(CFG, FakeGitHub([]), discord, state)
        self.assertEqual(state["avatar"], CODER)
        self.assertEqual(discord.avatars, [CODER_ID])


def dmsg(id_, checks=0, me=False, content=""):
    """Ett Discord-meddelande med checks st ✅ (påhittat)."""
    reactions = [{"count": checks, "me": me, "emoji": {"id": None, "name": "✅"}}] if checks else []
    return {"id": id_, "content": content, "reactions": reactions}


def user(id_, is_bot=False):
    return {"id": id_, "bot": is_bot}


class HandoverTests(unittest.TestCase):
    """✅ på ett meddelande i Discord lämnar över turen."""

    def setUp(self):
        # Kollat en gång förut: inga ✅ fanns då.
        self.state = {**EMPTY, "avatar": CODER, "reactions": {"1001": {}, "1002": {}}}

    def run_with(self, discord, gh=None, state=None):
        return run_once(CFG, gh or FakeGitHub([]), discord, state or self.state)

    def test_coder_check_mark_hands_turn_to_reviewer(self):
        discord = FakeDiscord(channels={"1001": [dmsg("50", 1, content="Fixat det vi pratade om")]},
                              reactors={"50": [user(CODER_ID)]})
        state = self.run_with(discord)
        channel, content, embed, users = discord.sent[0]
        self.assertEqual((channel, users), ("1002", [REVIEWER_ID]))
        self.assertIn("Kodaren lämnade över turen", content)
        self.assertIn("Fixat det vi pratade om", embed["description"])
        self.assertIn("/1001/50", embed["url"])
        self.assertEqual(discord.avatars, [REVIEWER_ID])
        self.assertEqual(state["avatar"], REVIEWER)
        self.assertEqual(discord.acks, ["50"])

    def test_works_on_any_message_in_either_channel(self):
        # Granskaren reagerar på ett meddelande i kodarens kanal.
        discord = FakeDiscord(channels={"1001": [dmsg("60", 1)]}, reactors={"60": [user(REVIEWER_ID)]})
        state = self.run_with(discord, state={**self.state, "avatar": REVIEWER})
        self.assertEqual(discord.sent[0][0], "1001")
        self.assertEqual(state["avatar"], CODER)

    def test_same_message_hands_over_only_once(self):
        discord = FakeDiscord(channels={"1001": [dmsg("50", 1)]}, reactors={"50": [user(CODER_ID)]})
        state = self.run_with(discord)
        discord.channels["1001"] = [dmsg("50", 2, me=True)]
        discord.reactor_map["50"] = [user(CODER_ID), user(REVIEWER_ID)]
        self.run_with(discord, state=state)
        self.assertEqual(len(discord.sent), 1)

    def test_bot_and_strangers_do_not_count(self):
        discord = FakeDiscord(channels={"1001": [dmsg("50", 2)]},
                              reactors={"50": [user("999", is_bot=True), user("333")]})
        state = self.run_with(discord)
        self.assertEqual(discord.sent, [])
        self.assertEqual(state["avatar"], CODER)
        # Oförändrat antal: reaktionerna hämtas inte igen.
        self.run_with(discord, state=state)
        self.assertEqual(discord.reactor_calls, 1)

    def test_old_check_marks_are_ignored_first_time(self):
        discord = FakeDiscord(channels={"1001": [dmsg("50", 1)]}, reactors={"50": [user(CODER_ID)]})
        state = self.run_with(discord, state={**EMPTY, "avatar": CODER})
        self.assertEqual(discord.sent, [])
        self.run_with(discord, state=state)
        self.assertEqual(discord.sent, [])

    def test_turn_stays_until_something_happens_on_github(self):
        discord = FakeDiscord(channels={"1001": [dmsg("50", 1)]}, reactors={"50": [user(CODER_ID)]})
        state = self.run_with(discord)
        state = self.run_with(discord, state=state)
        self.assertEqual(state["avatar"], REVIEWER)
        # Ny PR -> GitHub tar över igen (här också granskarens tur).
        gh = FakeGitHub([pr()])
        state = self.run_with(discord, gh=gh, state=state)
        self.assertIsNone(state["manual"])
        # Granskaren skickar Request changes -> kodarens tur.
        gh.review_map = {1: [review(5, "CHANGES_REQUESTED", "Fixa X")]}
        state = self.run_with(discord, gh=gh, state=state)
        self.assertEqual(state["avatar"], CODER)

    def test_unreadable_channel_does_not_stop_github(self):
        discord = FakeDiscord(channels={"1001": HttpError("Discord", 403)})
        state = self.run_with(discord, gh=FakeGitHub([pr()]))
        self.assertEqual(state["avatar"], REVIEWER)
        self.assertEqual(state["reactions"]["1001"], {})


class ConfigTests(unittest.TestCase):
    def test_missing_secrets_are_named(self):
        with self.assertRaises(SystemExit) as ctx:
            Config.from_env({"DISCORD_BOT_TOKEN": "x"})
        self.assertIn("WATCH_REPO_TOKEN", str(ctx.exception.code))
        self.assertIn("BOT_CONFIG", str(ctx.exception.code))

    def test_bad_config_does_not_echo_its_content(self):
        with self.assertRaises(SystemExit) as ctx:
            Config.from_env({"DISCORD_BOT_TOKEN": "x", "WATCH_REPO_TOKEN": "y",
                             "BOT_CONFIG": '{"watch_repo": "hemligt/repo"}'})
        self.assertNotIn("hemligt", str(ctx.exception.code))

    def test_names_come_from_config(self):
        msgs, _, _ = poll(CFG, FakeGitHub([pr()]), EMPTY)
        self.assertIn("Kodaren", msgs[0].embed["description"])


class StateTests(unittest.TestCase):
    def test_encrypted_state_round_trips_and_hides_content(self):
        state = {"initialized": True, "prs": {"42": {"phase": "fix", "last_review_id": 7}}}
        blob = bot.encrypt_state(state, "token")
        raw = bot.base64.b64decode(blob)
        self.assertNotIn(b'"42"', raw)
        self.assertNotIn(b"phase", raw)
        self.assertEqual(bot.decrypt_state(blob, "token"), state)

    def test_wrong_key_or_tampering_gives_empty_state(self):
        blob = bot.encrypt_state({"initialized": True}, "token")
        self.assertEqual(bot.decrypt_state(blob, "annan"), {})
        self.assertEqual(bot.decrypt_state(b"skrap", "token"), {})

    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.from_env({"TURN_BOT_DRY_RUN": "1", "BOT_CONFIG": BOT_CONFIG,
                                   "DISCORD_BOT_TOKEN": "t", "STATE_FILE": f"{tmp}/s.bin"})
            self.assertEqual(bot.load_state(cfg), {})
            bot.save_state(cfg, {"initialized": True})
            self.assertEqual(bot.load_state(cfg), {"initialized": True})

    def test_errors_never_include_urls(self):
        err = HttpError("GitHub", 404)
        self.assertEqual(str(err), "GitHub svarade 404")


if __name__ == "__main__":
    unittest.main()
