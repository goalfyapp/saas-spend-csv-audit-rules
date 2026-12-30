# saas-spend-csv-audit-rules

Zero-OAuth deterministic SaaS and AI spend CSV audit ruleset for finance and operations teams. Upload or pass a redacted corporate card or expense CSV locally—no bank OAuth credentials, no virtual-card migration—to flag duplicate charges, silent price hikes (>10%), ghost/offboarded renewals, and AI API spend spikes with exact CSV line citations, amount comparisons, and owners to verify.

> **Disclaimer:** Sample/verification workflow only; does not constitute accounting, financial, or tax advice. All sample rows in `samples/sample_card_statement.csv` are 100% synthetic, fictional data.

## Zero-OAuth CSV Audit vs. Bank-OAuth SaaS Management

| Dimension | Zero-OAuth CSV Ruleset (this repo) | Bank-OAuth SaaS Management Platforms (SMP) | Manual Spreadsheet Review |
|---|---|---|---|
| Bank / card OAuth required | **No** (redacted local CSV export) | Yes (live bank/ERP/SSO tokens) | No |
| Time to first audit | < 2 minutes (Python stdlib CLI) | Days to weeks (security & IT review) | 1-3 hours per monthly close |
| Deterministic line citations | **Yes** (`L20, L21` exact CSV lines) | Varies (often opaque summaries) | Manual only |
| AI API spend spike tracking | **Built-in** (OpenAI, Anthropic, etc.) | Often weak on metered API reloads | Easy to miss split reloads |
| Unintended auto-cancellation risk | **Zero** (`requires_human_approval=true`) | Medium if auto-remediation enabled | Zero |
| Best fit | 10-200 person teams auditing monthly statements | 200+ seat enterprises with dedicated IT | One-off spot checks |

## Deterministic Audit Rules

Canonical rules live in [`rules/audit_rules.json`](rules/audit_rules.json) with a synced human-readable mirror in [`rules/audit_rules.yaml`](rules/audit_rules.yaml) and output schema in [`schema/audit_finding.schema.json`](schema/audit_finding.schema.json).

| Rule ID | Anomaly Detected | Deterministic Trigger | Required Output Fields |
|---|---|---|---|
| `duplicate_charge` | Same-cycle duplicate charges | Identical normalized vendor + identical `Decimal` amount within `<= 7` days (same card or cross-card) | `csv_lines`, `amount_comparison` (single vs. total + delta), `owner_to_verify` |
| `price_hike` | Silent subscription price hike | Consecutive recurring SaaS period increase strictly `> 10.0%` and `>= $1.00` (excludes metered AI usage and exact duplicate retries) | `csv_lines` (prior + current), `amount_comparison` (before/after/%), `owner_to_verify` |
| `ghost_renewal` | Ghost / orphaned seat renewal | Charge linked to an `offboarded`/`inactive`/`departed` status, an external `--offboarded` roster match, or a blank/placeholder owner | `csv_lines`, `amount_comparison` (baseline `0.00` vs. exposure), `owner_to_verify` |
| `ai_spend_spike` | AI API usage surge | Monthly spend for an AI/LLM vendor jumps `>= 50.0%` and `>= $100.00` over that vendor's trailing monthly baseline average | `csv_lines` (baseline + spike lines), `amount_comparison` (baseline vs. spike), `owner_to_verify` |

## Quick Start (Zero Dependencies, Python 3.9+)

Run the auditor against the bundled synthetic 29-row corporate card statement:

```bash
python3 auditor/audit_csv.py --input samples/sample_card_statement.csv
```

Emit machine-readable JSON matching `schema/audit_finding.schema.json`:

```bash
python3 auditor/audit_csv.py --input samples/sample_card_statement.csv --json
```

Use `--strict` in CI or month-end verification jobs to exit with code `2` whenever anomalies require human sign-off (and pass an optional `--offboarded` CSV/JSON HR roster):

```bash
python3 auditor/audit_csv.py \
  --input samples/sample_card_statement.csv \
  --strict
```

Run the full unit test suite (standard library `unittest`, zero pip installs):

```bash
python3 -m unittest discover -s tests -v
```

### Sample Output

