import copy
import unittest

from telegram_releases import Publisher, make_post


def release(number, beta=True, ready=True, draft=False):
    return {"id": number, "name": f"GyroJoin beta {number}", "tag_name": f"v{number}",
            "published_at": f"2026-12-{number:02d}T12:00:00Z", "draft": draft,
            "prerelease": beta, "body": "- Исправлено <окно> & проверка **обновлений**.",
            "html_url": f"https://github.com/KiroMedia/gyrojoin/releases/tag/v{number}",
            "assets": [{"name": "GyroJoin_macOS_AppleSilicon.zip", "state": "uploaded",
                        "size": 20, "browser_download_url":
                        f"https://github.com/KiroMedia/gyrojoin/releases/download/v{number}/app.zip"}]
            if ready else []}


class MemoryStore:
    def __init__(self):
        self.state = None

    def load(self):
        return copy.deepcopy(self.state)

    def save(self, state):
        self.state = copy.deepcopy(state)


class FakeTelegram:
    chat_id = -1005783932318
    thread_id = 2

    def __init__(self):
        self.calls = []
        self.fail_send = False
        self.fail_pin = False

    def send(self, post):
        self.calls.append(("send", copy.deepcopy(post)))
        if self.fail_send:
            raise RuntimeError("Connection lost after request")
        return {"message_id": len(self.calls) + 10, "chat": {"id": self.chat_id},
                "message_thread_id": self.thread_id}

    def pin(self, message_id):
        self.calls.append(("pin", message_id))
        if self.fail_pin:
            raise RuntimeError("Pin temporarily unavailable")

    def edit(self, post, text=None):
        self.calls.append(("edit", post["message_id"], text or post["text"]))

    def unpin(self, message_id):
        self.calls.append(("unpin", message_id))


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.telegram = FakeTelegram()
        self.publisher = Publisher(self.store, self.telegram, "KiroMedia/gyrojoin")

    def sent(self):
        return [call for call in self.telegram.calls if call[0] == "send"]

    def test_initial_run_only_latest_including_beta_and_no_duplicate(self):
        self.publisher.run([release(1), release(2)], "GyroJoin")
        self.publisher.run([release(2), release(1)], "GyroJoin")
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.sent()[0][1]["release_id"], 2)
        self.assertEqual(self.store.state["current"]["release_id"], 2)

    def test_publish_pin_mark_old_unpin_in_order_and_keep_history(self):
        self.publisher.run([release(1)], "GyroJoin")
        old_id = self.store.state["current"]["message_id"]
        self.telegram.calls.clear()
        self.publisher.run([release(1), release(2)], "GyroJoin")
        self.assertEqual([x[0] for x in self.telegram.calls], ["send", "pin", "edit", "unpin"])
        edit = self.telegram.calls[2]
        self.assertEqual(edit[1], old_id)
        self.assertIn("Вышла новая версия", edit[2])
        self.assertIn("https://t.me/c/5783932318/2/", edit[2])

    def test_drafts_and_missing_installers_do_not_publish(self):
        self.publisher.run([release(1, ready=False)], "GyroJoin")
        self.assertFalse(self.sent())
        self.publisher.run([release(1), release(2, draft=True)], "GyroJoin")
        self.assertEqual(self.sent()[0][1]["release_id"], 1)
        self.publisher.run([release(1), release(2, ready=False)], "GyroJoin")
        self.assertEqual(len(self.sent()), 1)
        self.publisher.run([release(1), release(2)], "GyroJoin")
        self.assertEqual(len(self.sent()), 2)

    def test_uncertain_send_does_not_retry_and_can_recover_by_message_id(self):
        self.telegram.fail_send = True
        with self.assertRaises(RuntimeError):
            self.publisher.run([release(1)], "GyroJoin")
        self.telegram.fail_send = False
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.publisher.run([release(1)], "GyroJoin")
        self.assertEqual(len(self.sent()), 1)
        self.publisher.run([release(1)], "GyroJoin", recover_message_id=123)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.store.state["current"]["message_id"], 123)

    def test_failed_pin_retries_without_resending(self):
        self.telegram.fail_pin = True
        with self.assertRaises(RuntimeError):
            self.publisher.run([release(1)], "GyroJoin")
        self.telegram.fail_pin = False
        self.publisher.run([release(1)], "GyroJoin")
        self.assertEqual(len(self.sent()), 1)
        self.assertIsNone(self.store.state["pending"])

    def test_destination_change_stops_without_sending(self):
        self.publisher.run([release(1)], "GyroJoin")
        self.telegram.thread_id = 99
        other = Publisher(self.store, self.telegram, "KiroMedia/gyrojoin")
        with self.assertRaisesRegex(RuntimeError, "destination mismatch"):
            other.run([release(2)], "GyroJoin")
        self.assertEqual(len(self.sent()), 1)

    def test_heading_is_not_repeated_and_download_formats_are_distinct(self):
        item = release(1)
        item["body"] = "## Что нового\n\n- Исправлена проверка обновлений."
        dmg = copy.deepcopy(item["assets"][0])
        dmg["name"] = "GyroJoin_macOS_AppleSilicon.dmg"
        dmg["browser_download_url"] = dmg["browser_download_url"].replace("app.zip", "app.dmg")
        item["assets"].append(dmg)
        post = make_post(item, "GyroJoin")
        self.assertEqual(post["text"].count("Что нового"), 1)
        labels = [row[0]["text"] for row in post["reply_markup"]["inline_keyboard"]]
        self.assertIn("ZIP", labels[0])
        self.assertIn("DMG", labels[1])
        self.assertNotEqual(labels[0], labels[1])

    def test_escape_notes_and_direct_installer_button(self):
        post = make_post(release(1), "GyroJoin")
        self.assertIn("&lt;окно&gt; &amp;", post["text"])
        self.assertNotIn("**", post["text"])
        self.assertIn("Бета-версия", post["text"])
        self.assertIn("Apple Silicon", post["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.assertTrue(post["reply_markup"]["inline_keyboard"][0][0]["url"].endswith("app.zip"))


if __name__ == "__main__":
    unittest.main()

