#!/usr/bin/env python3
"""Sync GitHub issue/PR events into Feishu topic threads."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import textwrap
from datetime import UTC, datetime
from typing import Any
from urllib import error, parse, request


FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
EVENT_TTL_SECONDS = 7 * 24 * 60 * 60
ROOT_BODY_LIMIT = 12000
REPLY_BODY_LIMIT = 6000
CARD_TITLE_LIMIT = 180

HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
HTML_TAG_RE = re.compile(r"<[^>]+>")
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)

REVIEW_STATES = {
    "approved": "Approved",
    "changes_requested": "Changes Requested",
    "commented": "Commented",
    "dismissed": "Dismissed",
}


class SyncError(RuntimeError):
    """Raised when the sync pipeline cannot continue."""


@dataclasses.dataclass(frozen=True)
class GitHubObjectRef:
    repo: str
    kind: str
    number: int

    @property
    def mapping_key(self) -> str:
        return f"github:feishu:thread:{self.repo}:{self.kind}:{self.number}"


@dataclasses.dataclass(frozen=True)
class NormalizedEvent:
    event_id: str
    ref: GitHubObjectRef
    root_title: str
    root_body: str
    root_url: str
    root_author: str
    root_state: str
    root_updated_at: str
    root_kind_label: str
    card_template: str
    action: str
    reply_title: str | None = None
    reply_body: str | None = None
    reply_url: str | None = None
    reply_actor: str | None = None
    reply_time: str | None = None
    patch_root: bool = False
    create_root_only: bool = False


def _sha1(*parts: str) -> str:
    digest = hashlib.sha1()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SyncError(f"missing required environment variable: {name}")
    return value


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _trim(text: str | None) -> str:
    if not text:
        return ""
    return text.strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n\n...[truncated, see GitHub for full content]"
    return text[: max(0, limit - len(suffix))].rstrip() + suffix


def _safe_title(prefix: str, title: str) -> str:
    text = f"{prefix} {title}".strip()
    if len(text) <= CARD_TITLE_LIMIT:
        return text
    return text[: CARD_TITLE_LIMIT - 3].rstrip() + "..."


def github_md_to_lark_md(markdown: str, *, limit: int) -> str:
    text = _trim(markdown)
    if not text:
        return "_No description provided._"

    text = text.replace("\r\n", "\n")
    text = HTML_COMMENT_RE.sub("", text)
    text = text.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = IMAGE_RE.sub(lambda m: f"[Image: {m.group(1) or 'link'}]({m.group(2)})", text)
    text = HEADING_RE.sub(lambda m: f"**{m.group(2).strip()}**", text)
    text = HTML_TAG_RE.sub("", text)
    text = text.strip()

    if not text:
        return "_No description provided._"

    return _truncate(text, limit)


def _render_meta_lines(event: NormalizedEvent) -> str:
    return "\n".join(
        [
            f"**Type:** {event.root_kind_label}",
            f"**Status:** {event.root_state}",
            f"**Author:** {event.root_author}",
            f"**Repository:** {event.ref.repo}",
            f"**Updated:** {event.root_updated_at}",
            f"[Open on GitHub]({event.root_url})",
        ]
    )


def _card(title: str, template: str, summary_md: str, body_md: str, button_url: str) -> dict[str, Any]:
    return {
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": title,
            },
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": summary_md,
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {
                            "tag": "plain_text",
                            "content": "Open in GitHub",
                        },
                        "type": "primary",
                        "url": button_url,
                    }
                ],
            },
            {"tag": "hr"},
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": body_md,
                },
            },
        ],
    }


def build_root_card(event: NormalizedEvent) -> dict[str, Any]:
    title = _safe_title(f"[{event.root_kind_label} #{event.ref.number}]", event.root_title)
    return _card(
        title=title,
        template=event.card_template,
        summary_md=_render_meta_lines(event),
        body_md=github_md_to_lark_md(event.root_body, limit=ROOT_BODY_LIMIT),
        button_url=event.root_url,
    )


def build_reply_card(event: NormalizedEvent) -> dict[str, Any]:
    if not event.reply_title or not event.reply_url:
        raise SyncError("reply card requested for event without reply metadata")

    header = _safe_title(f"[{event.root_kind_label} #{event.ref.number}]", event.reply_title)
    summary = "\n".join(
        [
            f"**Event:** {event.reply_title}",
            f"**Actor:** {event.reply_actor or event.root_author}",
            f"**Time:** {event.reply_time or event.root_updated_at}",
            f"[Open on GitHub]({event.reply_url})",
        ]
    )
    body = github_md_to_lark_md(event.reply_body or "", limit=REPLY_BODY_LIMIT)
    return _card(
        title=header,
        template=event.card_template,
        summary_md=summary,
        body_md=body,
        button_url=event.reply_url,
    )


class MinimalRedisClient:
    """Minimal Redis client for GET/SET with RESP2 over TCP/TLS."""

    def __init__(self, redis_url: str):
        parsed = parse.urlparse(redis_url)
        if parsed.scheme not in {"redis", "rediss"}:
            raise SyncError("REDIS_URL must use redis:// or rediss://")

        self.scheme = parsed.scheme
        self.host = parsed.hostname or "localhost"
        self.port = parsed.port or 6379
        self.username = parse.unquote(parsed.username) if parsed.username else None
        self.password = parse.unquote(parsed.password) if parsed.password else None
        self.database = int(parsed.path.lstrip("/") or "0")

    def _connect(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=10)
        sock.settimeout(10)
        if self.scheme == "rediss":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=self.host)
        return sock

    @staticmethod
    def _encode(parts: list[str]) -> bytes:
        payload = [f"*{len(parts)}\r\n".encode("utf-8")]
        for part in parts:
            encoded = part.encode("utf-8")
            payload.append(f"${len(encoded)}\r\n".encode("utf-8"))
            payload.append(encoded)
            payload.append(b"\r\n")
        return b"".join(payload)

    @staticmethod
    def _read_line(sock_file: Any) -> bytes:
        line = sock_file.readline()
        if not line:
            raise SyncError("unexpected EOF from Redis")
        return line[:-2]

    def _read_response(self, sock_file: Any) -> Any:
        prefix = sock_file.read(1)
        if not prefix:
            raise SyncError("empty response from Redis")

        if prefix == b"+":
            return self._read_line(sock_file).decode("utf-8")
        if prefix == b"-":
            raise SyncError(f"redis error: {self._read_line(sock_file).decode('utf-8')}")
        if prefix == b":":
            return int(self._read_line(sock_file))
        if prefix == b"$":
            length = int(self._read_line(sock_file))
            if length == -1:
                return None
            data = sock_file.read(length)
            sock_file.read(2)
            return data.decode("utf-8")
        if prefix == b"*":
            count = int(self._read_line(sock_file))
            if count == -1:
                return None
            return [self._read_response(sock_file) for _ in range(count)]
        raise SyncError(f"unsupported Redis response prefix: {prefix!r}")

    def command(self, *parts: str) -> Any:
        with self._connect() as sock:
            sock_file = sock.makefile("rwb")
            if self.password:
                auth_args = ["AUTH"]
                if self.username:
                    auth_args.append(self.username)
                auth_args.append(self.password)
                sock_file.write(self._encode(auth_args))
                sock_file.flush()
                self._read_response(sock_file)
            if self.database:
                sock_file.write(self._encode(["SELECT", str(self.database)]))
                sock_file.flush()
                self._read_response(sock_file)

            sock_file.write(self._encode([str(p) for p in parts]))
            sock_file.flush()
            return self._read_response(sock_file)


class RedisKVStore:
    """Store thread mappings and dedupe keys in Redis."""

    def __init__(self, redis_url: str):
        self._client = MinimalRedisClient(redis_url)

    def claim_event(self, event_id: str, ttl_seconds: int = EVENT_TTL_SECONDS) -> bool:
        key = f"github:feishu:event:{event_id}"
        result = self._client.command("SET", key, "1", "EX", str(ttl_seconds), "NX")
        return result == "OK"

    def get_root_message_id(self, ref: GitHubObjectRef) -> str | None:
        value = self._client.command("GET", ref.mapping_key)
        if value is None or value == "":
            return None
        return str(value)

    def set_root_message_id(self, ref: GitHubObjectRef, message_id: str) -> None:
        self._client.command("SET", ref.mapping_key, message_id)


class FeishuClient:
    """Minimal Feishu app client for cards and replies."""

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._tenant_access_token: str | None = None

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        url = f"{FEISHU_API_BASE}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{parse.urlencode(query)}"
        data = None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self.tenant_access_token()}"
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace")
            raise SyncError(f"feishu http error {exc.code}: {response_body}") from exc
        except error.URLError as exc:
            raise SyncError(f"feishu request failed: {exc}") from exc

        code = payload.get("code", 0)
        if code != 0:
            raise SyncError(f"feishu api error code={code} msg={payload.get('msg', 'unknown')}")
        return payload

    def tenant_access_token(self) -> str:
        if self._tenant_access_token:
            return self._tenant_access_token
        payload = self._request(
            "POST",
            "auth/v3/tenant_access_token/internal",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
            authenticated=False,
        )
        token = payload.get("tenant_access_token")
        if not token:
            raise SyncError("missing tenant_access_token in Feishu response")
        self._tenant_access_token = token
        return token

    @staticmethod
    def _card_payload(card: dict[str, Any], uuid: str) -> dict[str, Any]:
        return {
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
            "uuid": uuid,
        }

    def send_card(self, chat_id: str, card: dict[str, Any], *, uuid: str) -> str:
        body = self._card_payload(card, uuid)
        body["receive_id"] = chat_id
        payload = self._request(
            "POST",
            "im/v1/messages",
            query={"receive_id_type": "chat_id"},
            body=body,
        )
        message_id = payload.get("data", {}).get("message_id")
        if not message_id:
            raise SyncError("Feishu create message response missing message_id")
        return str(message_id)

    def reply_card(self, message_id: str, card: dict[str, Any], *, uuid: str) -> None:
        body = self._card_payload(card, uuid)
        body["reply_in_thread"] = True
        self._request("POST", f"im/v1/messages/{message_id}/reply", body=body)

    def patch_card(self, message_id: str, card: dict[str, Any]) -> None:
        self._request(
            "PATCH",
            f"im/v1/messages/{message_id}",
            body={
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )


class GitHubFeishuTopicSync:
    """Orchestrate dedupe, root topic creation, and threaded replies."""

    def __init__(self, store: RedisKVStore, client: FeishuClient, chat_id: str):
        self.store = store
        self.client = client
        self.chat_id = chat_id

    def process(self, event: NormalizedEvent) -> str:
        if not self.store.claim_event(event.event_id):
            return "deduplicated"

        root_message_id = self.store.get_root_message_id(event.ref)

        if event.create_root_only:
            card = build_root_card(event)
            if root_message_id:
                self.client.patch_card(root_message_id, card)
                return "patched-root"
            new_message_id = self.client.send_card(self.chat_id, card, uuid=event.event_id)
            self.store.set_root_message_id(event.ref, new_message_id)
            return "created-root"

        if not root_message_id:
            root_card = build_root_card(event)
            root_message_id = self.client.send_card(
                self.chat_id, root_card, uuid=f"{event.event_id}:root"
            )
            self.store.set_root_message_id(event.ref, root_message_id)

        if event.patch_root:
            self.client.patch_card(root_message_id, build_root_card(event))

        self.client.reply_card(
            root_message_id,
            build_reply_card(event),
            uuid=f"{event.event_id}:reply",
        )
        return "replied"


def _format_time(raw: str | None) -> str:
    if not raw:
        return _now_iso()
    return raw


def _kind_label(kind: str) -> str:
    return "PR" if kind == "pr" else "Issue"


def _root_state_from_issue(issue: dict[str, Any]) -> str:
    return "Closed" if issue.get("state") == "closed" else "Open"


def _root_state_from_pr(pr: dict[str, Any]) -> str:
    if pr.get("state") == "closed":
        return "Merged" if pr.get("merged") else "Closed"
    return "Open"


def _card_template(kind: str, state: str) -> str:
    if state == "Merged":
        return "green"
    if state == "Closed":
        return "grey"
    return "turquoise" if kind == "pr" else "blue"


def _event_id_for_open(kind: str, object_id: Any, created_at: str | None) -> str:
    return _sha1(kind, "opened", str(object_id), _format_time(created_at))


def _event_id_for_close(kind: str, object_id: Any, state: str, updated_at: str | None) -> str:
    return _sha1(kind, "closed", str(object_id), state, _format_time(updated_at))


def _normalize_issues(payload: dict[str, Any]) -> NormalizedEvent | None:
    issue = payload["issue"]
    action = payload["action"]
    ref = GitHubObjectRef(payload["repository"]["full_name"], "issue", int(issue["number"]))
    state = _root_state_from_issue(issue)
    common = dict(
        ref=ref,
        root_title=_trim(issue.get("title")) or f"Issue #{issue['number']}",
        root_body=issue.get("body") or "",
        root_url=issue.get("html_url") or "",
        root_author=issue.get("user", {}).get("login") or "unknown",
        root_state=state,
        root_updated_at=_format_time(issue.get("updated_at") or issue.get("created_at")),
        root_kind_label=_kind_label(ref.kind),
        card_template=_card_template(ref.kind, state),
    )
    if action == "opened":
        return NormalizedEvent(
            event_id=_event_id_for_open("issue", issue["id"], issue.get("created_at")),
            action=action,
            create_root_only=True,
            **common,
        )
    if action == "closed":
        return NormalizedEvent(
            event_id=_event_id_for_close("issue", issue["id"], state, issue.get("closed_at")),
            action=action,
            reply_title="Issue closed",
            reply_body=f"Issue status changed to {state}.\n\n[View issue]({issue.get('html_url')})",
            reply_url=issue.get("html_url") or "",
            reply_actor=payload.get("sender", {}).get("login") or common["root_author"],
            reply_time=_format_time(issue.get("closed_at") or issue.get("updated_at")),
            patch_root=True,
            **common,
        )
    return None


def _normalize_issue_comment(payload: dict[str, Any]) -> NormalizedEvent | None:
    if payload.get("action") != "created":
        return None

    issue = payload["issue"]
    comment = payload["comment"]
    is_pr = bool(issue.get("pull_request"))
    kind = "pr" if is_pr else "issue"
    state = _root_state_from_issue(issue)
    ref = GitHubObjectRef(payload["repository"]["full_name"], kind, int(issue["number"]))
    return NormalizedEvent(
        event_id=_sha1("issue_comment", str(comment["id"]), payload["action"]),
        ref=ref,
        root_title=_trim(issue.get("title")) or f"{_kind_label(kind)} #{issue['number']}",
        root_body=issue.get("body") or "",
        root_url=issue.get("html_url") or "",
        root_author=issue.get("user", {}).get("login") or "unknown",
        root_state=state,
        root_updated_at=_format_time(issue.get("updated_at") or issue.get("created_at")),
        root_kind_label=_kind_label(kind),
        card_template=_card_template(kind, state),
        action=payload["action"],
        reply_title=f"{_kind_label(kind)} comment",
        reply_body=comment.get("body") or "",
        reply_url=comment.get("html_url") or issue.get("html_url") or "",
        reply_actor=comment.get("user", {}).get("login") or "unknown",
        reply_time=_format_time(comment.get("created_at")),
    )


def _normalize_pull_request(payload: dict[str, Any]) -> NormalizedEvent | None:
    pr = payload["pull_request"]
    action = payload["action"]
    ref = GitHubObjectRef(payload["repository"]["full_name"], "pr", int(pr["number"]))
    state = _root_state_from_pr(pr)
    common = dict(
        ref=ref,
        root_title=_trim(pr.get("title")) or f"PR #{pr['number']}",
        root_body=pr.get("body") or "",
        root_url=pr.get("html_url") or "",
        root_author=pr.get("user", {}).get("login") or "unknown",
        root_state=state,
        root_updated_at=_format_time(pr.get("updated_at") or pr.get("created_at")),
        root_kind_label=_kind_label(ref.kind),
        card_template=_card_template(ref.kind, state),
    )
    if action == "opened":
        return NormalizedEvent(
            event_id=_event_id_for_open("pr", pr["id"], pr.get("created_at")),
            action=action,
            create_root_only=True,
            **common,
        )
    if action == "closed":
        reply_title = "PR merged" if state == "Merged" else "PR closed"
        reply_body = f"Pull request status changed to {state}.\n\n[View pull request]({pr.get('html_url')})"
        return NormalizedEvent(
            event_id=_event_id_for_close("pr", pr["id"], state, pr.get("closed_at")),
            action=action,
            reply_title=reply_title,
            reply_body=reply_body,
            reply_url=pr.get("html_url") or "",
            reply_actor=payload.get("sender", {}).get("login") or common["root_author"],
            reply_time=_format_time(pr.get("closed_at") or pr.get("updated_at")),
            patch_root=True,
            **common,
        )
    return None


def _normalize_pull_request_review(payload: dict[str, Any]) -> NormalizedEvent | None:
    if payload.get("action") != "submitted":
        return None

    pr = payload["pull_request"]
    review = payload["review"]
    state = _root_state_from_pr(pr)
    review_state = REVIEW_STATES.get(review.get("state"), _trim(review.get("state")).title())
    ref = GitHubObjectRef(payload["repository"]["full_name"], "pr", int(pr["number"]))
    review_body = review.get("body") or f"Review submitted with state: {review_state}."
    return NormalizedEvent(
        event_id=_sha1("pr_review", str(review["id"]), review.get("state", "")),
        ref=ref,
        root_title=_trim(pr.get("title")) or f"PR #{pr['number']}",
        root_body=pr.get("body") or "",
        root_url=pr.get("html_url") or "",
        root_author=pr.get("user", {}).get("login") or "unknown",
        root_state=state,
        root_updated_at=_format_time(pr.get("updated_at") or pr.get("created_at")),
        root_kind_label="PR",
        card_template=_card_template("pr", state),
        action=payload["action"],
        reply_title=f"Review: {review_state}",
        reply_body=review_body,
        reply_url=review.get("html_url") or pr.get("html_url") or "",
        reply_actor=review.get("user", {}).get("login") or "unknown",
        reply_time=_format_time(review.get("submitted_at")),
    )


def _normalize_pull_request_review_comment(payload: dict[str, Any]) -> NormalizedEvent | None:
    if payload.get("action") != "created":
        return None

    pr = payload["pull_request"]
    comment = payload["comment"]
    state = _root_state_from_pr(pr)
    ref = GitHubObjectRef(payload["repository"]["full_name"], "pr", int(pr["number"]))
    path = comment.get("path")
    position = comment.get("line") or comment.get("original_line")
    location = ""
    if path:
        location = path
        if position:
            location = f"{location}:{position}"
    prefix = "Review comment"
    if location:
        prefix = f"Review comment on {location}"
    return NormalizedEvent(
        event_id=_sha1("pr_review_comment", str(comment["id"]), payload["action"]),
        ref=ref,
        root_title=_trim(pr.get("title")) or f"PR #{pr['number']}",
        root_body=pr.get("body") or "",
        root_url=pr.get("html_url") or "",
        root_author=pr.get("user", {}).get("login") or "unknown",
        root_state=state,
        root_updated_at=_format_time(pr.get("updated_at") or pr.get("created_at")),
        root_kind_label="PR",
        card_template=_card_template("pr", state),
        action=payload["action"],
        reply_title=prefix,
        reply_body=comment.get("body") or "",
        reply_url=comment.get("html_url") or pr.get("html_url") or "",
        reply_actor=comment.get("user", {}).get("login") or "unknown",
        reply_time=_format_time(comment.get("created_at")),
    )


def normalize_github_event(event_name: str, payload: dict[str, Any]) -> NormalizedEvent | None:
    if event_name == "issues":
        return _normalize_issues(payload)
    if event_name == "issue_comment":
        return _normalize_issue_comment(payload)
    if event_name == "pull_request":
        return _normalize_pull_request(payload)
    if event_name == "pull_request_review":
        return _normalize_pull_request_review(payload)
    if event_name == "pull_request_review_comment":
        return _normalize_pull_request_review_comment(payload)
    return None


def _load_event_payload(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--event-path",
        default=os.getenv("GITHUB_EVENT_PATH"),
        help="Path to GitHub event payload JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if not args.event_path:
        raise SyncError("missing --event-path and GITHUB_EVENT_PATH")

    event_name = _env("GITHUB_EVENT_NAME")
    payload = _load_event_payload(args.event_path)
    normalized = normalize_github_event(event_name, payload)
    if normalized is None:
        print(f"Skipping unsupported action for event {event_name}")
        return 0

    sync = GitHubFeishuTopicSync(
        store=RedisKVStore(_env("REDIS_URL")),
        client=FeishuClient(_env("FEISHU_APP_ID"), _env("FEISHU_APP_SECRET")),
        chat_id=_env("FEISHU_CHAT_ID"),
    )
    result = sync.process(normalized)
    print(
        textwrap.dedent(
            f"""\
            Synced GitHub event:
              repo={normalized.ref.repo}
              object={normalized.ref.kind}#{normalized.ref.number}
              action={normalized.action}
              result={result}
            """
        ).strip()
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SyncError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
