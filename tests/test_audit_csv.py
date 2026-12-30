"""Unit tests for the Zero-OAuth SaaS & AI Spend CSV Auditor."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "auditor"))

import audit_csv  # noqa: E402


class TestSampleStatementFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.csv_text = (
            REPO_ROOT / "samples" / "sample_card_statement.csv"
        ).read_text(encoding="utf-8")
        self.report = audit_csv.audit_statement(self.csv_text)

    def test_sample_summary_and_zero_false_positives_on_clean_vendors(self) -> None:
        summary = self.report["summary"]
        self.assertEqual(summary["rows_audited"], 29)
        self.assertEqual(summary["skipped_non_positive_rows"], 0)
        self.assertTrue(summary["requires_human_approval"])

        counts = summary["counts_by_rule"]
        self.assertEqual(counts["duplicate_charge"], 2)
        self.assertEqual(counts["price_hike"], 2)
        self.assertEqual(counts["ghost_renewal"], 3)
        self.assertEqual(counts["ai_spend_spike"], 2)
        self.assertEqual(summary["findings_total"], 9)

        flagged_vendors = {f["vendor"] for f in self.report["findings"]}
        # Stable recurring tools and +5% Vercel adjustment must NOT be flagged
        for clean_vendor in ("Slack", "GitHub", "Linear", "Vercel"):
            self.assertNotIn(clean_vendor, flagged_vendors)

    def test_duplicate_charges_include_exact_lines_and_cross_card_flag(self) -> None:
        dups = {
            f["vendor"]: f
            for f in self.report["findings"]
            if f["rule_id"] == "duplicate_charge"
        }
        self.assertIn("Notion", dups)
        self.assertEqual(dups["Notion"]["csv_lines"], [20, 21])
        self.assertEqual(dups["Notion"]["amount_comparison"]["baseline_amount"], "240.00")
        self.assertEqual(dups["Notion"]["amount_comparison"]["observed_amount"], "480.00")
        self.assertEqual(dups["Notion"]["amount_comparison"]["delta_amount"], "240.00")
        self.assertFalse(dups["Notion"]["amount_comparison"]["cross_card"])
        self.assertIn("Alex Rivera", dups["Notion"]["owner_to_verify"])

        self.assertIn("Loom", dups)
        self.assertEqual(dups["Loom"]["csv_lines"], [22, 24])
        self.assertTrue(dups["Loom"]["amount_comparison"]["cross_card"])
        self.assertIn("Morgan Ellis", dups["Loom"]["owner_to_verify"])
        self.assertIn("Priya Nair", dups["Loom"]["owner_to_verify"])

    def test_price_hikes_exceeding_10_percent(self) -> None:
        hikes = {
            f["vendor"]: f
            for f in self.report["findings"]
            if f["rule_id"] == "price_hike"
        }
        self.assertEqual(set(hikes.keys()), {"Figma", "Datadog"})

        self.assertEqual(hikes["Figma"]["csv_lines"], [10, 19])
        self.assertEqual(hikes["Figma"]["amount_comparison"]["baseline_amount"], "450.00")
        self.assertEqual(hikes["Figma"]["amount_comparison"]["observed_amount"], "585.00")
        self.assertEqual(hikes["Figma"]["amount_comparison"]["delta_pct"], 30.0)
        self.assertIn("Priya Nair", hikes["Figma"]["owner_to_verify"])

        self.assertEqual(hikes["Datadog"]["csv_lines"], [15, 26])
        self.assertEqual(hikes["Datadog"]["amount_comparison"]["delta_pct"], 20.0)

    def test_ghost_renewals_catch_offboarded_and_unassigned(self) -> None:
        ghosts = {
            f["vendor"]: f
            for f in self.report["findings"]
            if f["rule_id"] == "ghost_renewal"
        }
        self.assertEqual(set(ghosts.keys()), {"Miro", "Adobe Creative Cloud", "Zoom"})

        self.assertEqual(ghosts["Miro"]["csv_lines"], [23])
        self.assertEqual(
            ghosts["Miro"]["amount_comparison"]["sub_reason"], "offboarded_owner"
        )
        self.assertIn("Jordan Patel", ghosts["Miro"]["owner_to_verify"])

        self.assertEqual(ghosts["Adobe Creative Cloud"]["csv_lines"], [27])
        self.assertIn("Taylor Kim", ghosts["Adobe Creative Cloud"]["owner_to_verify"])

        self.assertEqual(ghosts["Zoom"]["csv_lines"], [28])
        self.assertEqual(
            ghosts["Zoom"]["amount_comparison"]["sub_reason"], "unassigned_owner"
        )
        self.assertIn("Unassigned", ghosts["Zoom"]["owner_to_verify"])

    def test_ai_spend_spikes_aggregate_monthly_baseline(self) -> None:
        spikes = {
            f["vendor"]: f
            for f in self.report["findings"]
            if f["rule_id"] == "ai_spend_spike"
        }
        self.assertEqual(set(spikes.keys()), {"OpenAI API", "Anthropic API"})

        # OpenAI: Sep 310 + Oct 340 -> avg 325.00; Nov 680 + 510 = 1190.00 (+266.15%)
        openai = spikes["OpenAI API"]
        self.assertEqual(openai["csv_lines"], [5, 13, 25, 30])
        self.assertEqual(openai["amount_comparison"]["baseline_amount"], "325.00")
        self.assertEqual(openai["amount_comparison"]["observed_amount"], "1190.00")
        self.assertEqual(openai["amount_comparison"]["delta_amount"], "865.00")
        self.assertEqual(openai["amount_comparison"]["delta_pct"], 266.15)
        self.assertIn("Samira Chen", openai["owner_to_verify"])

        # Anthropic: Oct 220 -> Nov 615 (+179.55%)
        anthropic = spikes["Anthropic API"]
        self.assertEqual(anthropic["csv_lines"], [14, 29])
        self.assertEqual(anthropic["amount_comparison"]["delta_pct"], 179.55)
        self.assertIn("Devon Brooks", anthropic["owner_to_verify"])

    def test_every_finding_enforces_required_citation_and_approval_invariants(self) -> None:
        for f in self.report["findings"]:
            self.assertTrue(f["finding_id"].startswith("F-"))
            self.assertGreaterEqual(len(f["csv_lines"]), 1)
            self.assertTrue(all(line >= 2 for line in f["csv_lines"]))
            self.assertTrue(f["owner_to_verify"].strip())
            self.assertTrue(f["requires_human_approval"])
            cmp_data = f["amount_comparison"]
            for key in ("currency", "baseline_amount", "observed_amount", "delta_amount"):
                self.assertIn(key, cmp_data)


class TestDeterministicRuleBoundaries(unittest.TestCase):
    def test_price_hike_exact_10_percent_does_not_fire_but_above_does(self) -> None:
        csv_text = "\n".join(
            [
                "date,merchant,amount,currency,card_last4,cardholder,owner_status",
                "2026-09-01,LINEAR *TEAM,100.00,USD,4001,Alex Rivera,active",
                "2026-10-01,LINEAR *TEAM,110.00,USD,4001,Alex Rivera,active",
                "2026-09-01,FIGMA *TEAM,100.00,USD,4002,Priya Nair,active",
                "2026-10-01,FIGMA *TEAM,111.00,USD,4002,Priya Nair,active",
            ]
        )
        report = audit_csv.audit_statement(csv_text)
        hikes = [f for f in report["findings"] if f["rule_id"] == "price_hike"]
        self.assertEqual(len(hikes), 1)
        self.assertEqual(hikes[0]["vendor"], "Figma")
        self.assertEqual(hikes[0]["csv_lines"], [4, 5])
        self.assertEqual(hikes[0]["amount_comparison"]["delta_pct"], 11.0)

    def test_duplicate_window_boundary_7_days_vs_8_days(self) -> None:
        csv_text = "\n".join(
            [
                "date,merchant,amount,currency,card_last4,cardholder,owner_status",
                "2026-11-01,NOTION *TEAM,100.00,USD,4001,Alex Rivera,active",
                "2026-11-08,NOTION *TEAM,100.00,USD,4001,Alex Rivera,active",
                "2026-11-01,SLACK *PRO,100.00,USD,4001,Alex Rivera,active",
                "2026-11-09,SLACK *PRO,100.00,USD,4001,Alex Rivera,active",
            ]
        )
        report = audit_csv.audit_statement(csv_text)
        dups = [f for f in report["findings"] if f["rule_id"] == "duplicate_charge"]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["vendor"], "Notion")
        self.assertEqual(dups[0]["csv_lines"], [2, 3])

    def test_external_offboarded_roster_triggers_ghost_renewal(self) -> None:
        csv_text = "\n".join(
            [
                "date,merchant,amount,cardholder",
                "2026-11-05,MIRO *TEAM,96.00,Jamie Lin",
                "2026-11-05,SLACK *PRO,120.00,Alex Rivera",
            ]
        )
        report = audit_csv.audit_statement(csv_text, offboarded_roster=["Jamie Lin"])
        ghosts = [f for f in report["findings"] if f["rule_id"] == "ghost_renewal"]
        self.assertEqual(len(ghosts), 1)
        self.assertEqual(ghosts[0]["vendor"], "Miro")
        self.assertEqual(ghosts[0]["csv_lines"], [2])
        self.assertIn("Jamie Lin", ghosts[0]["owner_to_verify"])

    def test_ai_spike_ignores_small_noise_below_min_delta(self) -> None:
        csv_text = "\n".join(
            [
                "date,merchant,amount,cardholder,owner_status",
                "2026-10-05,OPENAI *API,20.00,Samira Chen,active",
                "2026-11-05,OPENAI *API,80.00,Samira Chen,active",
            ]
        )
        report = audit_csv.audit_statement(csv_text)
        spikes = [f for f in report["findings"] if f["rule_id"] == "ai_spend_spike"]
        # +300% but delta is $60 < $100 min_delta
        self.assertEqual(len(spikes), 0)

    def test_credits_and_refunds_are_skipped_cleanly(self) -> None:
        csv_text = "\n".join(
            [
                "date,merchant,amount,cardholder,owner_status",
                "2026-10-01,SLACK *PRO,300.00,Alex Rivera,active",
                "2026-10-02,SLACK *PRO,-300.00,Alex Rivera,active",
                "2026-11-01,SLACK *PRO,300.00,Alex Rivera,active",
            ]
        )
        report = audit_csv.audit_statement(csv_text)
        self.assertEqual(report["summary"]["rows_audited"], 2)
        self.assertEqual(report["summary"]["skipped_non_positive_rows"], 1)
        self.assertEqual(report["summary"]["findings_total"], 0)

    def test_rules_yaml_and_json_thresholds_stay_in_sync(self) -> None:
        rules_json = json.loads(
            (REPO_ROOT / "rules" / "audit_rules.json").read_text(encoding="utf-8")
        )
        yaml_text = (REPO_ROOT / "rules" / "audit_rules.yaml").read_text(
            encoding="utf-8"
        )
        for key, value in rules_json["thresholds"].items():
            pattern = re.compile(
                rf"^\s*{re.escape(key)}:\s*{re.escape(str(value))}\s*$",
                re.MULTILINE,
            )
            self.assertRegex(
                yaml_text,
                pattern,
                f"YAML/JSON threshold mismatch for '{key}' (expected {value})",
            )
        for rule in rules_json["rules"]:
            self.assertIn(f"rule_id: {rule['rule_id']}", yaml_text)

    def test_schema_file_is_valid_json_draft_2020_12(self) -> None:
        schema = json.loads(
            (REPO_ROOT / "schema" / "audit_finding.schema.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            schema["$schema"], "https://json-schema.org/draft/2020-12/schema"
        )
        self.assertIs(schema["properties"]["requires_human_approval"]["const"], True)


class TestCLIContract(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "auditor" / "audit_csv.py"), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_human_report_exits_zero_without_strict(self) -> None:
        proc = self._run_cli(
            "--input",
            str(REPO_ROOT / "samples" / "sample_card_statement.csv"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Findings: 9", proc.stdout)
        self.assertIn("owner_to_verify", proc.stdout)
        self.assertIn("L20, L21", proc.stdout)

    def test_cli_strict_exits_two_on_anomalies(self) -> None:
        proc = self._run_cli(
            "--input",
            str(REPO_ROOT / "samples" / "sample_card_statement.csv"),
            "--strict",
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("STRICT MODE", proc.stdout)

    def test_cli_json_flag_emits_valid_json(self) -> None:
        proc = self._run_cli(
            "--input",
            str(REPO_ROOT / "samples" / "sample_card_statement.csv"),
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["summary"]["findings_total"], 9)

    def test_cli_strict_exits_zero_on_clean_statement(self) -> None:
        clean_csv = "\n".join(
            [
                "date,merchant,amount,cardholder,owner_status",
                "2026-10-01,SLACK *PRO,300.00,Alex Rivera,active",
                "2026-11-01,SLACK *PRO,300.00,Alex Rivera,active",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_csv = Path(tmp_dir) / "clean.csv"
            tmp_csv.write_text(clean_csv, encoding="utf-8")
            proc = self._run_cli("--input", str(tmp_csv), "--strict")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
