import email
import os
import tempfile
import unittest
from pathlib import Path

from cam import email_client
from cam.token_store import TokenStore


class EmailClientPollingStrategyTests(unittest.TestCase):
    def test_accept_old_date_when_new_arrival(self):
        # 新到达邮件（不在首轮基线）即使 Date 较旧也应允许，避免慢投递被丢弃。
        self.assertTrue(
            email_client._should_accept_by_cutoff(
                msg_ts=1000.0,
                cutoff_ts=2000.0,
                is_new_arrival=True,
            )
        )

    def test_reject_old_date_when_not_new_arrival(self):
        # 首轮基线里的旧邮件仍需按 cutoff 过滤，避免误用历史验证码。
        self.assertFalse(
            email_client._should_accept_by_cutoff(
                msg_ts=1000.0,
                cutoff_ts=2000.0,
                is_new_arrival=False,
            )
        )

    def test_search_folders_from_env(self):
        old = os.environ.get("IMAP_SEARCH_FOLDERS")
        try:
            os.environ["IMAP_SEARCH_FOLDERS"] = "INBOX, Junk, Spam, ,INBOX"
            folders = email_client._get_search_folders()
            self.assertEqual(folders, ["INBOX", "Junk", "Spam"])
        finally:
            if old is None:
                os.environ.pop("IMAP_SEARCH_FOLDERS", None)
            else:
                os.environ["IMAP_SEARCH_FOLDERS"] = old


def _mail(to: str, code: str = "449754") -> email.message.Message:
    raw = (
        "From: Cursor <no-reply@cursor.sh>\r\n"
        f"To: cursor <{to}>\r\n"
        "Subject: =?UTF-8?B?55m75b2VIEN1cnNvcg==?=\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        f"您请求登录 Cursor。您的一次性验证码是：\r\n{code}\r\n"
    ).encode()
    return email.message_from_bytes(raw)


