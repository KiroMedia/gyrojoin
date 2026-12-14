#!/usr/bin/env python3
"""Publish GitHub releases to one Telegram forum topic. Standard library only."""
import argparse
import base64
import copy
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

STATE_BRANCH = "telegram-release-state"
STATE_FILE = "telegram-state.json"
INSTALLERS = (".zip", ".dmg", ".pkg", ".exe", ".msi", ".appimage", ".deb", ".rpm", ".tar.gz")


class APIError(RuntimeError):
    def __init__(self, service, status, message):
        super().__init__(f"{service}: {status}: {message}")
        self.status = status


def request(url, payload=None, token=None, method=None, service="GitHub"):
    headers = {"User-Agent": "KiRo-Software-Release-Bot", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        # Never include the request URL: Telegram embeds the bot credential in it.
        try:
            body = json.loads(error.read())
            description = body.get("description", body.get("message", "Request failed"))
        except (ValueError, UnicodeError):
            description = "Request failed"
        raise APIError(service, error.code, description) from None
    except (OSError, ValueError):
        raise APIError(service, "connection", "Response unavailable; request may have completed") from None
    if service == "Telegram":
        if not result.get("ok"):
            raise APIError(service, result.get("error_code"), result.get("description", "Request failed"))
        return result["result"]
    return result


class GitHub:
    def __init__(self, repository, token=None):
        self.repository = repository
        self.token = token

    def call(self, path, payload=None, method=None):
        return request("https://api.github.com/repos/" + self.repository + path,
                       payload, self.token, method)

    def releases(self):
        releases = []
        for page in range(1, 11):
            batch = self.call(f"/releases?per_page=100&page={page}")
            releases.extend(batch)
            if len(batch) < 100:
                return releases
        raise RuntimeError("Too many releases; refusing an incomplete release history")


class Store:
    def __init__(self, github):
        self.github = github
        self.sha = None

    def load(self):
        try:
            result = self.github.call("/contents/" + STATE_FILE + "?ref=" + STATE_BRANCH)
        except APIError as error:
            if error.status != 404:
                raise
            try:
                self.github.call("/git/ref/heads/" + STATE_BRANCH)
            except APIError as branch_error:
                if branch_error.status != 404:
                    raise
                repo = self.github.call("")
                ref = self.github.call("/git/ref/heads/" + repo["default_branch"])
                self.github.call("/git/refs", {"ref": "refs/heads/" + STATE_BRANCH,
                                               "sha": ref["object"]["sha"]})
            return None
        self.sha = result["sha"]
        return json.loads(base64.b64decode(result["content"]))

    def save(self, state):
        payload = {"message": "Update Telegram release delivery state",
                   "branch": STATE_BRANCH,
                   "content": base64.b64encode(
                       (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode()
                   ).decode()}
        if self.sha:
            payload["sha"] = self.sha
        result = self.github.call("/contents/" + STATE_FILE, payload, "PUT")
        self.sha = result["content"]["sha"]


class Telegram:
    def __init__(self, token, chat_id, thread_id):
        self.token = token
        self.chat_id = chat_id
        self.thread_id = thread_id

    def call(self, method, **payload):
        return request("https://api.telegram.org/bot" + self.token + "/" + method,
                       {"chat_id": self.chat_id, **payload}, service="Telegram")

    def send(self, post):
        return self.call("sendMessage", message_thread_id=self.thread_id,
                         text=post["text"], parse_mode="HTML",
                         reply_markup=post["reply_markup"],
                         link_preview_options={"is_disabled": True})

    def pin(self, message_id):
        return self.call("pinChatMessage", message_id=message_id, disable_notification=True)

    def unpin(self, message_id):
        return self.call("unpinChatMessage", message_id=message_id)

    def edit(self, post, text=None):
        try:
            return self.call("editMessageText", message_id=post["message_id"],
                             text=text or post["text"], parse_mode="HTML",
                             reply_markup=post["reply_markup"],
                             link_preview_options={"is_disabled": True})
        except APIError as error:
            if error.status == 400 and "message is not modified" in str(error).lower():
                return True
            raise


def assets_for(release):
    return [asset for asset in release.get("assets", [])
            if asset.get("state") == "uploaded"
            and asset.get("size", 0) > 0
            and asset.get("name", "").lower().endswith(INSTALLERS)
            and asset.get("browser_download_url", "").startswith("https://github.com/")]


def asset_label(asset):
    name = asset["name"].lower()
    if any(part in name for part in ("macos", ".dmg", ".pkg", "darwin")):
        platform = "macOS"
        if any(part in name for part in ("applesilicon", "apple_silicon", "arm64", "aarch64")):
            platform += " · Apple Silicon"
        elif any(part in name for part in ("intel", "x86_64", "amd64")):
            platform += " · Intel"
    elif any(part in name for part in (".exe", ".msi", "windows")):
        platform = "Windows"
    elif any(part in name for part in ("linux", ".appimage", ".deb", ".rpm")):
        platform = "Linux"
    else:
        platform = asset["name"]
    extension = next((ext.upper().lstrip(".") for ext in INSTALLERS if name.endswith(ext)), "")
    return ("⬇️ Скачать " + extension + " · " + platform)[:60]


def clean_notes(body):
    """Treat release Markdown as data, never as Telegram markup or instructions."""
    lines = []
    for line in (body or "").splitlines():
        heading = re.match(r"^\s*#{1,6}\s+(.+?)\s*$", line)
        if heading and heading.group(1).strip().lower() in ("что нового", "what's new", "changelog"):
            continue
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"^\s*#{1,6}\s*", "", line)
        line = line.replace("**", "").replace("__", "").replace("`", "").strip()
        if not line:
            continue
        if line.startswith(("- ", "* ", "+ ")):
            line = line[2:]
        lines.append("• " + html.escape(line))
    return "\n".join(lines)


def make_post(release, app_name):
    title = release.get("name") or f"{app_name} {release['tag_name']}"
    if app_name.lower() not in title.lower():
        title = app_name + " · " + title
    status = "🧪 Бета-версия" if release.get("prerelease") else "✅ Стабильная версия"
    text = f"<b>{html.escape(title[:160])}</b>\n{status}\n\n<b>Что нового</b>\n"
    notes = clean_notes(release.get("body"))
    if not notes:
        notes = "Список изменений пока не опубликован."
    # Leave space for the superseded notice, including escaped characters.
    if len(notes) > 2700:
        notes = html.escape(re.sub(r"<[^>]*>", "", html.unescape(notes))[:2400]) + "…\nПолный список — по кнопке ниже."
    text += notes
    buttons = [[{"text": asset_label(asset), "url": asset["browser_download_url"]}]
               for asset in assets_for(release)]
    buttons.append([{"text": "📋 Релиз на GitHub", "url": release["html_url"]}])
    return {"release_id": release["id"], "tag": release["tag_name"],
            "text": text, "reply_markup": {"inline_keyboard": buttons}}


def fingerprint(post):
    return hashlib.sha256(json.dumps(post, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def message_link(chat_id, thread_id, message_id):
    internal = str(chat_id)
    if not internal.startswith("-100"):
        raise ValueError("Expected a Telegram supergroup chat id")
    return f"https://t.me/c/{internal[4:]}/{thread_id}/{message_id}"


class Publisher:
    def __init__(self, store, telegram, repository):
        self.store = store
        self.telegram = telegram
        self.destination = {"repository": repository, "chat_id": telegram.chat_id,
                            "thread_id": telegram.thread_id}

    def resume(self, state):
        pending = state.get("pending")
        if not pending:
            return
        if pending["phase"] == "sending":
            raise RuntimeError(
                "Delivery outcome is uncertain. Check the topic and recover the message id "
                "with --recover-message-id before retrying; no duplicate was sent."
            )
        post = pending["post"]
        self.telegram.pin(post["message_id"])
        previous = state.get("current")
        if previous:
            link = message_link(self.telegram.chat_id, self.telegram.thread_id, post["message_id"])
            notice = '\n\n<b>↗️ Вышла новая версия</b> → <a href="' + link + '">Перейти к обновлению</a>'
            self.telegram.edit(previous, previous["text"] + notice)
            self.telegram.unpin(previous["message_id"])
        state["current"] = post
        state["seen_ids"].append(post["release_id"])
        state["pending"] = None
        self.store.save(state)
        print("Published and pinned:", post["tag"])

    def run(self, releases, app_name, recover_message_id=None):
        releases = sorted((r for r in releases if not r.get("draft") and r.get("published_at")),
                          key=lambda r: (r["published_at"], r["id"]))
        state = self.store.load()
        if state is None:
            if not releases or not assets_for(releases[-1]):
                print("Waiting for a published release with an installer")
                return
            # Initial activation posts only the newest release, never the backlog.
            state = {"schema": 1, "destination": self.destination,
                     "seen_ids": [r["id"] for r in releases[:-1]],
                     "current": None, "pending": None}
            self.store.save(state)
        if state.get("schema") != 1 or state.get("destination") != self.destination:
            raise RuntimeError("State schema or destination mismatch")
        if recover_message_id is not None:
            if not state.get("pending") or state["pending"]["phase"] != "sending":
                raise RuntimeError("There is no uncertain send to recover")
            if recover_message_id <= 0:
                raise RuntimeError("Recovery message id must be positive")
            state["pending"]["post"]["message_id"] = recover_message_id
            state["pending"]["phase"] = "sent"
            self.store.save(state)
        self.resume(state)
        for release in releases:
            if release["id"] in state["seen_ids"]:
                continue
            if not assets_for(release):
                print("Waiting for installer:", release["tag_name"])
                break
            post = make_post(release, app_name)
            post["fingerprint"] = fingerprint(post)
            state["pending"] = {"phase": "sending", "post": post}
            # Durable intent is written BEFORE sending. Never automatically retry a send.
            self.store.save(state)
            message = self.telegram.send(post)
            if message.get("chat", {}).get("id") != self.telegram.chat_id or message.get("message_thread_id") != self.telegram.thread_id:
                raise RuntimeError("Unexpected destination in Telegram response")
            post["message_id"] = message["message_id"]
            state["pending"]["phase"] = "sent"
            self.store.save(state)
            self.resume(state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recover-message-id", type=int)
    args = parser.parse_args()
    repository = os.environ.get("GITHUB_REPOSITORY", "KiroMedia/gyrojoin")
    github = GitHub(repository, os.environ.get("GITHUB_TOKEN"))
    releases = github.releases()
    app_name = os.environ.get("APP_NAME", "GyroJoin")
    if args.dry_run:
        available = [r for r in releases if not r.get("draft") and r.get("published_at")]
        if available:
            release = max(available, key=lambda r: (r["published_at"], r["id"]))
            print(json.dumps(make_post(release, app_name), ensure_ascii=False, indent=2))
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or not github.token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and GITHUB_TOKEN must be configured")
    telegram = Telegram(token, int(os.environ["TELEGRAM_CHAT_ID"]),
                        int(os.environ["TELEGRAM_THREAD_ID"]))
    Publisher(Store(github), telegram, repository).run(releases, app_name, args.recover_message_id)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # API errors are sanitized above; never print request objects or traceback URLs.
        print(str(error), file=sys.stderr)
        sys.exit(1)

