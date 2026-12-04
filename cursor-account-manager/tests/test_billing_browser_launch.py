"""账期净支出必须打开系统 Chrome，且账单卡片不能只认 aria-haspopup=true。"""

import inspect
import unittest
from unittest.mock import patch

from cam import billing_ledger, browser_login, exporter


_CARD_JS = (
    exporter._STATUS_JS,
    exporter._BILLING_LIST_JS,
    exporter._BILLING_MONTH_REFRESH_STATE_JS,
    exporter._BILLING_PAGE_READY_JS,
    exporter._INVOICES_MONTH_TRIGGER_HANDLE_JS,
)


class BillingCardSelectorTests(unittest.TestCase):
    def test_invoices_card_accepts_radix_menu_popup(self):
        """Radix 月份按钮是 aria-haspopup=menu，精确等于 true 时卡片永远找不到。"""
        for js in _CARD_JS:
            self.assertNotIn('aria-haspopup="true"', js)
            self.assertIn("button[aria-haspopup]", js)
            self.assertIn("发票", js)


class BillingBrowserLaunchTests(unittest.TestCase):
    def test_windows_headed_uses_system_chrome(self):
        with patch.object(browser_login, "_requires_system_chrome", return_value=True), \
             patch.object(browser_login, "_has_system_chrome", return_value=True):
            kwargs = browser_login.chromium_launch_kwargs(headless=False, proxy="")
        self.assertFalse(kwargs["headless"])
        self.assertEqual(kwargs["channel"], "chrome")

    def test_windows_force_headed_overrides_headless(self):
        with patch.object(browser_login, "_requires_system_chrome", return_value=True), \
             patch.object(browser_login, "_has_system_chrome", return_value=True), \
             patch.dict("os.environ", {"BROWSER_LOGIN_FORCE_HEADED": "true"}):
            kwargs = browser_login.chromium_launch_kwargs(headless=True, proxy="")
        self.assertFalse(kwargs["headless"])
        self.assertEqual(kwargs["channel"], "chrome")

    def test_linux_without_chrome_uses_bundled_chromium(self):
        with patch.object(browser_login, "_requires_system_chrome", return_value=False), \
             patch.object(browser_login, "_has_system_chrome", return_value=False), \
             patch.object(browser_login.sys, "platform", "linux"):
            kwargs = browser_login.chromium_launch_kwargs(headless=True, proxy="")
        self.assertTrue(kwargs["headless"])
        self.assertNotIn("channel", kwargs)
        self.assertIn("--no-sandbox", kwargs.get("args") or [])

    def test_windows_missing_chrome_raises(self):
        with patch.object(browser_login, "_requires_system_chrome", return_value=True), \
             patch.object(browser_login, "_has_system_chrome", return_value=False):
            with self.assertRaises(browser_login.BrowserLoginError):
                browser_login.chromium_launch_kwargs(headless=False, proxy="")

    def test_ledger_batch_uses_shared_launch_kwargs(self):
        src = inspect.getsource(billing_ledger.scrape_billing_ledger_batch)
        self.assertIn("chromium_launch_kwargs", src)
        self.assertNotIn("launch(headless=True)", src)


if __name__ == "__main__":
    unittest.main()