class GroupMailboxTests(unittest.TestCase):
    def setUp(self):
        self._env = {
            key: os.environ.get(key)
            for key in ("IMAP_GROUP_MAILBOXES", "IMAP_GROUP_MAILBOX_ACCOUNTS")
        }
        os.environ["IMAP_GROUP_MAILBOXES"] = "eclicktech.com.cn=kinch.zhu@eclicktech.com.cn"
        os.environ["IMAP_GROUP_MAILBOX_ACCOUNTS"] = (
            "cursor97@eclicktech.com.cn,cursor151@eclicktech.com.cn,"
            "cursor144@eclicktech.com.cn,cursor162@eclicktech.com.cn,"
            "cursor154@eclicktech.com.cn,cursor85@eclicktech.com.cn,"
            "cursor78@eclicktech.com.cn,cursor59@eclicktech.com.cn,"
            "cursor132@eclicktech.com.cn,cursor119@eclicktech.com.cn,"
            "cursor102@eclicktech.com.cn,cursor98@eclicktech.com.cn,"
            "cursor182@eclicktech.com.cn,cursor56@eclicktech.com.cn,"
            "cursor57@eclicktech.com.cn,cursor61@eclicktech.com.cn,"
            "cursor62@eclicktech.com.cn,cursor63@eclicktech.com.cn,"
            "cursor65@eclicktech.com.cn,cursor66@eclicktech.com.cn,"
            "cursor67@eclicktech.com.cn,cursor68@eclicktech.com.cn,"
            "cursor69@eclicktech.com.cn,cursor71@eclicktech.com.cn,"
            "cursor72@eclicktech.com.cn,cursor74@eclicktech.com.cn,"
            "cursor76@eclicktech.com.cn,cursor79@eclicktech.com.cn,"
            "cursor80@eclicktech.com.cn,cursor83@eclicktech.com.cn,"
            "cursor84@eclicktech.com.cn,cursor127@eclicktech.com.cn,"
            "cursor86@eclicktech.com.cn,cursor77@eclicktech.com.cn,cursor81@eclicktech.com.cn,cursor88@eclicktech.com.cn,cursor89@eclicktech.com.cn,cursor123@eclicktech.com.cn,cursor124@eclicktech.com.cn,"
            "cursor125@eclicktech.com.cn,cursor122@eclicktech.com.cn,cursor117@eclicktech.com.cn,cursor114@eclicktech.com.cn,cursor111@eclicktech.com.cn,cursor145@eclicktech.com.cn,"
            "cursor146@eclicktech.com.cn,cursor147@eclicktech.com.cn,cursor115@eclicktech.com.cn,cursor110@eclicktech.com.cn,cursor109@eclicktech.com.cn,cursor148@eclicktech.com.cn,"
            "cursor139@eclicktech.com.cn,cursor143@eclicktech.com.cn,cursor142@eclicktech.com.cn,cursor90@eclicktech.com.cn,cursor126@eclicktech.com.cn,cursor118@eclicktech.com.cn,"
            "cursor108@eclicktech.com.cn,cursor140@eclicktech.com.cn,cursor134@eclicktech.com.cn,cursor149@eclicktech.com.cn,cursor135@eclicktech.com.cn,cursor138@eclicktech.com.cn,"
            "cursor104@eclicktech.com.cn,cursor105@eclicktech.com.cn,cursor141@eclicktech.com.cn,cursor129@eclicktech.com.cn,cursor130@eclicktech.com.cn,cursor156@eclicktech.com.cn,"
            "cursor158@eclicktech.com.cn,cursor159@eclicktech.com.cn,cursor160@eclicktech.com.cn,cursor161@eclicktech.com.cn,cursor163@eclicktech.com.cn,cursor164@eclicktech.com.cn,"
            "cursor165@eclicktech.com.cn,cursor167@eclicktech.com.cn,cursor168@eclicktech.com.cn,cursor169@eclicktech.com.cn,cursor170@eclicktech.com.cn,cursor173@eclicktech.com.cn,"
            "cursor174@eclicktech.com.cn,cursor176@eclicktech.com.cn,cursor177@eclicktech.com.cn,cursor178@eclicktech.com.cn,cursor179@eclicktech.com.cn,cursor181@eclicktech.com.cn,"
            "cursor183@eclicktech.com.cn,cursor185@eclicktech.com.cn,cursor186@eclicktech.com.cn,cursor187@eclicktech.com.cn,cursor188@eclicktech.com.cn,cursor189@eclicktech.com.cn,"
            "cursor190@eclicktech.com.cn,cursor191@eclicktech.com.cn,cursor193@eclicktech.com.cn,cursor194@eclicktech.com.cn,cursor195@eclicktech.com.cn,cursor@eclicktech.com.cn,"
            "cursor17@eclicktech.com.cn,cursor1@eclicktech.com.cn,cursor49@eclicktech.com.cn,cursor50@eclicktech.com.cn,cursor2@eclicktech.com.cn,cursor13@eclicktech.com.cn,"
            "cursor15@eclicktech.com.cn,cursor34@eclicktech.com.cn,cursor37@eclicktech.com.cn,cursor38@eclicktech.com.cn,cursor39@eclicktech.com.cn,cursor25@eclicktech.com.cn,"
            "cursor27@eclicktech.com.cn,cursor53@eclicktech.com.cn,cursor33@eclicktech.com.cn,cursor21@eclicktech.com.cn,cursor7@eclicktech.com.cn,cursor43@eclicktech.com.cn,"
            "cursor11@eclicktech.com.cn,cursor5@eclicktech.com.cn,cursor4@eclicktech.com.cn,cursor3@eclicktech.com.cn,cursor405@eclicktech.com.cn,cursor407@eclicktech.com.cn,"
            "cursor409@eclicktech.com.cn,cursor408@eclicktech.com.cn,cursor411@eclicktech.com.cn,cursor417@eclicktech.com.cn,cursor416@eclicktech.com.cn,cursor418@eclicktech.com.cn,"
            "cursor425@eclicktech.com.cn,cursor424@eclicktech.com.cn,cursor426@eclicktech.com.cn,cursor428@eclicktech.com.cn,cursor430@eclicktech.com.cn,cursor431@eclicktech.com.cn,"
            "ursor432@eclicktech.com.cn,cursor433@eclicktech.com.cn,cursor100@eclicktech.com.cn,cursor438@eclicktech.com.cn,cusor437@eclicktech.com.cn,cursor436@eclicktech.com.cn,"
            "cursor440@eclicktech.com.cn,cursor444@eclicktech.com.cn,cursor446@eclicktech.com.cn,cursor448@eclicktech.com.cn,cursor447@eclicktech.com.cn,cursor450@eclicktech.com.cn,"
            "cursor106@eclicktech.com.cn,cursor133@eclicktech.com.cn,cursor449@eclicktech.com.cn,cursor451@eclicktech.com.cn,cursor452@eclicktech.com.cn,cursor453@eclicktech.com.cn,"
            "cursor454@eclicktech.com.cn,cursor157@eclicktech.com.cn,cursor429@eclicktech.com.cn,cursor455@eclicktech.com.cn,cursor413@eclicktech.com.cn,cursor14@eclicktech.com.cn,"
            "cursor192@eclicktech.com.cn,cursor414@eclicktech.com.cn,cursor427@eclicktech.com.cn,cursor423@eclicktech.com.cn"
        )

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_without_config_each_account_uses_own_mailbox(self):
        os.environ["IMAP_GROUP_MAILBOXES"] = ""
        os.environ["IMAP_GROUP_MAILBOX_ACCOUNTS"] = ""
        self.assertIsNone(email_client.group_mailbox_for("cursor119@eclicktech.com.cn"))

    def test_only_listed_accounts_use_group_mailbox(self):
        self.assertEqual(
            email_client.group_mailbox_for("cursor119@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor132@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor182@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor97@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor56@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor65@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor71@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor72@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertEqual(
            email_client.group_mailbox_for("cursor80@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        for email in (
            "cursor83@eclicktech.com.cn",
            "cursor84@eclicktech.com.cn",
            "cursor127@eclicktech.com.cn",
            "cursor86@eclicktech.com.cn",
        ):
            self.assertEqual(
                email_client.group_mailbox_for(email),
                "kinch.zhu@eclicktech.com.cn",
            )
        # 同后缀但不在名单里的账号，继续登录自己的邮箱
        for email in (
            "cursor77@eclicktech.com.cn",
            "cursor81@eclicktech.com.cn",
            "cursor88@eclicktech.com.cn",
            "cursor89@eclicktech.com.cn",
            "cursor123@eclicktech.com.cn",
            "cursor124@eclicktech.com.cn",
            "cursor125@eclicktech.com.cn",
            "cursor122@eclicktech.com.cn",
            "cursor117@eclicktech.com.cn",
            "cursor114@eclicktech.com.cn",
            "cursor111@eclicktech.com.cn",
            "cursor145@eclicktech.com.cn",
            "cursor146@eclicktech.com.cn",
            "cursor147@eclicktech.com.cn",
            "cursor115@eclicktech.com.cn",
            "cursor110@eclicktech.com.cn",
            "cursor109@eclicktech.com.cn",
            "cursor148@eclicktech.com.cn",
            "cursor139@eclicktech.com.cn",
            "cursor143@eclicktech.com.cn",
            "cursor142@eclicktech.com.cn",
            "cursor90@eclicktech.com.cn",
            "cursor126@eclicktech.com.cn",
            "cursor118@eclicktech.com.cn",
            "cursor108@eclicktech.com.cn",
            "cursor140@eclicktech.com.cn",
            "cursor134@eclicktech.com.cn",
            "cursor149@eclicktech.com.cn",
            "cursor135@eclicktech.com.cn",
            "cursor138@eclicktech.com.cn",
            "cursor104@eclicktech.com.cn",
            "cursor105@eclicktech.com.cn",
            "cursor141@eclicktech.com.cn",
            "cursor129@eclicktech.com.cn",
            "cursor130@eclicktech.com.cn",
            "cursor156@eclicktech.com.cn",
            "cursor158@eclicktech.com.cn",
            "cursor159@eclicktech.com.cn",
            "cursor160@eclicktech.com.cn",
            "cursor161@eclicktech.com.cn",
            "cursor163@eclicktech.com.cn",
            "cursor164@eclicktech.com.cn",
            "cursor165@eclicktech.com.cn",
            "cursor167@eclicktech.com.cn",
            "cursor168@eclicktech.com.cn",
            "cursor169@eclicktech.com.cn",
            "cursor170@eclicktech.com.cn",
            "cursor173@eclicktech.com.cn",
            "cursor174@eclicktech.com.cn",
            "cursor176@eclicktech.com.cn",
            "cursor177@eclicktech.com.cn",
            "cursor178@eclicktech.com.cn",
            "cursor179@eclicktech.com.cn",
            "cursor181@eclicktech.com.cn",
            "cursor183@eclicktech.com.cn",
            "cursor185@eclicktech.com.cn",
            "cursor186@eclicktech.com.cn",
            "cursor187@eclicktech.com.cn",
            "cursor188@eclicktech.com.cn",
            "cursor189@eclicktech.com.cn",
            "cursor190@eclicktech.com.cn",
            "cursor191@eclicktech.com.cn",
            "cursor193@eclicktech.com.cn",
            "cursor194@eclicktech.com.cn",
            "cursor195@eclicktech.com.cn",
            "cursor@eclicktech.com.cn",
            "cursor17@eclicktech.com.cn",
            "cursor1@eclicktech.com.cn",
            "cursor49@eclicktech.com.cn",
            "cursor50@eclicktech.com.cn",
            "cursor2@eclicktech.com.cn",
            "cursor13@eclicktech.com.cn",
            "cursor15@eclicktech.com.cn",
            "cursor34@eclicktech.com.cn",
            "cursor37@eclicktech.com.cn",
            "cursor38@eclicktech.com.cn",
            "cursor39@eclicktech.com.cn",
            "cursor25@eclicktech.com.cn",
            "cursor27@eclicktech.com.cn",
            "cursor53@eclicktech.com.cn",
            "cursor33@eclicktech.com.cn",
            "cursor21@eclicktech.com.cn",
            "cursor7@eclicktech.com.cn",
            "cursor43@eclicktech.com.cn",
            "cursor11@eclicktech.com.cn",
            "cursor5@eclicktech.com.cn",
            "cursor4@eclicktech.com.cn",
            "cursor3@eclicktech.com.cn",
            "cursor405@eclicktech.com.cn",
            "cursor407@eclicktech.com.cn",
            "cursor409@eclicktech.com.cn",
            "cursor408@eclicktech.com.cn",
            "cursor411@eclicktech.com.cn",
            "cursor417@eclicktech.com.cn",
            "cursor416@eclicktech.com.cn",
            "cursor418@eclicktech.com.cn",
            "cursor425@eclicktech.com.cn",
            "cursor424@eclicktech.com.cn",
            "cursor426@eclicktech.com.cn",
            "cursor428@eclicktech.com.cn",
            "cursor430@eclicktech.com.cn",
            "cursor431@eclicktech.com.cn",
            "ursor432@eclicktech.com.cn",
            "cursor433@eclicktech.com.cn",
            "cursor100@eclicktech.com.cn",
            "cursor438@eclicktech.com.cn",
            "cusor437@eclicktech.com.cn",
            "cursor436@eclicktech.com.cn",
            "cursor440@eclicktech.com.cn",
            "cursor444@eclicktech.com.cn",
            "cursor446@eclicktech.com.cn",
            "cursor448@eclicktech.com.cn",
            "cursor447@eclicktech.com.cn",
            "cursor450@eclicktech.com.cn",
            "cursor106@eclicktech.com.cn",
            "cursor133@eclicktech.com.cn",
            "cursor449@eclicktech.com.cn",
            "cursor451@eclicktech.com.cn",
            "cursor452@eclicktech.com.cn",
            "cursor453@eclicktech.com.cn",
            "cursor454@eclicktech.com.cn",
            "cursor157@eclicktech.com.cn",
            "cursor429@eclicktech.com.cn",
            "cursor455@eclicktech.com.cn",
            "cursor413@eclicktech.com.cn",
            "cursor14@eclicktech.com.cn",
            "cursor192@eclicktech.com.cn",
            "cursor414@eclicktech.com.cn",
            "cursor427@eclicktech.com.cn",
            "cursor423@eclicktech.com.cn",
        ):
            self.assertEqual(
                email_client.group_mailbox_for(email),
                "kinch.zhu@eclicktech.com.cn",
                email,
            )
        self.assertIsNone(email_client.group_mailbox_for("cursor82@eclicktech.com.cn"))
        self.assertIsNone(email_client.group_mailbox_for("other@example.com"))

    def test_domain_wildcard_opts_in_the_whole_suffix(self):
        os.environ["IMAP_GROUP_MAILBOX_ACCOUNTS"] = "*@eclicktech.com.cn"
        self.assertEqual(
            email_client.group_mailbox_for("cursor182@eclicktech.com.cn"),
            "kinch.zhu@eclicktech.com.cn",
        )
        self.assertIsNone(email_client.group_mailbox_for("other@example.com"))

    def test_resolve_mailbox_filters_by_recipient(self):
        login, recipient = email_client._resolve_mailbox(
            "cursor119@eclicktech.com.cn", None, None
        )
        self.assertEqual(login, "kinch.zhu@eclicktech.com.cn")
        self.assertEqual(recipient, "cursor119@eclicktech.com.cn")
        login, recipient = email_client._resolve_mailbox("other@example.com", None, None)
        self.assertEqual(login, "other@example.com")
        self.assertIsNone(recipient)

    def test_addressed_to_matches_screenshot_recipient(self):
        msg = _mail("cursor182@eclicktech.com.cn")
        self.assertTrue(email_client._addressed_to(msg, "cursor182@eclicktech.com.cn"))
        self.assertFalse(email_client._addressed_to(msg, "cursor119@eclicktech.com.cn"))
        self.assertFalse(email_client._addressed_to(msg, "kinch.zhu@eclicktech.com.cn"))

    def test_extract_code_still_reads_body(self):
        msg = _mail("cursor119@eclicktech.com.cn", "449754")
        self.assertEqual(email_client._extract_code(msg.as_bytes()), "449754")

    def test_extract_code_ignores_gray_hex_before_real_code(self):
        # 线上这次把邮件样式里的 #414141 填进了登录框，真正的验证码是 593766
        raw = (
            "From: Cursor <no-reply@cursor.sh>\r\n"
            "To: cursor <cursor119@eclicktech.com.cn>\r\n"
            "Subject: =?UTF-8?B?55m75b2VIEN1cnNvcg==?=\r\n"
            "MIME-Version: 1.0\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "\r\n"
            "<html><body>"
            "<div style=\"color:#414141;font-size:16px\">"
            "您请求登录 Cursor。您的一次性验证码是："
            "</div>"
            "<p style=\"font-size:28px;color:#111111\">593766</p>"
            "</body></html>"
        ).encode()
        self.assertEqual(email_client._extract_code(raw), "593766")

    def test_update_imap_password_does_not_touch_other_fields(self):
        store = TokenStore(Path(tempfile.mkdtemp()) / "tokens.db")
        try:
            store.upsert_account(
                "cursor119@eclicktech.com.cn", "old-secret", "imap.feishu.cn", 993, "owner@x.com"
            )
            self.assertTrue(store.update_imap_password("Cursor119@eclicktech.com.cn", "new-secret"))
            row = store.get_account("cursor119@eclicktech.com.cn")
            self.assertEqual(row["imap_password"], "new-secret")
            self.assertEqual(row["feishu_email"], "owner@x.com")
            self.assertEqual(row["imap_host"], "imap.feishu.cn")
            self.assertFalse(store.update_imap_password("missing@x.com", "x"))
        finally:
            store.db_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
