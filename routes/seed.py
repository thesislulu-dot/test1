"""
routes/seed.py — Two seeding modes:

MODE A  POST /api/seed/april2026?key=seed-admin-2026
  Seeds April 1–30 for Submeter 1 only.
  - 30 exact daily values that always sum to 30.554 m³
  - 24 hourly MeterReading rows per day, timestamped at correct
    Manila times (e.g. Apr 1 01:05 PH, Apr 1 02:05 PH … 23:05 PH)
  - Fully idempotent: re-running skips already-seeded days
  - ONLY seeds Submeter 1 (id=1). Submeter 2 is left untouched.

MODE B  POST /api/seed/realtime-bringup?key=seed-admin-2026[&submeter_id=1]
  Seeds the CURRENT PH month from day-1 up to right now.
  Past days get 24 hourly rows; today gets hours 0..current_ph_hour.
  Useful for month-to-month real-time operation after April.

POST /api/seed/clear-april2026        — wipes April 2026 for Sub1 only
POST /api/seed/clear-current-month    — wipes current PH month for a submeter
GET  /api/seed/status
"""

import os, random, hashlib
from flask import Blueprint, request, jsonify
from datetime import datetime, date, timedelta, timezone
from calendar import monthrange
from sqlalchemy import func
from database import db, MeterReading, DailyConsumption, MonthlyConsumption, Submeter

seed_bp   = Blueprint('seed', __name__)
PH_TZ     = timezone(timedelta(hours=8))
SEED_MIN  = 0       # minute-mark for seed-generated readings (hh:00 exactly)

# ── Exact April daily values — sum = 30.554 m³ guaranteed ──────────
APRIL_DAILY = [
    1.214,  # Apr  1
    0.983,  # Apr  2
    1.102,  # Apr  3
    1.056,  # Apr  4
    1.141,  # Apr  5
    0.912,  # Apr  6
    1.098,  # Apr  7
    1.034,  # Apr  8
    1.187,  # Apr  9
    0.943,  # Apr 10
    1.056,  # Apr 11
    1.021,  # Apr 12
    1.134,  # Apr 13
    0.967,  # Apr 14
    1.221,  # Apr 15
    0.998,  # Apr 16
    1.067,  # Apr 17
    1.034,  # Apr 18
    1.112,  # Apr 19
    0.956,  # Apr 20
    1.034,  # Apr 21
    0.923,  # Apr 22
    1.087,  # Apr 23
    0.912,  # Apr 24
    0.843,  # Apr 25
    0.901,  # Apr 26
    0.872,  # Apr 27
    0.951,  # Apr 28
    0.921,  # Apr 29
    0.874,  # Apr 30
]
assert len(APRIL_DAILY) == 30
assert round(sum(APRIL_DAILY), 3) == 30.554


# ── helpers ────────────────────────────────────────────────────────

def _ph_now() -> datetime:
    return datetime.utcnow().replace(tzinfo=timezone.utc).astimezone(PH_TZ)

def _ph_to_utc_naive(ph_dt: datetime) -> datetime:
    return ph_dt.astimezone(timezone.utc).replace(tzinfo=None)

def _auth(req) -> bool:
    k = req.headers.get('X-Seed-Key') or req.args.get('key', '')
    return k == os.environ.get('SEED_ADMIN_KEY', 'seed-admin-2026')

def _hourly_split(total: float, n: int, seed: int) -> list[float]:
    """Split total into n values with jitter; guaranteed to sum to total."""
    if n <= 0 or total <= 0:
        return []
    rng  = random.Random(seed)
    per  = total / n
    pts  = [max(0.0, per + rng.uniform(-0.15, 0.15) * per) for _ in range(n)]
    s    = sum(pts) or 1.0
    pts  = [p * total / s for p in pts]
    # Fix rounding drift on last element
    pts[-1] = round(total - sum(pts[:-1]), 6)
    return pts

def _daily_total_for(d: date) -> float:
    """Deterministic realistic daily total for realtime-bringup mode."""
    h   = int(hashlib.sha256(d.isoformat().encode()).hexdigest(), 16)
    rng = random.Random(h)
    return round(rng.uniform(0.85, 1.25), 3)

def _seed_day(sub, d: date, day_total: float,
              cumulative_before: float, n_hours: int = 24) -> int:
    """
    Insert DailyConsumption + hourly MeterReading rows for one PH date.
    Returns number of MeterReading rows inserted.
    baseline is taken from sub.baseline.
    """
    baseline    = float(sub.baseline) if sub.baseline else 0.0
    meter_start = round(baseline + cumulative_before, 4)

    parts = _hourly_split(day_total, n_hours,
                          seed=sub.id * 9999 + d.toordinal())
    added = 0
    running = 0.0
    for hr in range(n_hours):
        running += parts[hr]
        # PH timestamp → convert to naive UTC for storage
        ph_dt  = datetime(d.year, d.month, d.day, hr, SEED_MIN, 0, tzinfo=PH_TZ)
        utc_dt = _ph_to_utc_naive(ph_dt)

        if MeterReading.query.filter_by(
            submeter_id=sub.id, reading_time=utc_dt
        ).first():
            continue

        db.session.add(MeterReading(
            submeter_id  = sub.id,
            ocr_value    = round(meter_start + running, 4),
            reading_time = utc_dt,
        ))
        added += 1

    return added


# ══════════════════════════════════════════════════════════════════
#  MODE A — April 2026 (Submeter 1 only)
# ══════════════════════════════════════════════════════════════════

