"""
Employee Leave Management Service (Paid Leave 'PL' & Casual Leave 'CCL').

Working Days Based Leave Accrual System:
- Paid Leave (PL): Every 20 eligible working days = 1 PL (10 working days = 0.5 PL),
  counter resets modulo 20 after each 20-day cycle with remainder carried forward,
  max 18/year, closing balance carries forward across years.
- Casual Leave (CCL): Every 52 attendance days = 1 CL (26 days = 0.5 CL),
  counting all attendance days day-wise regardless of status,
  counter resets modulo 52 after each 52-day cycle with remainder carried forward,
  max 7/year, expires 31 Dec (no carry forward).
- Existing 'CL' (Compensatory Leave), 'H', 'HD', etc. remain untouched.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.models import (
    HRAttendance,
    HREmployee,
    HREmployeeLeaveAccount,
    HRLeaveTransaction,
)

LEAVE_START_DATE = date(2026, 1, 1)
LEAVE_START_YEAR = 2026

PL_DAYS_PER_CREDIT = 20.0
PL_HALF_DAYS_PER_CREDIT = 10.0
PL_HALF_CREDIT = 0.5
PL_MAX_ANNUAL_EARNING = 18.0

CCL_DAYS_PER_CREDIT = 52.0
CCL_HALF_DAYS_PER_CREDIT = 26.0
CCL_HALF_CREDIT = 0.5
CCL_MAX_ANNUAL_EARNING = 7.0

# Eligible working day statuses for PL:
# Present (P) and Travel/Tour (TR) = 1.0 working day
# All other statuses (H, HD, HP, WO, HOL, A, UL, PL, L, CCL, CL) = 0.0
ELIGIBLE_FULL_STATUSES = {"P", "TR"}


def round_leave(val: float) -> float:
    return round(float(val or 0.0), 2)


def eligible_day_weight(status: str) -> float:
    if status in ELIGIBLE_FULL_STATUSES:
        return 1.0
    return 0.0


def format_days(val: float) -> str:
    """Format working days cleanly: 10.0 -> '10', 10.5 -> '10.5'."""
    r = round_leave(val)
    if r == int(r):
        return str(int(r))
    return f"{r:g}"


def get_cycle_progress(
    total_days: float,
    cycle_length: float,
    max_annual_earning: float,
    earned: float,
) -> float:
    """Return current cycle working-day counter (e.g., 10 for 10/20, 0 for 20/20)."""
    if total_days <= 0 or earned >= max_annual_earning:
        return 0.0
    return round_leave(float(total_days) % float(cycle_length))


def get_next_credit_remaining(
    total_days: float,
    cycle_length: float,
    max_annual_earning: float,
    earned: float,
) -> float:
    """Return eligible working days left to reach the next full/half credit cycle."""
    if earned >= max_annual_earning:
        return 0.0
    half_step = cycle_length / 2.0
    rem = half_step - (float(max(0.0, total_days)) % half_step)
    return round_leave(rem if rem > 0 else half_step)


def normalize_leave_type(status: Optional[str]) -> Optional[str]:
    if status in ("PL", "L", "HD", "HP"):
        return "PL"
    if status == "CCL":
        return "CCL"
    return None


def get_or_create_account(
    db: Session,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
) -> HREmployeeLeaveAccount:
    acc = (
        db.query(HREmployeeLeaveAccount)
        .filter(
            HREmployeeLeaveAccount.employee_id == employee_id,
            HREmployeeLeaveAccount.leave_type == leave_type,
            HREmployeeLeaveAccount.calendar_year == calendar_year,
        )
        .first()
    )
    if not acc:
        acc = HREmployeeLeaveAccount(
            employee_id=employee_id,
            leave_type=leave_type,
            calendar_year=calendar_year,
            opening_balance=0.0,
            total_earned=0.0,
            total_used=0.0,
            adjustments=0.0,
            expired=0.0,
            encashed=0.0,
            closing_balance=0.0,
            eligible_days=0.0,
            eligible_days_adjustment=0.0,
        )
        db.add(acc)
        db.flush()
    return acc


def recompute_account_from_ledger(
    db: Session,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
    eligible_days: Optional[float] = None,
) -> HREmployeeLeaveAccount:
    """Recompute account summary & running balance_after from permanent HRLeaveTransaction rows."""
    acc = get_or_create_account(db, employee_id, leave_type, calendar_year)
    txs = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == employee_id,
            HRLeaveTransaction.leave_type == leave_type,
            HRLeaveTransaction.calendar_year == calendar_year,
        )
        .order_by(HRLeaveTransaction.transaction_date.asc(), HRLeaveTransaction.id.asc())
        .all()
    )

    opening = 0.0
    earned = 0.0
    used = 0.0
    reversals = 0.0
    adjustments = 0.0
    expired = 0.0
    encashed = 0.0
    running = 0.0

    for tx in txs:
        c = float(tx.credit_days or 0.0)
        d = float(tx.deduction_days or 0.0)
        running = round_leave(running + c - d)
        if tx.balance_after != running:
            tx.balance_after = running

        ttype = tx.transaction_type
        if ttype == "Carry Forward":
            opening = round_leave(opening + c - d)
        elif ttype == "Credit":
            earned = round_leave(earned + c)
        elif ttype == "Used":
            used = round_leave(used + d)
        elif ttype == "Reversal":
            reversals = round_leave(reversals + c)
        elif ttype == "Adjustment":
            adjustments = round_leave(adjustments + c - d)
        elif ttype == "Expiry":
            expired = round_leave(expired + d)
        elif ttype == "Encashment":
            encashed = round_leave(encashed + d)

    net_used = round_leave(max(0.0, used - reversals))
    closing = round_leave(opening + earned + adjustments - net_used - expired - encashed)

    acc.opening_balance = opening
    acc.total_earned = earned
    acc.total_used = net_used
    acc.adjustments = adjustments
    acc.expired = expired
    acc.encashed = encashed
    acc.closing_balance = closing
    if eligible_days is not None:
        acc.eligible_days = round_leave(eligible_days)
    db.flush()
    return acc


def _add_tx_if_absent(
    db: Session,
    *,
    employee_id: int,
    leave_type: str,
    calendar_year: int,
    transaction_type: str,
    transaction_date: date,
    credit_days: float = 0.0,
    deduction_days: float = 0.0,
    remarks: str = "",
    idempotency_key: Optional[str] = None,
    attendance_record_id: Optional[int] = None,
    created_by: str = "System",
) -> Optional[HRLeaveTransaction]:
    if idempotency_key:
        existing = (
            db.query(HRLeaveTransaction)
            .filter(HRLeaveTransaction.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return None
    tx = HRLeaveTransaction(
        employee_id=employee_id,
        leave_type=leave_type,
        calendar_year=calendar_year,
        transaction_type=transaction_type,
        attendance_record_id=attendance_record_id,
        transaction_date=transaction_date,
        credit_days=round_leave(credit_days),
        deduction_days=round_leave(deduction_days),
        balance_after=0.0,
        remarks=remarks,
        idempotency_key=idempotency_key,
        created_by=created_by,
    )
    db.add(tx)
    db.flush()
    return tx


def _sync_working_day_credits(
    db: Session,
    *,
    employee_id: int,
    leave_type: str,
    yr: int,
    total_eligible_days: float,
    half_days_per_credit: float,
    half_credit: float,
    max_annual_earning: float,
    milestone_dates: dict[int, date],
    key_prefix: str,
    legacy_prefixes: tuple[str, ...],
    actor: str,
    label: str,
) -> None:
    """
    Synchronize auto-earned Credit transactions for working-day accrual milestones.
    - Removes legacy auto-accrual rows (e.g. PL_MONTHLY: / CCL_52DAY:) to prevent double counting.
    - Adds missing half-credit milestones (0.5 per 10 days for PL, 0.5 per 26 days for CL).
    - Removes obsolete milestones if attendance was corrected downward.
    - Preserves all manual Carry Forward, Adjustment, Used, Reversal, Encashment transactions.
    """
    existing_credits = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == employee_id,
            HRLeaveTransaction.leave_type == leave_type,
            HRLeaveTransaction.calendar_year == yr,
            HRLeaveTransaction.transaction_type == "Credit",
        )
        .all()
    )

    by_milestone: dict[int, HRLeaveTransaction] = {}
    for tx in existing_credits:
        ikey = tx.idempotency_key or ""
        if any(ikey.startswith(lp) for lp in legacy_prefixes):
            db.delete(tx)
            continue
        if ikey.startswith(key_prefix):
            suffix = ikey[len(key_prefix):]
            try:
                idx = int(suffix)
                if idx in by_milestone:
                    db.delete(tx)
                else:
                    by_milestone[idx] = tx
            except ValueError:
                db.delete(tx)

    max_milestones = int(round(max_annual_earning / half_credit))
    safe_days = max(0.0, round_leave(total_eligible_days))
    expected_milestones = min(max_milestones, int(safe_days // half_days_per_credit))

    # Remove obsolete milestones if attendance/adjustment was corrected downward
    for idx, tx in list(by_milestone.items()):
        if idx > expected_milestones:
            db.delete(tx)
            del by_milestone[idx]

    db.flush()

    # Ensure every expected milestone 1..expected_milestones has a Credit tx
    for k in range(1, expected_milestones + 1):
        milestone_day_num = int(round(k * half_days_per_credit))
        tx_date = milestone_dates.get(k, date(yr, 12, 31))
        remarks = (
            f"{label} credit (+{half_credit:g}) on completing "
            f"{milestone_day_num} eligible working days in {yr}"
        )
        existing_tx = by_milestone.get(k)
        if existing_tx:
            if round_leave(existing_tx.credit_days) != round_leave(half_credit):
                existing_tx.credit_days = round_leave(half_credit)
            if existing_tx.transaction_date != tx_date:
                existing_tx.transaction_date = tx_date
            if existing_tx.remarks != remarks:
                existing_tx.remarks = remarks
        else:
            _add_tx_if_absent(
                db,
                employee_id=employee_id,
                leave_type=leave_type,
                calendar_year=yr,
                transaction_type="Credit",
                transaction_date=tx_date,
                credit_days=half_credit,
                remarks=remarks,
                idempotency_key=f"{key_prefix}{k}",
                created_by=actor,
            )

    db.flush()


def sync_employee_leave_year(
    db: Session,
    employee_id: int,
    target_year: int,
    *,
    actor: str = "System",
    as_of_date: Optional[date] = None,
    skip_backfill_attendance_id: Optional[int] = None,
) -> dict[str, HREmployeeLeaveAccount]:
    """
    Idempotently sync PL & CCL working-days based accruals, PL carry-forward,
    and 31 Dec CCL expiry from LEAVE_START_YEAR up through target_year for one employee.
    """
    if target_year < LEAVE_START_YEAR:
        return {
            "PL": get_or_create_account(db, employee_id, "PL", target_year),
            "CCL": get_or_create_account(db, employee_id, "CCL", target_year),
        }

    emp = db.get(HREmployee, employee_id)
    if not emp:
        raise HTTPException(404, "Employee not found")

    today = as_of_date or date.today()
    doj = emp.date_of_joining

    pl_acc: Optional[HREmployeeLeaveAccount] = None
    ccl_acc: Optional[HREmployeeLeaveAccount] = None

    for yr in range(LEAVE_START_YEAR, target_year + 1):
        effective_start = date(yr, 1, 1)
        if doj and doj > effective_start:
            effective_start = doj

        raw_att_rows = (
            db.query(HRAttendance)
            .filter(
                HRAttendance.employee_id == employee_id,
                HRAttendance.year == yr,
                HRAttendance.attendance_date >= effective_start,
                HRAttendance.attendance_date >= LEAVE_START_DATE,
            )
            .order_by(HRAttendance.attendance_date.asc(), HRAttendance.id.desc())
            .all()
        )

        # Prevent duplicate counting by deduplicating on attendance_date
        seen_dates: set[date] = set()
        att_rows: list[HRAttendance] = []
        for row in raw_att_rows:
            if row.attendance_date in seen_dates:
                continue
            seen_dates.add(row.attendance_date)
            att_rows.append(row)

        # ── 1. Paid Leave (PL) Carry Forward from yr - 1 ────────────────────
        if yr > LEAVE_START_YEAR and pl_acc is not None:
            cf_key = f"PL_CARRY_FORWARD:{employee_id}:{yr}"
            cf_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == cf_key)
                .first()
            )
            prev_closing = max(0.0, round_leave(pl_acc.closing_balance))
            if cf_tx:
                if round_leave(cf_tx.credit_days) != prev_closing:
                    cf_tx.credit_days = prev_closing
                    cf_tx.remarks = f"Carry forward from {yr - 1} ({prev_closing:g} days)"
                    db.flush()
            elif prev_closing > 0:
                _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type="PL",
                    calendar_year=yr,
                    transaction_type="Carry Forward",
                    transaction_date=date(yr, 1, 1),
                    credit_days=prev_closing,
                    remarks=f"Carry forward from {yr - 1} ({prev_closing:g} days)",
                    idempotency_key=cf_key,
                    created_by=actor,
                )

        # Ensure accounts exist so we can read any admin working-day adjustments
        pl_acc = get_or_create_account(db, employee_id, "PL", yr)
        ccl_acc = get_or_create_account(db, employee_id, "CCL", yr)
        pl_wd_adj = float(pl_acc.eligible_days_adjustment or 0.0)
        ccl_wd_adj = float(ccl_acc.eligible_days_adjustment or 0.0)

        # ── 2. Calculate Eligible Working Days & Milestone Dates ────────────
        pl_milestone_dates: dict[int, date] = {}
        ccl_milestone_dates: dict[int, date] = {}
        running_pl_elig = 0.0
        running_ccl_elig = 0.0

        for row in att_rows:
            pl_w = eligible_day_weight(row.status)
            if pl_w > 0:
                prev_pl_m = int(max(0.0, running_pl_elig + pl_wd_adj) // PL_HALF_DAYS_PER_CREDIT)
                running_pl_elig = round_leave(running_pl_elig + pl_w)
                new_pl_m = int(max(0.0, running_pl_elig + pl_wd_adj) // PL_HALF_DAYS_PER_CREDIT)
                if new_pl_m > prev_pl_m:
                    for k in range(prev_pl_m + 1, min(new_pl_m, int(round(PL_MAX_ANNUAL_EARNING / PL_HALF_CREDIT))) + 1):
                        pl_milestone_dates[k] = row.attendance_date

        # Casual Leave (CCL) counts calendar days from first attendance date to last attendance date in yr
        ccl_att_dates = [
            r[0]
            for r in db.query(HRAttendance.attendance_date)
            .filter(
                HRAttendance.employee_id == employee_id,
                HRAttendance.year == yr,
                HRAttendance.attendance_date >= LEAVE_START_DATE,
            )
            .all()
            if r[0] is not None
        ]
        if ccl_att_dates:
            ccl_start = min(ccl_att_dates)
            ccl_end = max(ccl_att_dates)
            cur_d = ccl_start
            while cur_d <= ccl_end:
                prev_ccl_m = int(max(0.0, running_ccl_elig + ccl_wd_adj) // CCL_HALF_DAYS_PER_CREDIT)
                running_ccl_elig = round_leave(running_ccl_elig + 1.0)
                new_ccl_m = int(max(0.0, running_ccl_elig + ccl_wd_adj) // CCL_HALF_DAYS_PER_CREDIT)
                if new_ccl_m > prev_ccl_m:
                    for k in range(prev_ccl_m + 1, min(new_ccl_m, int(round(CCL_MAX_ANNUAL_EARNING / CCL_HALF_CREDIT))) + 1):
                        ccl_milestone_dates[k] = cur_d
                cur_d += timedelta(days=1)

        pl_total_elig = round_leave(max(0.0, running_pl_elig + pl_wd_adj))
        ccl_total_elig = round_leave(max(0.0, running_ccl_elig + ccl_wd_adj))

        # ── 3. Paid Leave (PL): Every 10 days = 0.5 PL (20 days = 1 PL) ─────
        _sync_working_day_credits(
            db,
            employee_id=employee_id,
            leave_type="PL",
            yr=yr,
            total_eligible_days=pl_total_elig,
            half_days_per_credit=PL_HALF_DAYS_PER_CREDIT,
            half_credit=PL_HALF_CREDIT,
            max_annual_earning=PL_MAX_ANNUAL_EARNING,
            milestone_dates=pl_milestone_dates,
            key_prefix=f"PL_WORKDAY:{employee_id}:{yr}:",
            legacy_prefixes=(f"PL_MONTHLY:{employee_id}:{yr}:",),
            actor=actor,
            label="Paid Leave",
        )
        pl_acc = recompute_account_from_ledger(db, employee_id, "PL", yr, eligible_days=pl_total_elig)

        # ── 4. Casual Leave (CL/CCL): Every 26 days = 0.5 CL (52 days = 1 CL, max 7/yr) ──
        _sync_working_day_credits(
            db,
            employee_id=employee_id,
            leave_type="CCL",
            yr=yr,
            total_eligible_days=ccl_total_elig,
            half_days_per_credit=CCL_HALF_DAYS_PER_CREDIT,
            half_credit=CCL_HALF_CREDIT,
            max_annual_earning=CCL_MAX_ANNUAL_EARNING,
            milestone_dates=ccl_milestone_dates,
            key_prefix=f"CCL_WORKDAY:{employee_id}:{yr}:",
            legacy_prefixes=(f"CCL_52DAY:{employee_id}:{yr}:",),
            actor=actor,
            label="Casual Leave",
        )
        ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=ccl_total_elig)

        # ── 4b. Backfill missing Used transactions for existing PL/CCL/HD attendance ──
        backfilled_pl = False
        backfilled_ccl = False
        for row in att_rows:
            if skip_backfill_attendance_id is not None and row.id == skip_backfill_attendance_id:
                continue
            if row.status not in ("PL", "L", "CCL", "HD", "HP"):
                continue
            ltype = normalize_leave_type(row.status)
            if not ltype:
                continue
            dur = 0.5 if row.status in ("HD", "HP") else float(row.leave_duration if row.leave_duration is not None else 1.0)
            if dur <= 0:
                continue
            used_cnt = (
                db.query(HRLeaveTransaction)
                .filter(
                    HRLeaveTransaction.employee_id == employee_id,
                    HRLeaveTransaction.calendar_year == yr,
                    HRLeaveTransaction.attendance_record_id == row.id,
                    HRLeaveTransaction.transaction_type == "Used",
                )
                .count()
            )
            rev_cnt = (
                db.query(HRLeaveTransaction)
                .filter(
                    HRLeaveTransaction.employee_id == employee_id,
                    HRLeaveTransaction.calendar_year == yr,
                    HRLeaveTransaction.attendance_record_id == row.id,
                    HRLeaveTransaction.transaction_type == "Reversal",
                )
                .count()
            )
            if used_cnt <= rev_cnt:
                added = _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type=ltype,
                    calendar_year=yr,
                    transaction_type="Used",
                    transaction_date=row.attendance_date,
                    deduction_days=dur,
                    attendance_record_id=row.id,
                    remarks=f"{'Half Day' if dur == 0.5 else 'Full Day'} {ltype} marked for {row.attendance_date.strftime('%d-%b-%Y')}",
                    idempotency_key=f"ATT_USE:{row.id}:{row.status}:{dur}:{used_cnt}",
                    created_by=actor,
                )
                if added:
                    if ltype == "PL":
                        backfilled_pl = True
                    else:
                        backfilled_ccl = True

        # ── 4c. Reconcile orphan/duplicate Used transactions against HRAttendance ──
        actual_by_type_date: dict[tuple[str, date], float] = {}
        for row in att_rows:
            if skip_backfill_attendance_id is not None and row.id == skip_backfill_attendance_id:
                continue
            if row.status not in ("PL", "L", "CCL", "HD", "HP"):
                continue
            ltype = normalize_leave_type(row.status)
            if not ltype:
                continue
            dur = 0.5 if row.status in ("HD", "HP") else float(row.leave_duration if row.leave_duration is not None else 1.0)
            if dur > 0:
                k = (ltype, row.attendance_date)
                actual_by_type_date[k] = round_leave(actual_by_type_date.get(k, 0.0) + dur)

        yr_use_rev_txs = (
            db.query(HRLeaveTransaction)
            .filter(
                HRLeaveTransaction.employee_id == employee_id,
                HRLeaveTransaction.calendar_year == yr,
                HRLeaveTransaction.transaction_type.in_(("Used", "Reversal")),
            )
            .all()
        )
        ledger_net_by_type_date: dict[tuple[str, date], float] = {}
        for tx in yr_use_rev_txs:
            if tx.transaction_type == "Used":
                is_att_linked = (
                    tx.attendance_record_id is not None
                    or (tx.idempotency_key or "").startswith("ATT_USE:")
                    or ("marked for" in (tx.remarks or ""))
                )
                if not is_att_linked:
                    continue
                k = (tx.leave_type, tx.transaction_date)
                ledger_net_by_type_date[k] = round_leave(
                    ledger_net_by_type_date.get(k, 0.0) + float(tx.deduction_days or 0.0)
                )
            elif tx.transaction_type == "Reversal":
                k = (tx.leave_type, tx.transaction_date)
                ledger_net_by_type_date[k] = round_leave(
                    ledger_net_by_type_date.get(k, 0.0) - float(tx.credit_days or 0.0)
                )

        for (ltype, tdate), ledger_amt in ledger_net_by_type_date.items():
            actual_amt = actual_by_type_date.get((ltype, tdate), 0.0)
            excess = round_leave(ledger_amt - actual_amt)
            if excess > 0:
                added = _add_tx_if_absent(
                    db,
                    employee_id=employee_id,
                    leave_type=ltype,
                    calendar_year=yr,
                    transaction_type="Reversal",
                    transaction_date=tdate,
                    credit_days=excess,
                    remarks=f"Auto-reconciled {excess:g} {ltype} day(s) for {tdate.strftime('%d-%b-%Y')} (attendance updated/cleared)",
                    idempotency_key=f"AUTO_RECONCILE_REV:{employee_id}:{ltype}:{tdate.isoformat()}:{ledger_amt:g}->{actual_amt:g}",
                    created_by=actor,
                )
                if added:
                    if ltype == "PL":
                        backfilled_pl = True
                    else:
                        backfilled_ccl = True

        if backfilled_pl:
            pl_acc = recompute_account_from_ledger(db, employee_id, "PL", yr, eligible_days=pl_total_elig)
        if backfilled_ccl:
            ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=ccl_total_elig)

        # ── 5. Year-End Casual Leave (CCL) Expiry on 31 Dec ─────────────────
        year_completed = (yr < target_year) or (today > date(yr, 12, 31))
        if year_completed:
            exp_key = f"CCL_EXPIRY:{employee_id}:{yr}"
            exp_tx = (
                db.query(HRLeaveTransaction)
                .filter(HRLeaveTransaction.idempotency_key == exp_key)
                .first()
            )
            current_exp = float(exp_tx.deduction_days or 0.0) if exp_tx else 0.0
            bal_before_exp = round_leave(float(ccl_acc.closing_balance or 0.0) + current_exp)
            if bal_before_exp > 0:
                if exp_tx:
                    if round_leave(exp_tx.deduction_days) != bal_before_exp:
                        exp_tx.deduction_days = bal_before_exp
                        exp_tx.remarks = f"Year-end Casual Leave expiry on 31 Dec {yr} ({bal_before_exp:g} unused days expired)"
                        db.flush()
                else:
                    _add_tx_if_absent(
                        db,
                        employee_id=employee_id,
                        leave_type="CCL",
                        calendar_year=yr,
                        transaction_type="Expiry",
                        transaction_date=date(yr, 12, 31),
                        deduction_days=bal_before_exp,
                        remarks=f"Year-end Casual Leave expiry on 31 Dec {yr} ({bal_before_exp:g} unused days expired)",
                        idempotency_key=exp_key,
                        created_by=actor,
                    )
            elif exp_tx:
                db.delete(exp_tx)
                db.flush()
            ccl_acc = recompute_account_from_ledger(db, employee_id, "CCL", yr, eligible_days=ccl_total_elig)

    return {"PL": pl_acc, "CCL": ccl_acc}


def reverse_attendance_leave_if_needed(
    db: Session,
    att_record: HRAttendance,
    *,
    actor: str = "System",
    reason: str = "attendance updated",
) -> None:
    """If an existing attendance record >= 2027-01-01 was PL or CCL, permanently log a Reversal."""
    if not att_record or att_record.attendance_date < LEAVE_START_DATE:
        return
    ltype = normalize_leave_type(att_record.status)
    if not ltype:
        return
    duration = 0.5 if att_record.status in ("HD", "HP") else float(att_record.leave_duration or 1.0)
    if duration <= 0:
        return

    _add_tx_if_absent(
        db,
        employee_id=att_record.employee_id,
        leave_type=ltype,
        calendar_year=att_record.attendance_date.year,
        transaction_type="Reversal",
        transaction_date=att_record.attendance_date,
        credit_days=duration,
        attendance_record_id=att_record.id,
        remarks=f"Restored {duration:g} {ltype} day(s) for {att_record.attendance_date.strftime('%d-%b-%Y')} ({reason})",
        created_by=actor,
    )
    recompute_account_from_ledger(db, att_record.employee_id, ltype, att_record.attendance_date.year)


def apply_attendance_leave_deduction(
    db: Session,
    att_record: HRAttendance,
    leave_duration: float,
    *,
    actor: str = "System",
) -> None:
    """Validate available balance and deduct PL or CCL for attendance_date >= 2027-01-01."""
    if att_record.attendance_date < LEAVE_START_DATE:
        return
    ltype = normalize_leave_type(att_record.status)
    if not ltype:
        return
    if leave_duration not in (0.5, 1.0):
        raise HTTPException(400, "Leave duration must be 1.0 (Full Day) or 0.5 (Half Day).")

    accounts = sync_employee_leave_year(
        db,
        att_record.employee_id,
        att_record.attendance_date.year,
        actor=actor,
        skip_backfill_attendance_id=att_record.id,
    )
    acc = accounts[ltype]
    available = round_leave(acc.closing_balance)

    if available <= 0:
        msg = "No Paid Leave Balance Available." if ltype == "PL" else "No Casual Leave Balance Available."
        raise HTTPException(400, msg)

    if available < leave_duration:
        label = "Paid Leave" if ltype == "PL" else "Casual Leave"
        raise HTTPException(
            400,
            f"Insufficient {label} balance ({available:g} available). Only Half Day (0.5) is allowed.",
        )

    used_cnt = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == att_record.employee_id,
            HRLeaveTransaction.calendar_year == att_record.attendance_date.year,
            HRLeaveTransaction.attendance_record_id == att_record.id,
            HRLeaveTransaction.transaction_type == "Used",
        )
        .count()
    )
    rev_cnt = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == att_record.employee_id,
            HRLeaveTransaction.calendar_year == att_record.attendance_date.year,
            HRLeaveTransaction.attendance_record_id == att_record.id,
            HRLeaveTransaction.transaction_type == "Reversal",
        )
        .count()
    )
    if used_cnt > rev_cnt:
        return

    _add_tx_if_absent(
        db,
        employee_id=att_record.employee_id,
        leave_type=ltype,
        calendar_year=att_record.attendance_date.year,
        transaction_type="Used",
        transaction_date=att_record.attendance_date,
        deduction_days=leave_duration,
        attendance_record_id=att_record.id,
        remarks=f"{'Half Day' if leave_duration == 0.5 else 'Full Day'} {ltype} marked for {att_record.attendance_date.strftime('%d-%b-%Y')}",
        created_by=actor,
    )
    updated_acc = recompute_account_from_ledger(db, att_record.employee_id, ltype, att_record.attendance_date.year)
    if updated_acc.closing_balance < 0:
        raise HTTPException(400, "Leave balance cannot become negative.")


def get_employee_leave_popup_info(
    db: Session,
    employee_id: int,
    target_year: int,
    target_month: int,
) -> dict:
    """Return live PL & CCL balances and working-day progress for the attendance marking popup."""
    accounts = sync_employee_leave_year(db, employee_id, target_year)
    pl_acc = accounts["PL"]
    ccl_acc = accounts["CCL"]

    # Current month earned PL
    month_pl_txs = (
        db.query(HRLeaveTransaction)
        .filter(
            HRLeaveTransaction.employee_id == employee_id,
            HRLeaveTransaction.leave_type == "PL",
            HRLeaveTransaction.calendar_year == target_year,
            HRLeaveTransaction.transaction_type == "Credit",
        )
        .all()
    )
    current_month_pl = round_leave(
        sum(
            float(tx.credit_days or 0.0)
            for tx in month_pl_txs
            if tx.transaction_date and tx.transaction_date.month == target_month
        )
    )

    pl_elig_days = float(pl_acc.eligible_days or 0.0)
    pl_earned = float(pl_acc.total_earned or 0.0)
    pl_progress = get_cycle_progress(pl_elig_days, PL_DAYS_PER_CREDIT, PL_MAX_ANNUAL_EARNING, pl_earned)
    pl_next_rem = get_next_credit_remaining(pl_elig_days, PL_DAYS_PER_CREDIT, PL_MAX_ANNUAL_EARNING, pl_earned)

    ccl_elig_days = float(ccl_acc.eligible_days or 0.0)
    ccl_earned = float(ccl_acc.total_earned or 0.0)
    ccl_progress = get_cycle_progress(ccl_elig_days, CCL_DAYS_PER_CREDIT, CCL_MAX_ANNUAL_EARNING, ccl_earned)
    ccl_next_rem = get_next_credit_remaining(ccl_elig_days, CCL_DAYS_PER_CREDIT, CCL_MAX_ANNUAL_EARNING, ccl_earned)

    return {
        "employee_id": employee_id,
        "year": target_year,
        "month": target_month,
        "paid_leave": {
            "opening_balance": round_leave(pl_acc.opening_balance),
            "total_earned": round_leave(pl_earned),
            "total_used": round_leave(pl_acc.total_used),
            "adjustments": round_leave(pl_acc.adjustments),
            "available_balance": round_leave(max(0.0, float(pl_acc.closing_balance or 0.0))),
            "current_month_earned": current_month_pl,
            "eligible_days_completed": round_leave(pl_elig_days),
            "working_days_progress": pl_progress,
            "working_days_target": int(PL_DAYS_PER_CREDIT),
            "working_days_display": f"{format_days(pl_progress)}/{int(PL_DAYS_PER_CREDIT)}",
            "next_credit_remaining_days": pl_next_rem,
            "annual_cap": PL_MAX_ANNUAL_EARNING,
        },
        "casual_leave": {
            "total_earned": round_leave(ccl_earned),
            "total_used": round_leave(ccl_acc.total_used),
            "remaining_balance": round_leave(max(0.0, float(ccl_acc.closing_balance or 0.0))),
            "eligible_days_completed": round_leave(ccl_elig_days),
            "working_days_progress": ccl_progress,
            "working_days_target": int(CCL_DAYS_PER_CREDIT),
            "working_days_display": f"{format_days(ccl_progress)}/{int(CCL_DAYS_PER_CREDIT)}",
            "next_credit_remaining_days": ccl_next_rem,
            "annual_cap": CCL_MAX_ANNUAL_EARNING,
        },
    }
