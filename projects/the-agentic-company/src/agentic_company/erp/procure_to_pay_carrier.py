"""Carrier-manifest accruals owned by procure-to-pay.

O2C determines which parcels or pallets shipped and their allocated freight
cost.  This adapter turns the channel/day carrier manifest into one AP bill and
one accrual journal; normal P2P scheduling later pays the bill.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from agentic_company.engine.context import DayContext


@dataclass(frozen=True)
class CarrierManifest:
    manifest_id: str
    sim_date: date
    channel: str
    amount: float
    terms_days: int = 30


def accrue_carrier_manifest(ctx: DayContext, command: CarrierManifest) -> str:
    if command.sim_date != ctx.sim_date:
        raise ValueError("carrier manifest date must match the active simulation day")
    if command.channel not in {"dtc", "wholesale"}:
        raise ValueError(f"unsupported carrier manifest channel {command.channel!r}")
    if command.terms_days < 0:
        raise ValueError("carrier manifest terms_days must be non-negative")
    amount = round(float(command.amount), 2)
    if amount <= 0:
        raise ValueError("carrier manifest amount must be positive")
    bill_id = f"AP-{command.manifest_id}"
    due_date = command.sim_date + timedelta(days=command.terms_days)
    existing = ctx.conn.execute(
        "SELECT sim_date, vendor_type, supplier_id, ref_type, ref_id, bill_date, "
        "due_date, amount FROM finance.ap_bills WHERE bill_id = ?",
        [bill_id],
    ).fetchone()
    if existing is None:
        ctx.conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id, bill_date, "
        " due_date, amount, amount_paid, paid_date, status) "
            "VALUES (?, ?, 'carrier', ?, 'carrier_manifest', ?, ?, ?, ?, 0, NULL, 'open')",
            [
                bill_id,
                command.sim_date,
                f"CARRIER-{command.channel.upper()}",
                command.manifest_id,
                command.sim_date,
                due_date,
                amount,
            ],
        )
        ctx.ledger.post(
            "carrier_manifest_accrual",
            [("6300", amount), ("2000", -amount)],
            memo=f"{command.channel} carrier manifest",
            ref_type="carrier_manifest",
            ref_id=command.manifest_id,
            causation_type="shipment_batch",
            causation_id=command.manifest_id,
            correlation_id=command.manifest_id,
        )
        return bill_id

    expected = (
        command.sim_date,
        "carrier",
        f"CARRIER-{command.channel.upper()}",
        "carrier_manifest",
        command.manifest_id,
        command.sim_date,
        due_date,
        amount,
    )
    actual = (*existing[:-1], round(float(existing[-1]), 2))
    if actual != expected:
        raise ValueError(
            f"carrier manifest ID collision with different payload: "
            f"{command.manifest_id}"
        )
    gl = ctx.conn.execute(
        "SELECT sum(CASE WHEN account_code = '6300' THEN debit-credit ELSE 0 END), "
        "sum(CASE WHEN account_code = '2000' THEN debit-credit ELSE 0 END), "
        "count(DISTINCT journal_id), min(causation_type), min(causation_id), "
        "min(correlation_id), count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'carrier_manifest' AND ref_id = ?",
        [command.manifest_id],
    ).fetchone()
    if int(gl[2] or 0) == 0:
        buffered = [
            line
            for line in ctx.ledger._lines
            if line[9] == "carrier_manifest" and line[10] == command.manifest_id
        ]
        freight = sum(float(line[6]) - float(line[7]) for line in buffered if line[3] == "6300")
        payable = sum(float(line[6]) - float(line[7]) for line in buffered if line[3] == "2000")
        causes = {(line[11], line[12], line[13]) for line in buffered}
        journal_count = len({line[2] for line in buffered})
        line_count = len(buffered)
    else:
        freight, payable = float(gl[0]), float(gl[1])
        causes = {(gl[3], gl[4], gl[5])}
        journal_count = int(gl[2])
        line_count = int(gl[6])
    expected_cause = (
        "shipment_batch",
        command.manifest_id,
        command.manifest_id,
    )
    if (
        round(freight, 2) != amount
        or round(payable, 2) != -amount
        or causes != {expected_cause}
        or journal_count != 1
        or line_count != 2
    ):
        raise RuntimeError(
            f"carrier manifest {command.manifest_id} lacks its exact accrual journal"
        )
    return bill_id


__all__ = ["CarrierManifest", "accrue_carrier_manifest"]