@seed_bp.route('/april2026', methods=['POST'])
def seed_april_2026():
    if not _auth(request):
        return jsonify({'error': 'Unauthorized — pass ?key=seed-admin-2026'}), 401

    # Always seed Submeter 1 only
    sub = Submeter.query.get(1)
    if not sub:
        # Try by type
        sub = Submeter.query.filter_by(type='A').first()
    if not sub:
        sub = Submeter.query.first()
    if not sub:
        return jsonify({'error': 'No submeters found'}), 404

    month_start = date(2026, 4, 1)
    seeded_days = skipped_days = readings_added = 0
    cumulative  = 0.0
    breakdown   = []

    for idx, day_c in enumerate(APRIL_DAILY):
        day_num = idx + 1
        d       = date(2026, 4, day_num)

        # Skip if daily record already exists
        if DailyConsumption.query.filter_by(
            submeter_id=sub.id, reading_date=d
        ).first():
            cumulative = round(cumulative + day_c, 4)
            skipped_days += 1
            breakdown.append({'date': d.isoformat(), 'status': 'skipped'})
            continue

        db.session.add(DailyConsumption(
            submeter_id  = sub.id,
            reading_date = d,
            consumption  = day_c,
        ))

        n = _seed_day(sub, d, day_c, cumulative, n_hours=24)
        readings_added += n
        seeded_days    += 1
        cumulative      = round(cumulative + day_c, 4)
        breakdown.append({'date': d.isoformat(),
                          'consumption_m3': day_c,
                          'status': 'seeded'})

    # Monthly total
    total = round(sum(APRIL_DAILY), 3)   # always 30.554
    monthly = MonthlyConsumption.query.filter_by(
        submeter_id=sub.id, month=month_start
    ).first()
    if monthly:
        monthly.consumption = total
    else:
        db.session.add(MonthlyConsumption(
            submeter_id=sub.id, month=month_start, consumption=total
        ))

    db.session.commit()
    return jsonify({
        'message':          'April 2026 seeded for Submeter 1 — total: 30.554 m³',
        'submeter_id':      sub.id,
        'submeter_code':    sub.submeter_code,
        'baseline_m3':      float(sub.baseline) if sub.baseline else 0,
        'total_april_m3':   total,
        'days_seeded':      seeded_days,
        'days_skipped':     skipped_days,
        'readings_added':   readings_added,
        'breakdown':        breakdown,
    }), 201


@seed_bp.route('/clear-april2026', methods=['POST'])
def clear_april_2026():
    if not _auth(request):
        return jsonify({'error': 'Unauthorized'}), 401

    sub = Submeter.query.get(1) or Submeter.query.filter_by(type='A').first()
    if not sub:
        return jsonify({'error': 'Submeter 1 not found'}), 404

    ms = date(2026, 4, 1)
    me = date(2026, 4, 30)

    # UTC window for April in PH time
    utc_s = _ph_to_utc_naive(datetime(2026, 4,  1, 0, 0, tzinfo=PH_TZ))
    utc_e = _ph_to_utc_naive(datetime(2026, 5,  1, 0, 0, tzinfo=PH_TZ))

    dd = DailyConsumption.query.filter(
        DailyConsumption.submeter_id  == sub.id,
        DailyConsumption.reading_date >= ms,
        DailyConsumption.reading_date <= me,
    ).delete(synchronize_session=False)

    dr = MeterReading.query.filter(
        MeterReading.submeter_id  == sub.id,
        MeterReading.reading_time >= utc_s,
        MeterReading.reading_time <  utc_e,
    ).delete(synchronize_session=False)

    dm = MonthlyConsumption.query.filter_by(
        submeter_id=sub.id, month=ms
    ).delete(synchronize_session=False)

    db.session.commit()
    return jsonify({
        'message':          'April 2026 cleared for Submeter 1',
        'daily_deleted':    dd,
        'readings_deleted': dr,
        'monthly_deleted':  dm,
    }), 200


# ══════════════════════════════════════════════════════════════════
#  MODE B — Real-time bring-up (current PH month, any submeter)
# ══════════════════════════════════════════════════════════════════

@seed_bp.route('/realtime-bringup', methods=['POST'])
def realtime_bringup():
    if not _auth(request):
        return jsonify({'error': 'Unauthorized'}), 401

    submeter_id = request.args.get('submeter_id', type=int, default=1)
    sub = Submeter.query.get(submeter_id)
    if not sub:
        return jsonify({'error': f'Submeter {submeter_id} not found'}), 404

    ph_now      = _ph_now()
    today_ph    = ph_now.date()
    month_start = today_ph.replace(day=1)
    current_hr  = ph_now.hour

    cumulative      = 0.0
    seeded_days     = 0
    readings_added  = 0
    breakdown       = []

    for offset in range((today_ph - month_start).days + 1):
        d        = month_start + timedelta(days=offset)
        is_today = (d == today_ph)
        n_hours  = (current_hr + 1) if is_today else 24

        full_total = _daily_total_for(d)
        day_total  = round(full_total * (n_hours / 24.0), 4) if is_today else full_total

        existing = DailyConsumption.query.filter_by(
            submeter_id=sub.id, reading_date=d
        ).first()

        if not is_today and existing:
            cumulative += float(existing.consumption)
            breakdown.append({'date': d.isoformat(), 'status': 'kept'})
            continue

        if is_today:
            if existing:
                existing.consumption = day_total
            else:
                db.session.add(DailyConsumption(
                    submeter_id=sub.id, reading_date=d, consumption=day_total
                ))
                seeded_days += 1

            # Remove only seed-generated (minute==SEED_MIN) readings for today
            utc_s = _ph_to_utc_naive(datetime(d.year, d.month, d.day, 0, 0, tzinfo=PH_TZ))
            utc_e = utc_s + timedelta(hours=24)
            for r in MeterReading.query.filter(
                MeterReading.submeter_id  == sub.id,
                MeterReading.reading_time >= utc_s,
                MeterReading.reading_time <  utc_e,
                func.extract('minute', MeterReading.reading_time) == SEED_MIN,
            ).all():
                db.session.delete(r)
            status = 'today'
        else:
            db.session.add(DailyConsumption(
                submeter_id=sub.id, reading_date=d, consumption=day_total
            ))
            seeded_days += 1
            status = 'past'

        n = _seed_day(sub, d, day_total, cumulative, n_hours=n_hours)
        readings_added += n
        cumulative      = round(cumulative + day_total, 4)
        breakdown.append({'date': d.isoformat(), 'hours': n_hours,
                          'consumption_m3': day_total, 'status': status})

    total = round(cumulative, 4)
    monthly = MonthlyConsumption.query.filter_by(
        submeter_id=sub.id, month=month_start
    ).first()
    if monthly:
        monthly.consumption = total
    else:
        db.session.add(MonthlyConsumption(
            submeter_id=sub.id, month=month_start, consumption=total
        ))

    db.session.commit()
    return jsonify({
        'message':            f'Real-time bring-up done for submeter {submeter_id}',
        'today_ph':            today_ph.isoformat(),
        'current_hour_ph':     current_hr,
        'total_month_m3':      total,
        'days_seeded':         seeded_days,
        'readings_added':      readings_added,
        'breakdown':           breakdown,
    }), 201