```text
=== Zero-OAuth SaaS & AI Spend CSV Audit Report ===
Ruleset v1.0.0 | Rows audited: 29 | Total spend: USD 10620.88
Findings: 9 (duplicate_charge=2, price_hike=2, ghost_renewal=3, ai_spend_spike=2)
Estimated reviewable delta: USD 3389.88 | Human approval gate: ALWAYS REQUIRED
Notice: Sample/verification workflow only; does not constitute accounting, financial, or tax advice.

[F-001] DUPLICATE_CHARGE | severity=high | vendor=Loom
  csv_lines      : L22, L24
  amount_compare : USD 180.00 -> USD 360.00 (delta +USD 180.00 (+100.00%))
  owner_to_verify: Morgan Ellis (Marketing), Priya Nair (Design)
  summary        : Loom billed USD 180.00 2 times within 2 day(s) across multiple cards (potential duplicate exposure: USD 180.00).

[F-002] DUPLICATE_CHARGE | severity=high | vendor=Notion
  csv_lines      : L20, L21
  amount_compare : USD 240.00 -> USD 480.00 (delta +USD 240.00 (+100.00%))
  owner_to_verify: Alex Rivera (Operations)
  summary        : Notion billed USD 240.00 2 times within 1 day(s) on the same card (potential duplicate exposure: USD 240.00).

[F-004] PRICE_HIKE | severity=medium | vendor=Figma
  csv_lines      : L10, L19
  amount_compare : USD 450.00 -> USD 585.00 (delta +USD 135.00 (+30.00%))
  owner_to_verify: Priya Nair (Design)
  summary        : Figma (monthly) increased from USD 450.00 (2026-10-03) to USD 585.00 (2026-11-03), a +30.00% (+USD 135.00) jump.

[F-006] GHOST_RENEWAL | severity=high | vendor=Miro
  csv_lines      : L23
  amount_compare : USD 0.00 -> USD 192.00 (delta +USD 192.00)
  owner_to_verify: Former employee: Jordan Patel (Product) — confirm transfer/cancellation with Product Manager & Finance

[F-009] AI_SPEND_SPIKE | severity=high | vendor=OpenAI API
  csv_lines      : L5, L13, L25, L30
  amount_compare : USD 325.00 -> USD 1190.00 (delta +USD 865.00 (+266.15%))
  owner_to_verify: Samira Chen (Engineering)
  summary        : OpenAI API monthly spend jumped from USD 325.00 (2026-09..2026-10 avg) to USD 1190.00 (2026-11), up +266.15% (+USD 865.00).
```

## Repository Layout

- `rules/audit_rules.json` — Canonical deterministic thresholds, merchant normalization aliases, AI vendor matchers, and rule definitions.
- `rules/audit_rules.yaml` — Human-readable YAML mirror verified in sync with `audit_rules.json` by unit tests.
- `schema/audit_finding.schema.json` — JSON Schema (draft 2020-12) for structured spend findings.
- `auditor/audit_csv.py` — Zero-dependency Python 3.9+ CLI auditor using exact `Decimal` arithmetic.
- `samples/sample_card_statement.csv` — 29-row synthetic corporate card statement spanning three months (zero real PII or company data).
- `tests/test_audit_csv.py` — Full `unittest` suite covering all four rules, boundary conditions, schema parity, and CLI exit codes.

## Honest Limits

1. **Redaction happens before upload/run:** Always strip full card PANs, personal tax IDs, and confidential invoice memos before sharing CSV exports outside finance.
2. **Legitimate team growth can look like a hike:** Adding five new seats in Figma or running an approved evaluation batch on OpenAI will still fire a finding; every item forces `requires_human_approval: true` so the named owner confirms before any cancellation or chargeback.
3. **Multi-currency conversion:** This ruleset compares charges within the same currency code (`USD`, `EUR`, etc.) and does not fetch live FX rates.

## Related Workflow Preview

This open-source ruleset is published by [GoalfyApp](https://www.goalfyai.com/) as part of our deterministic, source-cited workflow library. View the Zero-OAuth SaaS Spend CSV Audit early-access preview here:

- Early-access preview: [https://www.goalfyai.com/early-access/saas-spend-csv-audit](https://www.goalfyai.com/early-access/saas-spend-csv-audit?utm_source=github&utm_medium=readme&utm_campaign=wave1_github&utm_content=saas_spend_01)
- Platform overview: [https://www.goalfyai.com/](https://www.goalfyai.com/)

## License

MIT License. See [`LICENSE`](LICENSE).
