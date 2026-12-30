import sys
import types
import unittest
from decimal import Decimal

sys.modules.setdefault("requests", types.ModuleType("requests"))
patchright_mod = types.ModuleType("patchright")
patchright_async_api = types.ModuleType("patchright.async_api")
patchright_async_api.async_playwright = lambda: None
sys.modules.setdefault("patchright", patchright_mod)
sys.modules.setdefault("patchright.async_api", patchright_async_api)

from cam import plan_scraper


class PlanScraperTests(unittest.TestCase):
    def test_current_plan_text_js_reads_x_subscription_overview(self):
        self.assertIn("usage", plan_scraper._CURRENT_PLAN_TEXT_JS.lower())
        self.assertIn("weekly included usage", plan_scraper._CURRENT_PLAN_TEXT_JS.lower())
        self.assertIn("premium", plan_scraper._CURRENT_PLAN_TEXT_JS.lower())

    def test_plan_page_urls_include_spending_page_first(self):
        self.assertEqual(
            plan_scraper._plan_page_urls(),
            [
                "https://grok.com/dashboard/billing",
                "https://cursor.com/v2/billing",
                "https://cursor.com/cn/dashboard/spending",
                "https://cursor.com/en/dashboard/spending",
            ],
        )

    def test_x_subscription_overview_reads_premium_and_list_price(self):
        text = (
            "Usage & Billing Your plan, payment details and invoices. "
            "Overview Billing Overview "
            "Premium Renews Jan 25, 2027 Upgrade "
            "22% used Resets Dec 30, 2026 (UTC) "
            "Grok Build 22% Weekly included usage "
            "Additional usage $0.00 used this month "
            "Credit balance $0.00"
        )
        self.assertTrue(plan_scraper._looks_like_x_subscription_billing(text))
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Premium")
        info = plan_scraper.extract_current_plan_info_from_text(text)
        self.assertEqual(info.status, "active")
        self.assertEqual(info.amount, Decimal("30"))
        panel = plan_scraper._spending_info_from_full_text(text, silent=True)
        self.assertIsNotNone(panel)
        assert panel is not None
        self.assertEqual(panel.plan_name, "Premium")
        self.assertIsNotNone(panel.plan_snapshot)
        assert panel.plan_snapshot is not None
        self.assertEqual(panel.plan_snapshot.status, "active")
        self.assertEqual(panel.plan_snapshot.amount, Decimal("30"))

    def test_x_subscription_plus_and_super_list_prices(self):
        plus = "Usage & Billing Plus · Renews Feb 1, 2027 Weekly included usage"
        super_plan = "Usage & Billing Super · Renews Feb 1, 2027 Weekly included usage"
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(plus), "Plus")
        self.assertEqual(
            plan_scraper.extract_current_plan_info_from_text(plus).amount,
            Decimal("8"),
        )
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(super_plan), "Super")
        self.assertEqual(
            plan_scraper.extract_current_plan_info_from_text(super_plan).amount,
            Decimal("100"),
        )

    def test_x_subscription_free_is_not_enabled(self):
        text = "Usage & Billing Free · Renews Jan 25, 2027 Weekly included usage"
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Free")
        info = plan_scraper.extract_current_plan_info_from_text(text)
        self.assertEqual(info.status, "not_enabled")

    def test_legacy_ultra_overview_is_not_treated_as_x_subscription(self):
        text = "Ultra $200/mo Renews Dec 24, 2026 4% of Grok Models"
        self.assertFalse(plan_scraper._looks_like_x_subscription_billing(text))
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Ultra")

    def test_adjust_plan_dialog_reads_current_plan_before_label(self):
        text = (
            "Adjust your plan Monthly Annual "
            "Pro $20 /mo Downgrade Pro+ $60 /mo Downgrade "
            "Ultra $200 /mo Your current plan Teams $40 /user/mo"
        )
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Ultra")
        self.assertEqual(
            plan_scraper.extract_current_plan_amount_from_text(text),
            Decimal("200"),
        )

    def test_overview_card_reads_plan_before_renews(self):
        text = "Ultra $200/mo Renews Dec 24, 2026 4% of Grok Models"
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Ultra")
        info = plan_scraper.extract_current_plan_info_from_text(text)
        self.assertEqual(info.status, "active")
        self.assertEqual(info.amount, Decimal("200"))

    def test_allow_additional_usage_on_means_enabled(self):
        text = "Allow additional usage On Monthly spend limit Off"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), True)

    def test_extract_current_plan_amount_prefers_value_near_current_plan(self):
        text = "Current Plan Team $200 / month Included usage 40000 credits"

        self.assertEqual(
            plan_scraper.extract_current_plan_amount_from_text(text),
            Decimal("200"),
        )

    def test_extract_current_plan_amount_from_current_plan_card_html(self):
        html = """
        <div class="dashboard-sections">
          <div class="text-base font-medium uppercase tracking-wide text-tertiary mb-2">Current Plan</div>
          <div class="flex items-baseline gap-2 mb-1">
            <p class="text-lg font-semibold text-primary">Ultra</p>
            <p class="text-base text-secondary">$200/mo</p>
          </div>
          <p>Resets on 5月20日 (7 days)</p>
        </div>
        """

        self.assertEqual(
            plan_scraper.extract_current_plan_amount_from_text(html),
            Decimal("200"),
        )

    def test_extract_current_plan_amount_requires_current_plan_label(self):
        text = "Included usage 40000 credits"

        self.assertIsNone(plan_scraper.extract_current_plan_amount_from_text(text))

    def test_extract_current_plan_info_marks_free_account_not_enabled(self):
        text = """
        On-Demand Usage
        Enable on-demand usage to go beyond your plan's included usage.
        Requires a paid plan.
        Upgrade to Pro
        Free
        """

        info = plan_scraper.extract_current_plan_info_from_text(text)

        self.assertEqual(info.status, "not_enabled")
        self.assertIsNone(info.amount)
        self.assertIn("paid plan", info.error)

    def test_extract_current_plan_info_marks_active_account(self):
        info = plan_scraper.extract_current_plan_info_from_text("Current Plan Ultra $200/mo")

        self.assertEqual(info.status, "active")
        self.assertEqual(info.amount, Decimal("200"))
        self.assertEqual(info.error, "")

    def test_format_plan_diagnostics_compacts_page_context(self):
        diagnostics = plan_scraper._format_plan_diagnostics([
            {
                "target_url": "https://cursor.com/cn/dashboard/spending",
                "final_url": "https://cursor.com/cn/login",
                "status": 200,
                "text_snippet": "Sign in to continue",
            }
        ])

        self.assertIn("target_url=https://cursor.com/cn/dashboard/spending", diagnostics)
        self.assertIn("final_url=https://cursor.com/cn/login", diagnostics)
        self.assertIn("status=200", diagnostics)
        self.assertIn("text_snippet='Sign in to continue'", diagnostics)

    def test_extract_plan_name_from_spending_text_finds_ultra(self):
        text = "CURRENT PLAN Ultra $200/mo Resets on May 20"
        self.assertEqual(plan_scraper.extract_plan_name_from_spending_text(text), "Ultra")

    def test_extract_on_demand_enabled_disabled(self):
        text = "On-Demand Usage On-demand spending is currently disabled Monthly Limit Disabled"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_extract_on_demand_enabled_enabled(self):
        text = "Something On-demand spending is currently Enabled more"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), True)

    def test_extract_on_demand_space_not_hyphen(self):
        text = "On-Demand Usage On demand spending is currently disabled"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_extract_on_demand_from_monthly_limit_disabled(self):
        text = (
            "On-Demand Spending On-demand spending is currently disabled $125 "
            "Monthly Limit Set a fixed amount or make it unlimited. Disabled Save"
        )
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_extract_on_demand_from_monthly_limit_enabled(self):
        text = "Monthly Limit foo bar Enabled Save"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), True)

    def test_extract_on_demand_monthly_limit_without_sentence(self):
        text = "Some header Monthly Limit Set a fixed amount or make it unlimited. Disabled Save"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_run_playwright_coroutine_in_sync_context(self):
        async def _coro():
            return 42

        self.assertEqual(plan_scraper._run_playwright_coroutine(_coro()), 42)

    def test_plan_snapshot_from_spending_full_text_active(self):
        text = "Current Plan Ultra $200 / month On-Demand"
        snap = plan_scraper.plan_snapshot_from_spending_full_text(text)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.status, "active")
        self.assertEqual(snap.amount, Decimal("200"))

    def test_plan_snapshot_from_spending_full_text_not_enabled(self):
        text = "Current Plan Free upgrade to pro requires a paid plan"
        snap = plan_scraper.plan_snapshot_from_spending_full_text(text)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.status, "not_enabled")

    def test_plan_snapshot_from_spending_full_text_skips_ambiguous(self):
        text = "On-Demand Usage only no current plan block"
        self.assertIsNone(plan_scraper.plan_snapshot_from_spending_full_text(text))

    def test_parse_on_demand_historical_when_disabled_but_dollar(self):
        text = (
            "On-Demand Spending On-demand spending is currently disabled $135.72 "
            "Monthly Limit Set a fixed amount or make it unlimited. Disabled Save"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIs(od.currently_enabled, False)
        self.assertTrue(od.had_historical_spend)
        self.assertEqual(od.spend_amount, Decimal("135.72"))

    def test_parse_on_demand_monthly_limit_enabled_overrides_sentence(self):
        text = (
            "On-demand spending is currently disabled $10 "
            "Monthly Limit Set a fixed amount or make it unlimited. Enabled Save"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIs(od.currently_enabled, True)
        self.assertFalse(od.had_historical_spend)

    def test_monthly_limit_off_token_means_disabled(self):
        text = "Monthly Limit Set a fixed amount or make it unlimited Off Save"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_describe_on_demand_parse_includes_tokens(self):
        text = "Monthly Limit foo Disabled Save"
        d = plan_scraper.describe_on_demand_parse_for_log(text)
        self.assertIn("ml_tokens", d)
        self.assertIn("disabled", d)

    def test_monthly_limit_fixed_option_means_enabled(self):
        text = "Monthly Limit Set a fixed amount or make it unlimited. Fixed Save"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), True)

    def test_monthly_limit_unlimited_option_means_enabled(self):
        text = "Monthly Limit Set a fixed amount or make it unlimited. Unlimited Save"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), True)

    def test_extract_on_demand_relaxed_currently_linebreak(self):
        text = "Heading On-demand spending extra words currently disabled footer"
        self.assertIs(plan_scraper.extract_on_demand_enabled_from_text(text), False)

    def test_legacy_monthly_limit_is_not_overridden_by_new_credit_text(self):
        text = (
            "On-Demand Spending On-demand spending is currently disabled $0 "
            "Monthly Limit Set a fixed amount or make it unlimited. Disabled Save "
            "Credit balance $12.00"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIs(od.currently_enabled, False)
        self.assertFalse(od.had_historical_spend)

    def test_x_subscription_credit_balance_means_additional_usage_on(self):
        text = (
            "Usage & Billing Premium Renews Jan 25, 2027 Weekly included usage "
            "Additional usage $0.00 used this month Credit balance $8.50"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIs(od.currently_enabled, True)
        self.assertFalse(od.had_historical_spend)

    def test_x_subscription_used_this_month_without_credit_is_historical(self):
        text = (
            "Usage & Billing Premium Renews Jan 25, 2027 Weekly included usage "
            "Additional usage $3.20 used this month Credit balance $0.00"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIs(od.currently_enabled, False)
        self.assertTrue(od.had_historical_spend)
        self.assertEqual(od.spend_amount, Decimal("3.20"))

    def test_x_subscription_zero_credit_and_usage_stays_unknown_without_switch(self):
        text = (
            "Usage & Billing Premium Renews Jan 25, 2027 Weekly included usage "
            "Additional usage Auto top-up Buy credits $0.00 used this month "
            "Set monthly limit Credit balance $0.00"
        )
        od = plan_scraper.parse_on_demand_panel_from_text(text)
        self.assertIsNone(od.currently_enabled)
        self.assertFalse(od.had_historical_spend)

    def test_apply_additional_usage_off_false_means_enabled(self):
        od = plan_scraper.apply_grok_monthly_usage(
            plan_scraper.OnDemandPanelParse(None, False, None),
            {"additionalUsageOff": False, "usedCents": 0, "limitCents": None},
        )
        self.assertIs(od.currently_enabled, True)
        self.assertFalse(od.had_historical_spend)

    def test_apply_additional_usage_off_true_with_spend_is_historical(self):
        od = plan_scraper.apply_grok_monthly_usage(
            plan_scraper.OnDemandPanelParse(None, False, None),
            {"additionalUsageOff": True, "usedCents": 320, "creditsUsedCents": 320},
        )
        self.assertIs(od.currently_enabled, False)
        self.assertTrue(od.had_historical_spend)
        self.assertEqual(od.spend_amount, Decimal("3.20"))


if __name__ == "__main__":
    unittest.main()