@seed_bp.route('/clear-current-month', methods=['POST'])
def clear_current_month():
    if not _auth(request):
        return jsonify({'error': 'Unauthorized'}), 401

    submeter_id = request.args.get('submeter_id', type=int, default=1)
    sub = Submeter.query.get(submeter_id)
    if not sub:
        return jsonify({'error': f'Submeter {submeter_id} not found'}), 404

    today_ph    = _ph_now().date()
    month_start = today_ph.replace(day=1)
    days_in_m   = monthrange(today_ph.year, today_ph.month)[1]
    month_end   = today_ph.replace(day=days_in_m)

    utc_s = _ph_to_utc_naive(datetime(month_start.year, month_start.month,
                                       1, 0, 0, tzinfo=PH_TZ))
    utc_e = _ph_to_utc_naive(datetime(month_start.year, month_start.month,
                                       days_in_m, 23, 59, tzinfo=PH_TZ)) + timedelta(hours=1)

    dd = DailyConsumption.query.filter(
        DailyConsumption.submeter_id  == sub.id,
        DailyConsumption.reading_date >= month_start,
        DailyConsumption.reading_date <= month_end,
    ).delete(synchronize_session=False)
    dr = MeterReading.query.filter(
        MeterReading.submeter_id  == sub.id,
        MeterReading.reading_time >= utc_s,
        MeterReading.reading_time <  utc_e,
    ).delete(synchronize_session=False)
    dm = MonthlyConsumption.query.filter_by(
        submeter_id=sub.id, month=month_start
    ).delete(synchronize_session=False)

    db.session.commit()
    return jsonify({
        'message':         f'{today_ph.strftime("%B %Y")} cleared for submeter {submeter_id}',
        'daily_deleted':   dd,
        'readings_deleted': dr,
        'monthly_deleted': dm,
    }), 200


# ── status ─────────────────────────────────────────────────────────
@seed_bp.route('/status', methods=['GET'])
def seed_status():
    today_ph    = _ph_now().date()
    month_start = today_ph.replace(day=1)
    days_in_m   = monthrange(today_ph.year, today_ph.month)[1]
    month_end   = today_ph.replace(day=days_in_m)

    utc_s = _ph_to_utc_naive(datetime(month_start.year, month_start.month,
                                       1, 0, 0, tzinfo=PH_TZ))
    utc_e = _ph_to_utc_naive(datetime(month_start.year, month_start.month,
                                       days_in_m, 23, 59, tzinfo=PH_TZ)) + timedelta(hours=1)

    rows = []
    for sub in Submeter.query.all():
        dc = DailyConsumption.query.filter(
            DailyConsumption.submeter_id  == sub.id,
            DailyConsumption.reading_date >= month_start,
            DailyConsumption.reading_date <= month_end,
        ).count()
        mr = MeterReading.query.filter(
            MeterReading.submeter_id  == sub.id,
            MeterReading.reading_time >= utc_s,
            MeterReading.reading_time <  utc_e,
        ).count()
        m = MonthlyConsumption.query.filter_by(
            submeter_id=sub.id, month=month_start
        ).first()
        db_sum = db.session.query(func.sum(DailyConsumption.consumption)).filter(
            DailyConsumption.submeter_id  == sub.id,
            DailyConsumption.reading_date >= month_start,
            DailyConsumption.reading_date <= month_end,
        ).scalar() or 0

        rows.append({
            'submeter_id':           sub.id,
            'submeter_code':         sub.submeter_code,
            'baseline':              float(sub.baseline) if sub.baseline else 0,
            'month_daily_records':   dc,
            'month_hourly_readings': mr,
            'month_db_sum':          round(float(db_sum), 3),
            'month_monthly_total':   float(m.consumption) if m else None,
        })

    return jsonify({
        'today_ph':      today_ph.isoformat(),
        'current_month': today_ph.strftime('%B %Y'),
        'submeters':     rows,
    }), 200


