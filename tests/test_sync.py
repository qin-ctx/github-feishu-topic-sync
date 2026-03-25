from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_feishu_topic_sync.sync import (  # noqa: E402
    GitHubFeishuTopicSync,
    GitHubObjectRef,
    NormalizedEvent,
    build_reply_card,
    build_root_card,
    github_md_to_lark_md,
    normalize_github_event,
)


def test_normalize_issue_opened_creates_root_only():
    payload = {
        "action": "opened",
        "repository": {"full_name": "volcengine/OpenViking"},
        "issue": {
            "id": 101,
            "number": 12,
            "title": "Bug report",
            "body": "Issue **body**",
            "html_url": "https://github.com/volcengine/OpenViking/issues/12",
            "state": "open",
            "created_at": "2026-03-25T10:00:00Z",
            "updated_at": "2026-03-25T10:00:00Z",
            "user": {"login": "alice"},
        },
    }

    event = normalize_github_event("issues", payload)

    assert event is not None
    assert event.ref == GitHubObjectRef("volcengine/OpenViking", "issue", 12)
    assert event.create_root_only is True
    assert event.root_state == "Open"


def test_normalize_issue_comment_on_pull_request_targets_pr_thread():
    payload = {
        "action": "created",
        "repository": {"full_name": "volcengine/OpenViking"},
        "issue": {
            "number": 42,
            "title": "Improve parser",
            "body": "PR body",
            "html_url": "https://github.com/volcengine/OpenViking/pull/42",
            "state": "open",
            "created_at": "2026-03-25T10:00:00Z",
            "updated_at": "2026-03-25T11:00:00Z",
            "user": {"login": "alice"},
            "pull_request": {"url": "https://api.github.com/repos/volcengine/OpenViking/pulls/42"},
        },
        "comment": {
            "id": 9001,
            "body": "Looks good",
            "html_url": "https://github.com/volcengine/OpenViking/pull/42#issuecomment-9001",
            "created_at": "2026-03-25T11:00:00Z",
            "user": {"login": "bob"},
        },
    }

    event = normalize_github_event("issue_comment", payload)

    assert event is not None
    assert event.ref.kind == "pr"
    assert event.reply_title == "PR comment"


def test_markdown_conversion_strips_comments_and_images():
    markdown = """
<!-- hidden -->
# Heading
Hello
![diagram](https://example.com/a.png)
<br>
<details><summary>foo</summary>bar</details>
"""

    converted = github_md_to_lark_md(markdown, limit=4000)

    assert "<!--" not in converted
    assert "**Heading**" in converted
    assert "[Image: diagram](https://example.com/a.png)" in converted
    assert "foobar" in converted


def test_build_cards_include_state_and_link():
    event = NormalizedEvent(
        event_id="evt-1",
        ref=GitHubObjectRef("volcengine/OpenViking", "pr", 5),
        root_title="Add feature",
        root_body="PR body",
        root_url="https://github.com/volcengine/OpenViking/pull/5",
        root_author="alice",
        root_state="Merged",
        root_updated_at="2026-03-25T12:00:00Z",
        root_kind_label="PR",
        card_template="green",
        action="closed",
        reply_title="PR merged",
        reply_body="Merged by maintainer",
        reply_url="https://github.com/volcengine/OpenViking/pull/5",
        reply_actor="maintainer",
        reply_time="2026-03-25T12:00:00Z",
        patch_root=True,
    )

    root_card = build_root_card(event)
    reply_card = build_reply_card(event)

    assert "**Status:** Merged" in root_card["elements"][0]["text"]["content"]
    assert reply_card["elements"][1]["actions"][0]["url"] == event.reply_url


class _FakeStore:
    def __init__(self):
        self.claimed = set()
        self.root_ids: dict[str, str] = {}

    def claim_event(self, event_id: str, ttl_seconds: int = 0) -> bool:
        if event_id in self.claimed:
            return False
        self.claimed.add(event_id)
        return True

    def get_root_message_id(self, ref: GitHubObjectRef) -> str | None:
        return self.root_ids.get(ref.mapping_key)

    def set_root_message_id(self, ref: GitHubObjectRef, message_id: str) -> None:
        self.root_ids[ref.mapping_key] = message_id


class _FakeClient:
    def __init__(self):
        self.created = []
        self.replied = []
        self.patched = []

    def send_card(self, chat_id: str, card: dict, *, uuid: str) -> str:
        self.created.append((chat_id, card, uuid))
        return "om_root_1"

    def reply_card(self, message_id: str, card: dict, *, uuid: str) -> None:
        self.replied.append((message_id, card, uuid))

    def patch_card(self, message_id: str, card: dict) -> None:
        self.patched.append((message_id, card))


def test_sync_backfills_root_and_replies_when_mapping_missing():
    store = _FakeStore()
    client = _FakeClient()
    sync = GitHubFeishuTopicSync(store=store, client=client, chat_id="oc_test")
    event = NormalizedEvent(
        event_id="evt-2",
        ref=GitHubObjectRef("volcengine/OpenViking", "issue", 9),
        root_title="Broken docs",
        root_body="body",
        root_url="https://github.com/volcengine/OpenViking/issues/9",
        root_author="alice",
        root_state="Open",
        root_updated_at="2026-03-25T12:00:00Z",
        root_kind_label="Issue",
        card_template="blue",
        action="created",
        reply_title="Issue comment",
        reply_body="Need fix",
        reply_url="https://github.com/volcengine/OpenViking/issues/9#issuecomment-1",
        reply_actor="bob",
        reply_time="2026-03-25T12:01:00Z",
    )

    result = sync.process(event)

    assert result == "replied"
    assert len(client.created) == 1
    assert len(client.replied) == 1

