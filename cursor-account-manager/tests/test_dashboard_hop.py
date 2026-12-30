import unittest


class DashboardHopTests(unittest.IsolatedAsyncioTestCase):
    def test_open_grok_dashboard_url_keeps_billing_target(self):
        from cam.dashboard_hop import open_grok_dashboard_url

        self.assertEqual(
            open_grok_dashboard_url("/dashboard/billing"),
            "https://cursor.com/api/dashboard/open-grok-dashboard?to=%2Fdashboard%2Fbilling",
        )

    def test_classify_hop_landing_urls(self):
        from cam.dashboard_hop import classify_dashboard_hop

        self.assertEqual(
            classify_dashboard_hop(
                "https://grok.com/dashboard/billing?expected_account_hash=abc"
            ),
            "grok",
        )
        self.assertEqual(
            classify_dashboard_hop("https://cursor.com/dashboard"),
            "cursor",
        )
        self.assertEqual(
            classify_dashboard_hop("https://cursor.com/v2/billing"),
            "cursor",
        )
        self.assertEqual(
            classify_dashboard_hop("https://grok.com/sign-in?return_to=%2Fdashboard"),
            "login",
        )
        self.assertEqual(
            classify_dashboard_hop("https://accounts.x.ai/check-login?redirect=grok-com"),
            "pending",
        )
        self.assertEqual(
            classify_dashboard_hop(
                "https://cursor.com/api/dashboard/open-grok-dashboard?to=%2Fdashboard"
            ),
            "pending",
        )

    async def test_follow_hop_waits_until_grok_dashboard(self):
        from cam.dashboard_hop import follow_cursor_dashboard_hop

        class FakePage:
            def __init__(self):
                self.url = ""
                self.gotos = []
                self.waits = 0

            async def goto(self, url, wait_until=None, timeout=None):
                self.gotos.append(url)
                self.url = "https://accounts.x.ai/cookie-chain?q=1"

            async def wait_for_timeout(self, timeout):
                self.waits += 1
                if self.waits >= 2:
                    self.url = (
                        "https://grok.com/dashboard/billing"
                        "?expected_account_hash=8147a68dcb5294bbf8c9717a"
                    )

            async def evaluate(self, script):
                if "grok.com/dashboard" in (self.url or ""):
                    return "Usage & Billing Premium Renews Jan 25, 2027 Weekly included usage"
                return ""

        page = FakePage()
        landed = await follow_cursor_dashboard_hop(page, to="/dashboard/billing")
        self.assertEqual(landed, "grok")
        self.assertEqual(page.gotos[0], "https://cursor.com/dashboard")
        self.assertGreaterEqual(page.waits, 2)

    async def test_follow_hop_does_not_accept_empty_grok_page_that_bounces_to_login(self):
        from cam.dashboard_hop import follow_cursor_dashboard_hop

        class FakePage:
            def __init__(self):
                self.url = ""
                self.waits = 0
                self.body = ""

            async def goto(self, url, wait_until=None, timeout=None):
                self.url = "https://accounts.x.ai/cookie-chain?q=1"
                self.body = ""

            async def wait_for_timeout(self, timeout):
                self.waits += 1
                if self.waits == 1:
                    self.url = "https://grok.com/dashboard/billing"
                    self.body = ""
                elif self.waits == 2:
                    self.url = (
                        "https://accounts.x.ai/sign-in?redirect=grok-com"
                        "&return_to=%2Fdashboard%2Fbilling"
                    )
                    self.body = "Sign in"
                elif self.waits >= 4:
                    self.url = (
                        "https://grok.com/dashboard/billing"
                        "?expected_account_hash=8147a68dcb5294bbf8c9717a"
                    )
                    self.body = "Usage & Billing Premium Renews Jan 25, 2027 Weekly included usage"

            async def evaluate(self, script):
                return self.body

        page = FakePage()
        landed = await follow_cursor_dashboard_hop(page, to="/dashboard/billing", timeout_ms=8000)
        self.assertEqual(landed, "grok")
        self.assertIn("Premium Renews", page.body)
        self.assertGreaterEqual(page.waits, 4)

    async def test_follow_hop_returns_login_when_cursor_session_missing(self):
        from cam.dashboard_hop import follow_cursor_dashboard_hop

        class FakePage:
            def __init__(self):
                self.url = ""

            async def goto(self, url, wait_until=None, timeout=None):
                self.url = "https://cursor.com/api/auth/login?redirect_uri=https://cursor.com/dashboard"

            async def wait_for_timeout(self, timeout):
                return None

            async def evaluate(self, script):
                return "Sign in to continue"

        landed = await follow_cursor_dashboard_hop(FakePage())
        self.assertEqual(landed, "login")


if __name__ == "__main__":
    unittest.main()