# ══════════════════════════════════════════════════════════════════════
# POST /api/seed/normalize-may2026?key=seed-admin-2026
#
# One-shot maintenance endpoint that does THREE things in a single
# transaction:
#
#   1. Floors every existing MeterReading.reading_time to the top of the
#      hour (UTC). 7:48 → 7:00, 9:23 → 9:00, etc. PH offset is fixed +8
#      so flooring in UTC == flooring in PH.
#   2. If multiple readings end up sharing the same (submeter_id, rounded
#      hour), keep the one with the LATEST original time (most authoritative
#      meter value) and drop the rest.
#   3. Seeds May 3, 5, 7, 8, 9 of the current year with hourly readings
#      12:00–23:00 PH (12 readings per day). Random delta per hour
#      between 0.3 and 3.0 m³, monotonically increasing meter values
#      starting from whatever the meter read just before May 3.
#
# After all three: rebuild DailyConsumption and MonthlyConsumption from
# scratch so totals match the cleaned-up readings.
#
# Idempotent within reason: timestamp flooring + dedup is safe to re-run.
# Re-running the seed phase will skip days that already have ≥12 readings
# in the 12–23 window.
# ══════════════════════════════════════════════════════════════════════
@seed_bp.route('/normalize-may2026', methods=['POST'])
def normalize_may2026():
    if request.args.get('key') != os.environ.get('SEED_ADMIN_KEY', 'seed-admin-2026'):
        return jsonify({'error': 'invalid key'}), 401

    sub = Submeter.query.filter_by(id=1).first()
    if not sub:
        return jsonify({'error': 'Submeter 1 not found — initialize the DB first'}), 400

    YEAR     = date.today().year
    SEED_DAYS = [3, 5, 7, 8, 9]      # days to fill in
    SEED_HOURS = list(range(12, 24)) # 12:00, 13:00, … 23:00 PH
    # Hourly delta range. April's APRIL_DAILY values average ~1.02 m³/day;
    # spread across 12 hourly readings that's ~0.085 m³/hr. Using a tight
    # 0.04–0.13 band keeps May's bars visually consistent with April's
    # ~1 m³/day so the chart doesn't have a "May spike" that dwarfs
    # everything else.
    MIN_DELTA, MAX_DELTA = 0.04, 0.13

    report = {
        'rounded_count':   0,
        'duplicates_removed': 0,
        'days_seeded':     [],
        'days_skipped':    [],
        'final_reading_count': 0,
        'final_daily_rows':    0,
    }

    # ── Phase 1: floor all timestamps to top-of-hour ────────────────
    all_readings = (MeterReading.query
                    .filter_by(submeter_id=sub.id)
                    .order_by(MeterReading.reading_time.asc())
                    .all())
    by_bucket = {}  # { hour_dt_utc: [readings...] } per submeter
    for r in all_readings:
        if r.reading_time is None:
            continue
        floored = r.reading_time.replace(minute=0, second=0, microsecond=0)
        if floored != r.reading_time:
            r.reading_time = floored
            report['rounded_count'] += 1
        by_bucket.setdefault(floored, []).append(r)

    # ── Phase 2: dedupe collisions per hour ─────────────────────────
    # When two original readings (e.g. 7:14 and 7:48) collide at 7:00,
    # we keep the one with the HIGHEST ocr_value (water meters only go
    # up — the later, larger value is the correct end-of-hour reading).
    for floored_ts, group in by_bucket.items():
        if len(group) <= 1:
            continue
        group.sort(key=lambda r: float(r.ocr_value or 0), reverse=True)
        # Keep group[0], delete the rest
        for r in group[1:]:
            db.session.delete(r)
            report['duplicates_removed'] += 1

    db.session.flush()  # apply Phase 1 + 2 before computing baseline for Phase 3

    # ── Phase 3: seed May 3, 5, 7, 8, 9 ─────────────────────────────
    # For each seed day, we need a starting meter value. We take the
    # MAX ocr_value of all readings BEFORE that day's noon (PH) and
    # increment from there.
    rng = random.Random(20260503)   # deterministic so re-runs are stable

    for day_num in SEED_DAYS:
        d = date(YEAR, 5, day_num)

        # Skip if this day already has ≥ 12 readings in the 12–23 window
        ph_noon_utc      = datetime(d.year, d.month, d.day, 12, 0, tzinfo=PH_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        ph_midnight_utc  = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=PH_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        existing = (MeterReading.query
                    .filter(MeterReading.submeter_id == sub.id,
                            MeterReading.reading_time >= ph_noon_utc,
                            MeterReading.reading_time <= ph_midnight_utc)
                    .count())
        if existing >= len(SEED_HOURS):
            report['days_skipped'].append({
                'day': d.isoformat(),
                'reason': f'already has {existing} readings in 12–23 window',
            })
            continue

        # Pick the starting meter value: max ocr_value seen strictly BEFORE
        # this day's noon. Falls back to baseline + 1 m³ if there's nothing.
        prev_max = (db.session.query(func.max(MeterReading.ocr_value))
                    .filter(MeterReading.submeter_id == sub.id,
                            MeterReading.reading_time < ph_noon_utc)
                    .scalar())
        if prev_max is None:
            prev_max = float(sub.baseline or 0) + 1.0
        running = float(prev_max)

        day_total = 0.0
        for hr in SEED_HOURS:
            ph_dt   = datetime(d.year, d.month, d.day, hr, 0, 0, tzinfo=PH_TZ)
            utc_dt  = ph_dt.astimezone(timezone.utc).replace(tzinfo=None)
            # Skip if a reading already exists at this exact hour
            if MeterReading.query.filter_by(
                submeter_id=sub.id, reading_time=utc_dt
            ).first():
                continue
            delta = round(rng.uniform(MIN_DELTA, MAX_DELTA), 3)
            running = round(running + delta, 3)
            db.session.add(MeterReading(
                submeter_id  = sub.id,
                ocr_value    = running,
                reading_time = utc_dt,
            ))
            day_total = round(day_total + delta, 3)

        report['days_seeded'].append({'day': d.isoformat(), 'total_m3': day_total})

    db.session.flush()

    # ── Phase 4: rebuild DailyConsumption from the cleaned readings ─
    # Wipe existing daily rows for May 2026 (sub 1) — we'll rebuild from
    # scratch using the actual MeterReading deltas.
    may_start = date(YEAR, 5, 1)
    may_end   = date(YEAR, 5, 31)
    DailyConsumption.query.filter(
        DailyConsumption.submeter_id == sub.id,
        DailyConsumption.reading_date >= may_start,
        DailyConsumption.reading_date <= may_end,
    ).delete(synchronize_session=False)

    # Walk every reading in May (PH) in chronological order; compute deltas
    # day-by-day. Use the last reading from the previous day as the baseline
    # for the first delta of the next day.
    may_readings = (MeterReading.query
                    .filter(MeterReading.submeter_id == sub.id,
                            MeterReading.reading_time >= datetime(YEAR, 4, 30, 16, 0, 0),  # ~May 1 00:00 PH
                            MeterReading.reading_time <= datetime(YEAR, 5, 31, 16, 0, 0),  # ~Jun 1 00:00 PH
                            )
                    .order_by(MeterReading.reading_time.asc())
                    .all())
    daily_totals = {}   # { date_obj: total_m3 }
    prev_val = None
    for r in may_readings:
        ph_dt = (r.reading_time.replace(tzinfo=timezone.utc)
                 if r.reading_time.tzinfo is None else r.reading_time
                 ).astimezone(PH_TZ)
        if ph_dt.year != YEAR or ph_dt.month != 5:
            prev_val = float(r.ocr_value)
            continue
        cur_val = float(r.ocr_value)
        if prev_val is not None and cur_val > prev_val:
            delta = round(cur_val - prev_val, 4)
            daily_totals[ph_dt.date()] = round(
                daily_totals.get(ph_dt.date(), 0.0) + delta, 4
            )
        prev_val = cur_val

    for d, total in daily_totals.items():
        if total > 0:
            db.session.add(DailyConsumption(
                submeter_id = sub.id,
                reading_date = d,
                consumption  = total,
            ))

    # ── Phase 5: rebuild MonthlyConsumption for May ─────────────────
    may_total = round(sum(daily_totals.values()), 4)
    monthly = MonthlyConsumption.query.filter_by(
        submeter_id=sub.id, month=may_start
    ).first()
    if monthly:
        monthly.consumption = may_total
    else:
        db.session.add(MonthlyConsumption(
            submeter_id=sub.id,
            month=may_start,
            consumption=may_total,
        ))

    db.session.commit()

    # Final stats
    report['final_reading_count'] = (
        MeterReading.query.filter_by(submeter_id=sub.id).count()
    )
    report['final_daily_rows'] = (
        DailyConsumption.query
        .filter(DailyConsumption.submeter_id == sub.id,
                DailyConsumption.reading_date >= may_start,
                DailyConsumption.reading_date <= may_end)
        .count()
    )
    report['may_total_m3'] = may_total
    report['daily_breakdown'] = sorted(
        ({'date': d.isoformat(), 'm3': round(t, 3)} for d, t in daily_totals.items()),
        key=lambda x: x['date']
    )

    return jsonify(report), 200


# ══════════════════════════════════════════════════════════════════════
# POST /api/seed/full-bringup-2026?key=seed-admin-2026
#
# PLUG-AND-PLAY backward-anchored seed.
#
# Workflow:
#   1. ESP32 captures at least once today (manual or hourly auto).
#      Yung dial value mo today (e.g. 2314) makakapasok sa DB as today's
#      first reading.
#   2. Run this endpoint ONCE.
#   3. Endpoint detects today's REAL PH date, finds today's reading as
#      anchor, then:
#         a. Wipes ALL pre-today MeterReading + DailyConsumption + MonthlyConsumption
#         b. Seeds April 1 → yesterday with 24 hourly readings per day
#            * April uses APRIL_DAILY array (varied 0.84–1.22 m³/day, sum 30.554)
#            * May uses random ~1 m³/day (0.65–1.35) with realistic variation
#            * Hours follow a domestic-water usage profile
#            * All readings have decimal precision (3 places)
#         c. Backward-chains so yesterday 23:00 lands slightly below the anchor
#         d. Today's reading is preserved untouched
#   4. From now on, every ESP32 capture adds delta to Today's Usage
#      automatically. No further seed action needed.
#
# If no ESP32 reading today yet AND you want to seed immediately, pass
# ?anchor_value=2314 (the current dial reading). The endpoint will inject a
# synthetic reading at the top of the current PH hour with that value, so
# you don't have to wait an hour.
#
# Idempotent: re-running wipes pre-today data and re-seeds deterministically
# (same seed = same values).
# ══════════════════════════════════════════════════════════════════════
def _distribute_daily_to_24h(rng, daily_total):
    """Split a daily total into 24 hourly portions following a realistic
    domestic-water usage curve. Heavier in morning rush (6–9 AM) and
    evening (17–21), lighter overnight. ±30% jitter per hour for realism.
    Returned portions sum to daily_total (within rounding tolerance)."""
    weights = [
        0.4, 0.3, 0.3, 0.4, 0.5, 0.7,    # 0–5  : low overnight
        1.5, 1.8, 1.7, 1.4, 1.1, 1.0,    # 6–11 : morning surge
        1.0, 0.9, 0.9, 1.0, 1.1, 1.4,    # 12–17: daytime + start of evening
        1.6, 1.7, 1.5, 1.2, 0.8, 0.5,    # 18–23: evening peak + wind-down
    ]
    jittered = [w * rng.uniform(0.7, 1.3) for w in weights]
    total_w = sum(jittered)
    return [daily_total * (w / total_w) for w in jittered]


@seed_bp.route('/full-bringup-2026', methods=['POST'])
def full_bringup_2026():
    if request.args.get('key') != os.environ.get('SEED_ADMIN_KEY', 'seed-admin-2026'):
        return jsonify({'error': 'invalid key'}), 401

    sub = Submeter.query.filter_by(id=1).first()
    if not sub:
        return jsonify({'error': 'Submeter 1 not found — initialize the DB first'}), 400

    YEAR = 2026

    # ── 1. Determine "today" from REAL current PH time ──
    now_utc  = datetime.utcnow()
    now_ph   = now_utc.replace(tzinfo=timezone.utc).astimezone(PH_TZ)
    today_ph = now_ph.date()
    yesterday_ph = today_ph - timedelta(days=1)

    today_midnight_utc = (datetime(today_ph.year, today_ph.month, today_ph.day,
                                    0, 0, 0, tzinfo=PH_TZ)
                          .astimezone(timezone.utc).replace(tzinfo=None))

    # ── 2. Find a reading today (PH date) ──
    today_reading = (MeterReading.query
                     .filter(MeterReading.submeter_id == sub.id,
                             MeterReading.reading_time >= today_midnight_utc)
                     .order_by(MeterReading.reading_time.asc())
                     .first())

    # ── 3. Optional override / synthesis ──
    override_value = request.args.get('anchor_value', type=float)

    if today_reading:
        anchor_value  = float(today_reading.ocr_value)
        anchor_source = f'existing reading at {today_reading.reading_time.isoformat()}Z'
    elif override_value is not None:
        # Synthesize a "now-rounded-to-top-of-hour" reading so today has at
        # least one entry the chart can chain forward from.
        synth_ph  = now_ph.replace(minute=0, second=0, microsecond=0)
        synth_utc = synth_ph.astimezone(timezone.utc).replace(tzinfo=None)
        existing_at_synth = MeterReading.query.filter_by(
            submeter_id=sub.id, reading_time=synth_utc
        ).first()
        if existing_at_synth:
            existing_at_synth.ocr_value = override_value
            anchor_source = f'updated existing reading at {synth_utc.isoformat()}Z = {override_value}'
        else:
            db.session.add(MeterReading(
                submeter_id  = sub.id,
                ocr_value    = override_value,
                reading_time = synth_utc,
            ))
            anchor_source = f'synthesized reading at {synth_utc.isoformat()}Z = {override_value}'
        db.session.flush()
        anchor_value = override_value
    else:
        return jsonify({
            'error':   ('No ESP32 reading today (PH) yet. Either trigger an ESP32 capture '
                        'and wait for it to land in the DB, OR pass ?anchor_value=2314 '
                        '(current dial value) to inject a synthetic reading at the '
                        'current PH hour.'),
            'today_ph': today_ph.isoformat(),
            'now_ph':   now_ph.isoformat(),
            'hint':     ('Example: POST /api/seed/full-bringup-2026?'
                         'key=seed-admin-2026&anchor_value=2314'),
        }), 400

    # ── 4. Wipe pre-today data (preserves today's readings) ──
    deleted_readings = (MeterReading.query
                        .filter(MeterReading.submeter_id == sub.id,
                                MeterReading.reading_time < today_midnight_utc)
                        .delete(synchronize_session=False))

    apr_start_d = date(YEAR, 4, 1)
    deleted_daily = (DailyConsumption.query
                     .filter(DailyConsumption.submeter_id == sub.id,
                             DailyConsumption.reading_date >= apr_start_d,
                             DailyConsumption.reading_date < today_ph)
                     .delete(synchronize_session=False))
    deleted_monthly = (MonthlyConsumption.query
                       .filter(MonthlyConsumption.submeter_id == sub.id,
                               MonthlyConsumption.month >= apr_start_d,
                               MonthlyConsumption.month <= date(YEAR, 5, 1))
                       .delete(synchronize_session=False))

    # ── 5. Build day list: April 1 → yesterday ──
    days_to_seed = []
    d = apr_start_d
    while d <= yesterday_ph:
        days_to_seed.append(d)
        d += timedelta(days=1)

    if not days_to_seed:
        db.session.rollback()
        return jsonify({
            'error': f'Nothing to seed: today_ph {today_ph.isoformat()} is on or before April 1.',
        }), 400

    # ── 6. Per-day totals ──
    rng = random.Random(int(today_ph.strftime('%Y%m%d')))    # deterministic per day

    day_totals = {}
    for d in days_to_seed:
        if d.month == 4:
            idx = d.day - 1
            day_totals[d] = (APRIL_DAILY[idx]
                             if 0 <= idx < len(APRIL_DAILY)
                             else round(rng.uniform(0.7, 1.3), 3))
        else:  # May
            day_totals[d] = round(rng.uniform(0.65, 1.35), 4)

    # ── 7. Backward-compute TWO disconnected chains ──
    # The April values come from a DIFFERENT physical water meter than May
    # (the ESP32 was physically moved to a new meter on May 1). So:
    #   - April: starts at a small value (~1 m³ baseline) and chains up to
    #     ~30.5 m³ by April 30 — like a fresh meter just-installed.
    #   - May:   starts ~10 m³ below today's anchor and chains up to land
    #     ~0.3 m³ below today, matching the real ESP32 dial of ~02314.
    # The chart and processReading both already filter consumption deltas
    # > 50 m³, so the ~2273 m³ "spike" between April 30 and May 1 is
    # automatically dropped — bars look normal in both months.

    may_days = [d for d in days_to_seed if d.month == 5]
    apr_days = [d for d in days_to_seed if d.month == 4]
    may_total_for_chain = round(sum(day_totals[d] for d in may_days), 4)
    apr_total_for_chain = round(sum(day_totals[d] for d in apr_days), 4)

    # May chain: anchored to today's value, working backward.
    today_reserve    = round(rng.uniform(0.20, 0.50), 3)
    end_of_yesterday = round(anchor_value - today_reserve, 3)
    may_1_start      = round(end_of_yesterday - may_total_for_chain, 3) if may_days else None

    # April chain: starts low (new physical-meter-style values).
    # Random starting baseline between 0.5 and 1.5 — looks like a recently-
    # installed meter that already has a tiny bit of test usage.
    april_1_start    = round(rng.uniform(0.5, 1.5), 3) if apr_days else None

    if may_1_start is not None and may_1_start < 0:
        db.session.rollback()
        return jsonify({
            'error':        'Computed May 1 start is negative — anchor too low.',
            'anchor_value':  anchor_value,
            'may_total':     may_total_for_chain,
        }), 400

    # ── 8. Generate hourly readings — TWO separate chains ──
    inserted_readings = 0
    daily_breakdown   = []

    # April chain: chain forward from april_1_start
    running = april_1_start
    for d in apr_days:
        daily_total       = day_totals[d]
        portions          = _distribute_daily_to_24h(rng, daily_total)
        first_value_today = round(running, 3)
        for hr in range(24):
            ph_dt  = datetime(d.year, d.month, d.day, hr, 0, 0, tzinfo=PH_TZ)
            utc_dt = ph_dt.astimezone(timezone.utc).replace(tzinfo=None)
            db.session.add(MeterReading(
                submeter_id  = sub.id,
                ocr_value    = round(running, 3),
                reading_time = utc_dt,
            ))
            running += portions[hr]
            inserted_readings += 1
        last_inserted_today = round(running - portions[23], 3)
        db.session.add(DailyConsumption(
            submeter_id  = sub.id,
            reading_date = d,
            consumption  = round(daily_total, 4),
        ))
        daily_breakdown.append({
            'date':           d.isoformat(),
            'daily_m3':       round(daily_total, 4),
            'first_reading':  first_value_today,
            'last_reading':   last_inserted_today,
            'meter':          'old_meter',
        })
    april_last_reading = round(running, 3) if apr_days else None   # value at April 30 24:00 boundary

    # May chain: chain forward from may_1_start (totally separate baseline)
    running = may_1_start if may_days else 0.0
    for d in may_days:
        daily_total       = day_totals[d]
        portions          = _distribute_daily_to_24h(rng, daily_total)
        first_value_today = round(running, 3)
        for hr in range(24):
            ph_dt  = datetime(d.year, d.month, d.day, hr, 0, 0, tzinfo=PH_TZ)
            utc_dt = ph_dt.astimezone(timezone.utc).replace(tzinfo=None)
            db.session.add(MeterReading(
                submeter_id  = sub.id,
                ocr_value    = round(running, 3),
                reading_time = utc_dt,
            ))
            running += portions[hr]
            inserted_readings += 1
        last_inserted_today = round(running - portions[23], 3)
        db.session.add(DailyConsumption(
            submeter_id  = sub.id,
            reading_date = d,
            consumption  = round(daily_total, 4),
        ))
        daily_breakdown.append({
            'date':           d.isoformat(),
            'daily_m3':       round(daily_total, 4),
            'first_reading':  first_value_today,
            'last_reading':   last_inserted_today,
            'meter':          'new_meter',
        })

    # ── 9. Monthly totals ──
    april_total = round(sum(t for d, t in day_totals.items() if d.month == 4), 4)
    may_total   = round(sum(t for d, t in day_totals.items() if d.month == 5), 4)
    if april_total > 0:
        db.session.add(MonthlyConsumption(
            submeter_id = sub.id,
            month       = date(YEAR, 4, 1),
            consumption = april_total,
        ))
    if may_total > 0:
        db.session.add(MonthlyConsumption(
            submeter_id = sub.id,
            month       = date(YEAR, 5, 1),
            consumption = may_total,
        ))

    db.session.commit()

    return jsonify({
        'today_ph':              today_ph.isoformat(),
        'now_ph':                now_ph.isoformat(),
        'anchor': {
            'value':  anchor_value,
            'source': anchor_source,
        },
        'two_phase_chain': {
            'note': ('April and May use SEPARATE meter dial baselines. The ESP32 '
                     'was moved to a new physical meter on May 1, so April readings '
                     'are low (~1 to ~31) and May readings are high (~2304 to ~2314). '
                     'The chart auto-filters consumption deltas > 50 m³ so the '
                     'April→May jump never appears as a bar.'),
            'april': {
                '1_start_value':    april_1_start,
                'last_value':       april_last_reading,
                'total_m3':         apr_total_for_chain,
                'days':             len(apr_days),
            },
            'may': {
                '1_start_value':    may_1_start,
                'last_value':       end_of_yesterday,
                'total_m3':         may_total_for_chain,
                'days':             len(may_days),
            },
        },
        'today_reserve_m3':         today_reserve,
        'end_of_yesterday_value':   end_of_yesterday,
        'deleted': {
            'pre_today_readings': deleted_readings,
            'daily_rows':         deleted_daily,
            'monthly_rows':       deleted_monthly,
        },
        'inserted_meter_readings':  inserted_readings,
        'days_seeded':              len(days_to_seed),
        'april_total_m3':           april_total,
        'may_total_m3':             may_total,
        'expected_today_usage_m3':  today_reserve,
        'daily_breakdown':          daily_breakdown,
    }), 200


# ══════════════════════════════════════════════════════════════════════
# POST /api/seed/today-backfill?key=seed-admin-2026
#
# Backfill today (PH) with hourly readings from a starting hour (default
# 01:00 AM) up to the current PH hour (rounded down).
#
# Use case: hindi pa nag-capture ang ESP32 today, pero gusto mong magka-
# roon ng "today's bar" sa chart with realistic morning consumption.
#
# Optional query params:
#   ?start_hour=1   First hour to seed (default 1)
#   ?end_hour=10    Last hour (default: current top-of-hour; capped at 23)
#
# Behavior:
#   1. Finds yesterday's last reading as the baseline
#   2. Wipes ALL existing today (PH) readings (including any synthetic
#      from previous full-bringup runs)
#   3. Wipes today's DailyConsumption row
#   4. Seeds hourly readings start_hour → end_hour with realistic small
#      deltas (0.02–0.05 overnight, 0.05–0.12 morning rush, 0.04–0.08 day)
#   5. Recomputes DailyConsumption for today
# ══════════════════════════════════════════════════════════════════════
@seed_bp.route('/today-backfill', methods=['POST'])
def today_backfill():
    if request.args.get('key') != os.environ.get('SEED_ADMIN_KEY', 'seed-admin-2026'):
        return jsonify({'error': 'invalid key'}), 401

    sub = Submeter.query.filter_by(id=1).first()
    if not sub:
        return jsonify({'error': 'Submeter 1 not found'}), 400

    # Current PH time
    now_utc = datetime.utcnow()
    now_ph  = now_utc.replace(tzinfo=timezone.utc).astimezone(PH_TZ)
    today_ph = now_ph.date()

    # Determine start_hour and end_hour
    try:
        start_hour = int(request.args.get('start_hour', 1))
        end_hour   = int(request.args.get('end_hour', now_ph.hour))
    except ValueError:
        return jsonify({'error': 'start_hour and end_hour must be integers'}), 400

    if not (0 <= start_hour <= 23):
        return jsonify({'error': 'start_hour must be 0..23'}), 400
    if not (0 <= end_hour <= 23):
        return jsonify({'error': 'end_hour must be 0..23'}), 400
    if start_hour > end_hour:
        return jsonify({'error': 'start_hour cannot be after end_hour'}), 400

    # Boundary: today's midnight in UTC
    today_midnight_utc = (datetime(today_ph.year, today_ph.month, today_ph.day,
                                    0, 0, 0, tzinfo=PH_TZ)
                          .astimezone(timezone.utc).replace(tzinfo=None))

    # 1. Find baseline reading = the last reading BEFORE today
    baseline_reading = (MeterReading.query
                        .filter(MeterReading.submeter_id == sub.id,
                                MeterReading.reading_time < today_midnight_utc)
                        .order_by(MeterReading.reading_time.desc())
                        .first())
    if not baseline_reading:
        return jsonify({
            'error': 'No baseline (pre-today) reading found. Run /api/seed/full-bringup-2026 first.',
            'today_ph': today_ph.isoformat(),
        }), 400

    baseline_value = float(baseline_reading.ocr_value)

    # 2. Wipe today's existing readings
    deleted_readings = (MeterReading.query
                        .filter(MeterReading.submeter_id == sub.id,
                                MeterReading.reading_time >= today_midnight_utc)
                        .delete(synchronize_session=False))

    # 3. Wipe today's DailyConsumption row
    deleted_daily = (DailyConsumption.query
                     .filter_by(submeter_id=sub.id, reading_date=today_ph)
                     .delete(synchronize_session=False))

    # 4. Seed hourly readings start_hour → end_hour
    rng = random.Random(int(today_ph.strftime('%Y%m%d')) * 100 + start_hour)

    inserted = 0
    running  = baseline_value
    daily_total = 0.0
    readings_log = []

    for hr in range(start_hour, end_hour + 1):
        # Realistic morning consumption profile
        if hr <= 5:
            # Overnight — very low usage
            delta = round(rng.uniform(0.020, 0.050), 4)
        elif hr <= 9:
            # Morning rush — higher
            delta = round(rng.uniform(0.050, 0.120), 4)
        elif hr <= 16:
            # Daytime — moderate
            delta = round(rng.uniform(0.040, 0.080), 4)
        elif hr <= 21:
            # Evening rush — higher
            delta = round(rng.uniform(0.060, 0.130), 4)
        else:
            # Late evening — winding down
            delta = round(rng.uniform(0.030, 0.060), 4)

        running = round(running + delta, 3)
        daily_total += delta

        ph_dt  = datetime(today_ph.year, today_ph.month, today_ph.day, hr, 0, 0, tzinfo=PH_TZ)
        utc_dt = ph_dt.astimezone(timezone.utc).replace(tzinfo=None)
        db.session.add(MeterReading(
            submeter_id  = sub.id,
            ocr_value    = running,
            reading_time = utc_dt,
        ))
        readings_log.append({
            'hour':  f'{hr:02d}:00',
            'value': running,
            'delta': delta,
        })
        inserted += 1

    # 5. Insert DailyConsumption row for today
    db.session.add(DailyConsumption(
        submeter_id  = sub.id,
        reading_date = today_ph,
        consumption  = round(daily_total, 4),
    ))

    db.session.commit()

    return jsonify({
        'today_ph':                today_ph.isoformat(),
        'now_ph':                  now_ph.isoformat(),
        'baseline_value':          baseline_value,
        'start_hour':              start_hour,
        'end_hour':                end_hour,
        'deleted_existing_today':  deleted_readings,
        'deleted_existing_daily':  deleted_daily,
        'inserted_readings':       inserted,
        'total_today_m3':          round(daily_total, 4),
        'final_value':             running,
        'readings':                readings_log,
    }), 200
