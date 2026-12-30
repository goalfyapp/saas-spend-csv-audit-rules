#!/usr/bin/env python3
"""Zero-OAuth deterministic SaaS & AI Spend CSV Auditor.

Uses Python 3.9+ standard library only (zero third-party dependencies).
Reads a redacted corporate card or expense CSV statement and deterministically
flags four anomaly classes with source CSV line citations, exact Decimal amount
comparisons, and an explicit owner-to-verify field:
  1. duplicate_charge — same-cycle identical charges within duplicate_window_days
  2. price_hike       — recurring SaaS subscription increases > 10% MoM/period
  3. ghost_renewal    — charges tied to offboarded or unassigned owners
  4. ai_spend_spike   — AI API monthly spend surges vs. trailing baseline

Sample/verification workflow only; does not constitute accounting, financial,
or tax advice.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_RULES_PATH = Path(__file__).resolve().parent.parent / "rules" / "audit_rules.json"

COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    "date": ("date", "transaction_date", "posted_date", "charge_date"),
    "merchant": ("merchant", "vendor", "description", "merchant_name"),
    "amount": ("amount", "charge_amount", "usd_amount", "total"),
    "currency": ("currency", "ccy"),
    "card_last4": ("card_last4", "card", "last4", "account"),
    "cardholder": ("cardholder", "owner", "employee", "requester"),
    "owner_status": ("owner_status", "employee_status", "status"),
    "department": ("department", "team", "cost_center"),
    "billing_cycle": ("billing_cycle", "cadence", "cycle"),
    "memo": ("memo", "notes", "note"),
}

TWO_PLACES = Decimal("0.01")


@dataclass(frozen=True)
class Transaction:
    csv_line: int
    date: dt.date
    raw_merchant: str
    vendor: str
    amount: Decimal
    currency: str
    card_last4: Optional[str]
    cardholder: Optional[str]
    owner_status: Optional[str]
    department: Optional[str]
    billing_cycle: str
    memo: str
    is_ai_vendor: bool

    @property
    def month_key(self) -> str:
        return self.date.strftime("%Y-%m")

    def to_evidence_dict(self) -> Dict[str, Any]:
        return {
            "csv_line": self.csv_line,
            "date": self.date.isoformat(),
            "raw_merchant": self.raw_merchant,
            "amount": format_money(self.amount),
            "currency": self.currency,
            "card_last4": self.card_last4,
            "cardholder": self.cardholder,
            "owner_status": self.owner_status,
        }


def format_money(value: Decimal) -> str:
    return f"{value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP):.2f}"


def pct_change(baseline: Decimal, observed: Decimal) -> Optional[float]:
    if baseline <= Decimal("0"):
        return None
    pct = ((observed - baseline) / baseline) * Decimal("100")
    return float(pct.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))


def load_rules(rules_path: Optional[Path] = None) -> Dict[str, Any]:
    path = rules_path or DEFAULT_RULES_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def parse_date(raw: str, csv_line: int) -> dt.date:
    text = raw.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m-%d-%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date '{raw}' at CSV line {csv_line}; expected YYYY-MM-DD.")


def parse_amount(raw: str, csv_line: int) -> Decimal:
    cleaned = raw.strip().replace(",", "").replace("$", "").replace("USD", "").strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1].strip()
    try:
        return Decimal(cleaned).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount '{raw}' at CSV line {csv_line}.") from exc


def normalize_vendor(raw_merchant: str, rules: Dict[str, Any]) -> str:
    cleaned = re.sub(r"\s+", " ", raw_merchant.strip())
    for alias in rules.get("merchant_aliases", []):
        if re.search(alias["pattern"], cleaned, re.IGNORECASE):
            return str(alias["canonical"])
    stripped = re.sub(r"\*.*", "", cleaned)
    stripped = re.sub(r"\b(?:inc|llc|ltd|corp|co)\b\.?", "", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -_")
    return stripped.title() if stripped else cleaned


def classify_ai_vendor(raw_merchant: str, vendor: str, rules: Dict[str, Any]) -> bool:
    ai_vendors = {v.strip().lower() for v in rules.get("ai_vendors", [])}
    if vendor.strip().lower() in ai_vendors:
        return True
    combined = f"{raw_merchant} {vendor}".lower()
    for kw in rules.get("ai_vendor_keywords", []):
        if kw.lower() in combined:
            return True
    return False


def infer_billing_cycle(
    explicit_cycle: str, raw_merchant: str, memo: str, is_ai_vendor: bool
) -> str:
    norm = explicit_cycle.strip().lower()
    if norm in {"annual", "yearly", "year"}:
        return "annual"
    if norm in {"usage", "metered", "payg", "api"}:
        return "usage"
    if norm in {"monthly", "month", "subscription", "recurring"}:
        return "monthly"

    combined = f"{raw_merchant} {memo}".lower()
    if re.search(r"\b(?:annual|yearly|12[\s-]?month)\b", combined):
        return "annual"
    if is_ai_vendor and re.search(r"\b(?:api|usage|reload|token|credit)\b", combined):
        return "usage"
    return "monthly"


def _resolve_columns(headers: Sequence[str]) -> Dict[str, int]:
    norm_headers = [h.strip().lower() for h in headers]
    mapping: Dict[str, int] = {}
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in norm_headers:
                mapping[canonical] = norm_headers.index(alias)
                break
    missing = [req for req in ("date", "merchant", "amount") if req not in mapping]
    if missing:
        raise ValueError(
            f"CSV is missing required column(s): {', '.join(missing)}. "
            f"Found headers: {', '.join(headers)}"
        )
    return mapping


def load_offboarded_roster(path: Optional[Path]) -> Set[str]:
    if path is None:
        return set()
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return set()
    names: Set[str] = set()
    if path.suffix.lower() == ".json":
        payload = json.loads(raw)
        if isinstance(payload, list):
            for entry in payload:
                if isinstance(entry, str) and entry.strip():
                    names.add(entry.strip().lower())
                elif isinstance(entry, dict):
                    name = entry.get("name") or entry.get("cardholder") or entry.get("owner")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip().lower())
        elif isinstance(payload, dict) and isinstance(payload.get("offboarded"), list):
            for entry in payload["offboarded"]:
                if isinstance(entry, str) and entry.strip():
                    names.add(entry.strip().lower())
    else:
        reader = csv.reader(raw.splitlines())
        rows = list(reader)
        if rows:
            first_lower = [c.strip().lower() for c in rows[0]]
            start_idx = 1 if any(h in {"name", "cardholder", "owner", "employee"} for h in first_lower) else 0
            col_idx = 0
            if start_idx == 1:
                for key in ("name", "cardholder", "owner", "employee"):
                    if key in first_lower:
                        col_idx = first_lower.index(key)
                        break
            for row in rows[start_idx:]:
                if col_idx < len(row) and row[col_idx].strip():
                    names.add(row[col_idx].strip().lower())
    return names


def parse_transactions(
    csv_text: str,
    rules: Dict[str, Any],
) -> Tuple[List[Transaction], int]:
    """Parse CSV text into positive charge Transactions and count skipped credits/zero rows."""
    reader = csv.reader(csv_text.splitlines())
    try:
        headers = next(reader)
    except StopIteration as exc:
        raise ValueError("CSV input is empty.") from exc

    col_map = _resolve_columns(headers)
    transactions: List[Transaction] = []
    skipped_non_positive = 0

    while True:
        csv_line = reader.line_num + 1
        try:
            row = next(reader)
        except StopIteration:
            break
        if not row or all(not cell.strip() for cell in row):
            continue

        def get_cell(field: str) -> str:
            idx = col_map.get(field)
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        raw_date = get_cell("date")
        raw_merchant = get_cell("merchant")
        raw_amount = get_cell("amount")

        amount = parse_amount(raw_amount, csv_line)
        if amount <= Decimal("0"):
            skipped_non_positive += 1
            continue

        tx_date = parse_date(raw_date, csv_line)
        currency = (get_cell("currency") or "USD").upper()
        vendor = normalize_vendor(raw_merchant, rules)
        is_ai = classify_ai_vendor(raw_merchant, vendor, rules)
        memo = get_cell("memo")
        billing_cycle = infer_billing_cycle(
            get_cell("billing_cycle"), raw_merchant, memo, is_ai
        )

        card_last4 = get_cell("card_last4") or None
        cardholder = get_cell("cardholder") or None
        owner_status = get_cell("owner_status").lower() or None
        department = get_cell("department") or None

        transactions.append(
            Transaction(
                csv_line=csv_line,
                date=tx_date,
                raw_merchant=raw_merchant,
                vendor=vendor,
                amount=amount,
                currency=currency,
                card_last4=card_last4,
                cardholder=cardholder,
                owner_status=owner_status,
                department=department,
                billing_cycle=billing_cycle,
                memo=memo,
                is_ai_vendor=is_ai,
            )
        )

    return transactions, skipped_non_positive


def _format_owner_to_verify(txs: Sequence[Transaction], fallback: str = "Finance / Ops Lead (unassigned cardholder)") -> str:
    seen: List[str] = []
    for tx in txs:
        if tx.cardholder:
            label = f"{tx.cardholder} ({tx.department})" if tx.department else tx.cardholder
            if label not in seen:
                seen.append(label)
    if seen:
        return ", ".join(seen)
    depts = sorted({tx.department for tx in txs if tx.department})
    if depts:
        return f"Unassigned owner — verify with {' / '.join(depts)} Lead & Finance"
    return fallback


def detect_duplicate_charges(
    transactions: Sequence[Transaction], rules: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], Set[int]]:
    """Detect identical-amount same-vendor charges within duplicate_window_days.

    Returns (findings, duplicate_secondary_lines) so downstream price-hike checks
    do not compare a duplicate retry against its twin.
    """
    window_days = int(rules["thresholds"]["duplicate_window_days"])
    by_vendor: Dict[Tuple[str, str], List[Transaction]] = defaultdict(list)
    for tx in transactions:
        by_vendor[(tx.vendor, tx.currency)].append(tx)

    findings: List[Dict[str, Any]] = []
    duplicate_secondary_lines: Set[int] = set()

    for (vendor, currency), txs in sorted(by_vendor.items()):
        by_amount: Dict[Decimal, List[Transaction]] = defaultdict(list)
        for tx in txs:
            by_amount[tx.amount].append(tx)

        for amount, same_amt_txs in sorted(by_amount.items()):
            ordered = sorted(same_amt_txs, key=lambda t: (t.date, t.csv_line))
            clusters: List[List[Transaction]] = []
            for tx in ordered:
                if clusters and (tx.date - clusters[-1][-1].date).days <= window_days:
                    clusters[-1].append(tx)
                else:
                    clusters.append([tx])

            for cluster in clusters:
                if len(cluster) < 2:
                    continue
                for extra in cluster[1:]:
                    duplicate_secondary_lines.add(extra.csv_line)

                cards = {t.card_last4 for t in cluster if t.card_last4}
                cross_card = len(cards) > 1
                total_charged = amount * Decimal(len(cluster))
                excess = total_charged - amount
                span_days = (cluster[-1].date - cluster[0].date).days
                scope = "across multiple cards" if cross_card else "on the same card"

                findings.append(
                    {
                        "rule_id": "duplicate_charge",
                        "severity": "high",
                        "vendor": vendor,
                        "summary": (
                            f"{vendor} billed {currency} {format_money(amount)} "
                            f"{len(cluster)} times within {span_days} day(s) {scope} "
                            f"(potential duplicate exposure: {currency} {format_money(excess)})."
                        ),
                        "csv_lines": sorted(t.csv_line for t in cluster),
                        "evidence_rows": [t.to_evidence_dict() for t in cluster],
                        "amount_comparison": {
                            "currency": currency,
                            "baseline_amount": format_money(amount),
                            "observed_amount": format_money(total_charged),
                            "delta_amount": format_money(excess),
                            "delta_pct": pct_change(amount, total_charged),
                            "baseline_period": cluster[0].date.isoformat(),
                            "observed_period": cluster[-1].date.isoformat(),
                            "baseline_csv_lines": [cluster[0].csv_line],
                            "observed_csv_lines": [t.csv_line for t in cluster[1:]],
                            "duplicate_count": len(cluster),
                            "cross_card": cross_card,
                        },
                        "owner_to_verify": _format_owner_to_verify(cluster),
                        "recommended_check": (
                            "Confirm whether the repeated charge is a separate valid workspace/team "
                            "or a billing retry before requesting a refund or card dispute."
                        ),
                        "requires_human_approval": True,
                    }
                )

    return findings, duplicate_secondary_lines


def detect_price_hikes(
    transactions: Sequence[Transaction],
    rules: Dict[str, Any],
    duplicate_secondary_lines: Set[int],
) -> List[Dict[str, Any]]:
    """Detect recurring subscription price increases strictly exceeding threshold (>10%)."""
    pct_threshold = Decimal(str(rules["thresholds"]["price_hike_pct_threshold"]))
    min_delta = Decimal(str(rules["thresholds"]["price_hike_min_delta"]))
    window_days = int(rules["thresholds"]["duplicate_window_days"])

    grouped: Dict[Tuple[str, str, str], List[Transaction]] = defaultdict(list)
    for tx in transactions:
        if tx.csv_line in duplicate_secondary_lines:
            continue
        if tx.is_ai_vendor or tx.billing_cycle == "usage":
            continue
        grouped[(tx.vendor, tx.currency, tx.billing_cycle)].append(tx)

    findings: List[Dict[str, Any]] = []
    for (vendor, currency, cycle), txs in sorted(grouped.items()):
        ordered = sorted(txs, key=lambda t: (t.date, t.csv_line))
        for prev, curr in zip(ordered, ordered[1:]):
            if (curr.date - prev.date).days <= window_days and curr.month_key == prev.month_key:
                continue
            delta = curr.amount - prev.amount
            if delta < min_delta or prev.amount <= Decimal("0"):
                continue
            exact_pct = (delta / prev.amount) * Decimal("100")
            if exact_pct <= pct_threshold:
                continue

            rounded_pct = float(exact_pct.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))
            findings.append(
                {
                    "rule_id": "price_hike",
                    "severity": "medium",
                    "vendor": vendor,
                    "summary": (
                        f"{vendor} ({cycle}) increased from {currency} {format_money(prev.amount)} "
                        f"({prev.date.isoformat()}) to {currency} {format_money(curr.amount)} "
                        f"({curr.date.isoformat()}), a +{rounded_pct:.2f}% (+{currency} {format_money(delta)}) jump."
                    ),
                    "csv_lines": sorted([prev.csv_line, curr.csv_line]),
                    "evidence_rows": [prev.to_evidence_dict(), curr.to_evidence_dict()],
                    "amount_comparison": {
                        "currency": currency,
                        "baseline_amount": format_money(prev.amount),
                        "observed_amount": format_money(curr.amount),
                        "delta_amount": format_money(delta),
                        "delta_pct": rounded_pct,
                        "baseline_period": prev.date.isoformat(),
                        "observed_period": curr.date.isoformat(),
                        "baseline_csv_lines": [prev.csv_line],
                        "observed_csv_lines": [curr.csv_line],
                    },
                    "owner_to_verify": _format_owner_to_verify([curr, prev]),
                    "recommended_check": (
                        "Check invoice PDF for unapproved seat additions, plan tier upgrades, "
                        "or expired promotional discounts before the next billing date."
                    ),
                    "requires_human_approval": True,
                }
            )

    return findings


def detect_ghost_renewals(
    transactions: Sequence[Transaction],
    rules: Dict[str, Any],
    offboarded_roster: Set[str],
) -> List[Dict[str, Any]]:
    """Detect recurring or annual charges tied to offboarded or unassigned owners."""
    offboarded_statuses = {s.lower() for s in rules.get("offboarded_statuses", [])}
    unassigned_statuses = {s.lower() for s in rules.get("unassigned_statuses", [])}
    placeholders = {p.lower() for p in rules.get("placeholder_owners", [])}

    grouped: Dict[Tuple[str, str, str, str], List[Transaction]] = defaultdict(list)

    for tx in transactions:
        owner_norm = (tx.cardholder or "").strip().lower()
        status_norm = (tx.owner_status or "").strip().lower()

        reason: Optional[str] = None
        if status_norm in offboarded_statuses or (owner_norm and owner_norm in offboarded_roster):
            reason = "offboarded_owner"
        elif status_norm in unassigned_statuses or owner_norm in placeholders:
            reason = "unassigned_owner"

        if reason:
            grouped[(tx.vendor, tx.currency, reason, owner_norm or "unassigned")].append(tx)

    findings: List[Dict[str, Any]] = []
    for (vendor, currency, reason, _owner_key), txs in sorted(grouped.items()):
        ordered = sorted(txs, key=lambda t: (t.date, t.csv_line))
        total_exposure = sum((t.amount for t in ordered), Decimal("0.00"))
        latest = ordered[-1]

        if reason == "offboarded_owner":
            who = latest.cardholder or "Former cardholder"
            dept = f" ({latest.department})" if latest.department else ""
            owner_to_verify = (
                f"Former employee: {who}{dept} — confirm transfer/cancellation with "
                f"{latest.department or 'Department'} Manager & Finance"
            )
            summary = (
                f"{vendor} ({latest.billing_cycle}) charged {currency} {format_money(total_exposure)} "
                f"under offboarded owner {who}."
            )
            check = (
                "Verify whether active team members still depend on this account; "
                "reassign billing owner or schedule cancellation after human confirmation."
            )
        else:
            dept = latest.department or "Operations"
            owner_to_verify = f"Unassigned owner (card *{latest.card_last4 or '????'}) — verify with {dept} Lead & Finance"
            summary = (
                f"{vendor} ({latest.billing_cycle}) charged {currency} {format_money(total_exposure)} "
                f"with no assigned accountable owner."
            )
            check = (
                "Identify the active business owner for this shared card charge and attach "
                "an accountable reviewer before the next renewal."
            )

        findings.append(
            {
                "rule_id": "ghost_renewal",
                "severity": "high",
                "vendor": vendor,
                "summary": summary,
                "csv_lines": sorted(t.csv_line for t in ordered),
                "evidence_rows": [t.to_evidence_dict() for t in ordered],
                "amount_comparison": {
                    "currency": currency,
                    "baseline_amount": "0.00",
                    "observed_amount": format_money(total_exposure),
                    "delta_amount": format_money(total_exposure),
                    "delta_pct": None,
                    "baseline_period": None,
                    "observed_period": latest.date.isoformat(),
                    "baseline_csv_lines": [],
                    "observed_csv_lines": sorted(t.csv_line for t in ordered),
                    "sub_reason": reason,
                },
                "owner_to_verify": owner_to_verify,
                "recommended_check": check,
                "requires_human_approval": True,
            }
        )

    return findings


def detect_ai_spend_spikes(
    transactions: Sequence[Transaction], rules: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Detect monthly AI API spend spikes vs. trailing monthly average for each AI vendor."""
    pct_threshold = Decimal(str(rules["thresholds"]["ai_spike_pct_threshold"]))
    min_delta = Decimal(str(rules["thresholds"]["ai_spike_min_delta"]))

    by_vendor_month: Dict[Tuple[str, str], Dict[str, List[Transaction]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for tx in transactions:
        if tx.is_ai_vendor:
            by_vendor_month[(tx.vendor, tx.currency)][tx.month_key].append(tx)

    findings: List[Dict[str, Any]] = []
    for (vendor, currency), month_map in sorted(by_vendor_month.items()):
        months = sorted(month_map.keys())
        if len(months) < 2:
            continue

        prior_totals: List[Decimal] = []
        prior_rows: List[Transaction] = []
        prior_months: List[str] = []

        for month in months:
            month_txs = sorted(month_map[month], key=lambda t: (t.date, t.csv_line))
            month_total = sum((t.amount for t in month_txs), Decimal("0.00"))

            if prior_totals:
                baseline = (
                    sum(prior_totals, Decimal("0.00")) / Decimal(len(prior_totals))
                ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                delta = month_total - baseline
                if baseline > Decimal("0") and delta >= min_delta:
                    exact_pct = (delta / baseline) * Decimal("100")
                    if exact_pct >= pct_threshold:
                        rounded_pct = float(exact_pct.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))
                        baseline_label = (
                            prior_months[0]
                            if len(prior_months) == 1
                            else f"{prior_months[0]}..{prior_months[-1]} avg"
                        )
                        all_rows = sorted(
                            prior_rows + month_txs, key=lambda t: (t.date, t.csv_line)
                        )
                        findings.append(
                            {
                                "rule_id": "ai_spend_spike",
                                "severity": "high",
                                "vendor": vendor,
                                "summary": (
                                    f"{vendor} monthly spend jumped from {currency} {format_money(baseline)} "
                                    f"({baseline_label}) to {currency} {format_money(month_total)} ({month}), "
                                    f"up +{rounded_pct:.2f}% (+{currency} {format_money(delta)})."
                                ),
                                "csv_lines": sorted(t.csv_line for t in all_rows),
                                "evidence_rows": [t.to_evidence_dict() for t in all_rows],
                                "amount_comparison": {
                                    "currency": currency,
                                    "baseline_amount": format_money(baseline),
                                    "observed_amount": format_money(month_total),
                                    "delta_amount": format_money(delta),
                                    "delta_pct": rounded_pct,
                                    "baseline_period": baseline_label,
                                    "observed_period": month,
                                    "baseline_csv_lines": sorted(t.csv_line for t in prior_rows),
                                    "observed_csv_lines": sorted(t.csv_line for t in month_txs),
                                },
                                "owner_to_verify": _format_owner_to_verify(month_txs),
                                "recommended_check": (
                                    "Audit API key usage logs, batch eval jobs, and auto-reload caps "
                                    "with the engineering owner before adjusting spend limits."
                                ),
                                "requires_human_approval": True,
                            }
                        )

            prior_totals.append(month_total)
            prior_rows.extend(month_txs)
            prior_months.append(month)

    return findings


def audit_statement(
    csv_text: str,
    rules: Optional[Dict[str, Any]] = None,
    offboarded_roster: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Run all four deterministic SaaS/AI spend audit rules on CSV text."""
    active_rules = rules if rules is not None else load_rules()
    roster_set = {name.strip().lower() for name in (offboarded_roster or []) if name and name.strip()}

    transactions, skipped_non_positive = parse_transactions(csv_text, active_rules)

    dup_findings, duplicate_secondary_lines = detect_duplicate_charges(transactions, active_rules)
    hike_findings = detect_price_hikes(transactions, active_rules, duplicate_secondary_lines)
    ghost_findings = detect_ghost_renewals(transactions, active_rules, roster_set)
    ai_findings = detect_ai_spend_spikes(transactions, active_rules)

    raw_findings = dup_findings + hike_findings + ghost_findings + ai_findings
    findings: List[Dict[str, Any]] = []
    for idx, finding in enumerate(raw_findings, start=1):
        ordered = {"finding_id": f"F-{idx:03d}"}
        ordered.update(finding)
        findings.append(ordered)

    counts_by_rule = {
        "duplicate_charge": len(dup_findings),
        "price_hike": len(hike_findings),
        "ghost_renewal": len(ghost_findings),
        "ai_spend_spike": len(ai_findings),
    }

    total_audited_spend = sum((t.amount for t in transactions), Decimal("0.00"))
    reviewable_delta_total = sum(
        (Decimal(f["amount_comparison"]["delta_amount"]) for f in findings),
        Decimal("0.00"),
    )

    return {
        "ruleset_version": active_rules.get("ruleset_version", "1.0.0"),
        "disclaimer": active_rules.get(
            "disclaimer",
            "Sample/verification workflow only; does not constitute accounting, financial, or tax advice.",
        ),
        "summary": {
            "rows_audited": len(transactions),
            "skipped_non_positive_rows": skipped_non_positive,
            "total_spend_audited": format_money(total_audited_spend),
            "findings_total": len(findings),
            "counts_by_rule": counts_by_rule,
            "reviewable_delta_total": format_money(reviewable_delta_total),
            "requires_human_approval": True,
        },
        "findings": findings,
    }


def format_human_report(report: Dict[str, Any], strict: bool = False) -> str:
    s = report["summary"]
    c = s["counts_by_rule"]
    lines: List[str] = [
        "=== Zero-OAuth SaaS & AI Spend CSV Audit Report ===",
        f"Ruleset v{report['ruleset_version']} | Rows audited: {s['rows_audited']} | Total spend: USD {s['total_spend_audited']}",
        (
            f"Findings: {s['findings_total']} "
            f"(duplicate_charge={c['duplicate_charge']}, price_hike={c['price_hike']}, "
            f"ghost_renewal={c['ghost_renewal']}, ai_spend_spike={c['ai_spend_spike']})"
        ),
        f"Estimated reviewable delta: USD {s['reviewable_delta_total']} | Human approval gate: ALWAYS REQUIRED",
        f"Notice: {report['disclaimer']}",
        "",
    ]

    if not report["findings"]:
        lines.append("No anomalies detected under current deterministic thresholds.")
    else:
        for f in report["findings"]:
            cmp_data = f["amount_comparison"]
            csv_line_str = ", ".join(f"L{n}" for n in f["csv_lines"])
            pct_str = f" ({cmp_data['delta_pct']:+.2f}%)" if cmp_data["delta_pct"] is not None else ""
            lines.append(
                f"[{f['finding_id']}] {f['rule_id'].upper()} | severity={f['severity']} | vendor={f['vendor']}"
            )
            lines.append(f"  csv_lines      : {csv_line_str}")
            lines.append(
                f"  amount_compare : {cmp_data['currency']} {cmp_data['baseline_amount']} -> "
                f"{cmp_data['currency']} {cmp_data['observed_amount']} "
                f"(delta +{cmp_data['currency']} {cmp_data['delta_amount']}{pct_str})"
            )
            lines.append(f"  owner_to_verify: {f['owner_to_verify']}")
            lines.append(f"  summary        : {f['summary']}")
            lines.append(f"  check          : {f['recommended_check']}")
            lines.append("")

    if strict and s["findings_total"] > 0:
        lines.append(
            "STRICT MODE: Exiting with code 2 because one or more spend anomalies require human review."
        )
    elif strict:
        lines.append("STRICT MODE: Passed with 0 findings.")

    return "\n".join(lines).rstrip() + "\n"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Deterministic Zero-OAuth SaaS & AI spend CSV auditor "
            "(Python standard library only)."
        )
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to redacted card statement or expense CSV file.",
    )
    parser.add_argument(
        "--rules",
        default=str(DEFAULT_RULES_PATH),
        help="Path to audit_rules.json (defaults to bundled rules/audit_rules.json).",
    )
    parser.add_argument(
        "--offboarded",
        default=None,
        help="Optional CSV or JSON file listing offboarded employee names.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit deterministic machine-readable JSON output.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 2 whenever one or more spend anomalies are detected.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        csv_text = Path(args.input).read_text(encoding="utf-8")
        rules = load_rules(Path(args.rules))
        roster = load_offboarded_roster(Path(args.offboarded)) if args.offboarded else set()
        report = audit_statement(csv_text, rules=rules, offboarded_roster=roster)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Audit error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_human_report(report, strict=args.strict), end="")

    if args.strict and report["summary"]["findings_total"] > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
