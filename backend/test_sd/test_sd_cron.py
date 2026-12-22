from calendar import isleap
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo

import pytest

from btrixcloud.sd.cron import CronError, last_fire, parse_cron


def at(*args):
    return datetime(*args, tzinfo=UTC)


def test_weekly_default():
    # 2026-12-16 is a Wednesday; the Sunday before is the 13th
    assert last_fire("0 3 * * 0", at(2026, 12, 16, 12, 0)) == at(2026, 12, 13, 3, 0)


def test_the_firing_minute_itself_counts():
    assert last_fire("0 3 * * 0", at(2026, 12, 13, 3, 0)) == at(2026, 12, 13, 3, 0)
    assert last_fire("0 3 * * 0", at(2026, 12, 13, 2, 59)) == at(2026, 12, 6, 3, 0)


def test_steps_ranges_and_lists():
    assert last_fire("*/15 * * * *", at(2026, 1, 1, 10, 44)) == at(2026, 1, 1, 10, 30)
    # Saturday noon -> Friday 17:50
    assert last_fire("5,50 9-17 * * 1-5", at(2026, 12, 19, 12, 0)) == at(
        2026, 12, 18, 17, 50
    )
    assert last_fire("0 0 1 * *", at(2026, 3, 15, 0, 0)) == at(2026, 3, 1, 0, 0)
    assert last_fire("30 2-10/4 * * *", at(2026, 1, 1, 9, 0)) == at(2026, 1, 1, 6, 30)


def test_sunday_is_0_and_7():
    assert parse_cron("0 0 * * 7").weekdays == frozenset({0})
    assert parse_cron("0 0 * * 0").weekdays == frozenset({0})


def test_both_day_fields_set_means_either():
    # the 1st of the month OR any Monday; Wed 2026-12-16 -> Mon 2026-12-14
    assert last_fire("0 0 1 * 1", at(2026, 12, 16, 0, 0)) == at(2026, 12, 14, 0, 0)


def test_keeps_the_timezone_of_now():
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 16, 12, 0, tzinfo=tz)
    assert last_fire("0 3 * * *", now) == datetime(2026, 12, 16, 3, 0, tzinfo=tz)


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * * * FUNDAY",
        "*/0 * * * *",
        "5-1 * * * *",
        "1,,2 * * * *",
        "0 0 31 2 *",
    ],
)
def test_invalid(expr):
    with pytest.raises(CronError):
        last_fire(expr, at(2026, 1, 1, 0, 0))


@pytest.mark.parametrize("field", ["*/", "5/", "1-5/", "1,5/"])
def test_missing_step_is_invalid(field):
    with pytest.raises(CronError):
        parse_cron(f"{field} * * * *")


def test_numeric_start_with_step():
    assert last_fire("5/10 * * * *", at(2026, 1, 1, 10, 44)) == at(2026, 1, 1, 10, 35)


def test_leap_day_across_non_leap_century():
    # 2100 has no February 29. Just before the 2104 firing, 2096 still wins.
    assert last_fire("0 3 29 2 *", at(2104, 2, 29, 2, 59)) == at(2096, 2, 29, 3, 0)


def test_no_representable_previous_fire():
    with pytest.raises(CronError):
        last_fire("0 3 29 2 *", at(1, 1, 1, 0, 0))


@pytest.mark.parametrize("template", ["{}", "{}-5", "0-{}", "*/{}", "1-5/{}", "1,{}"])
@pytest.mark.parametrize(
    "number", ["²", "５", "9" * 5000], ids=["superscript", "fullwidth", "long"]
)
def test_invalid_number_raises_cron_error(template, number):
    with pytest.raises(CronError):
        parse_cron(f"{template.format(number)} * * * *")


def test_vixie_day_fields_depend_on_leading_star():
    now = at(2026, 12, 16, 0, 0)
    # Odd days AND Mondays. Monday the 14th and Tuesday the 15th both miss.
    assert last_fire("0 0 */2 * 1", now) == at(2026, 12, 7, 0, 0)
    # The same day set written as a range uses OR instead.
    assert last_fire("0 0 1-31/2 * 1", now) == at(2026, 12, 15, 0, 0)
    assert last_fire("0 0 1 * */2", now) == at(2026, 12, 1, 0, 0)


def test_sunday_leap_day_across_non_leap_century():
    expr = "0 3 29 2 */7"
    assert last_fire(expr, at(2128, 2, 29, 2, 59)) == at(2088, 2, 29, 3, 0)
    assert last_fire(expr, at(2128, 2, 29, 3, 0)) == at(2128, 2, 29, 3, 0)


def test_sunday_leap_days_over_gregorian_cycle():
    previous = at(2004, 2, 29, 3, 0)
    for year in range(2005, 2405):
        if isleap(year) and at(year, 2, 29).isoweekday() == 7:
            previous = at(year, 2, 29, 3, 0)
        assert last_fire("0 3 29 2 */7", at(year, 3, 1)) == previous


def test_matching_dates_includes_both_ends_of_one_cycle():
    spec = parse_cron("0 3 29 2 *")
    dates = list(spec.matching_dates(date(2400, 2, 29)))
    assert dates[0] == date(2400, 2, 29)
    assert dates[-1] == date(2000, 2, 29)
    assert len(dates) == 98  # 97 leap days per cycle plus the inclusive endpoint


def test_minimum_date_can_match_or_have_no_earlier_minute():
    earliest = datetime.min.replace(tzinfo=UTC)
    assert last_fire("* * * * *", earliest) == earliest
    with pytest.raises(CronError):
        last_fire("1 0 * * *", earliest)


def test_impossible_schedule_at_maximum_date():
    with pytest.raises(CronError):
        last_fire("0 0 31 2,4,6,9,11 */2", datetime.max.replace(tzinfo=UTC))


def test_impossible_month_day_still_allows_weekday_with_or():
    assert last_fire("0 0 31 2 1", at(2026, 3, 1)) == at(2026, 2, 23)


def test_worker_uses_utc_minutes():
    fire = last_fire("0 3 * * 0", at(2026, 12, 13, 3, 0, 59))
    assert fire.tzinfo is UTC
    assert fire == at(2026, 12, 13, 3, 0)


def test_rejects_naive_and_variable_offset_times():
    class VariableOffset(tzinfo):
        def utcoffset(self, dt):
            if dt is None:
                return None
            return timedelta(hours=-5 if dt.fold else -4)

    with pytest.raises(CronError):
        last_fire("* * * * *", datetime(2026, 1, 1))
    for fold in (0, 1):
        now = datetime(2026, 11, 1, 1, 30, tzinfo=VariableOffset(), fold=fold)
        with pytest.raises(CronError):
            last_fire("* * * * *", now)


@pytest.mark.parametrize(
    "macro, now, expected",
    [
        ("@yearly", at(2026, 6, 15, 10, 30), at(2026, 1, 1, 0, 0)),
        ("@annually", at(2026, 1, 1, 0, 0), at(2026, 1, 1, 0, 0)),
        ("@monthly", at(2026, 3, 15, 8, 20), at(2026, 3, 1, 0, 0)),
        ("@weekly", at(2026, 12, 16, 12, 0), at(2026, 12, 13, 0, 0)),
        ("@daily", at(2026, 12, 16, 12, 0), at(2026, 12, 16, 0, 0)),
        ("@midnight", at(2026, 12, 16, 0, 0), at(2026, 12, 16, 0, 0)),
        ("@hourly", at(2026, 12, 16, 12, 45), at(2026, 12, 16, 12, 0)),
        ("  @DAILY  ", at(2026, 12, 16, 1, 5), at(2026, 12, 16, 0, 0)),
    ],
)
def test_macros(macro, now, expected):
    assert last_fire(macro, now) == expected


@pytest.mark.parametrize(
    "expr",
    [
        "@",
        "@unknown",
        "@every_minute",
        "@daily extra",
        "@hourly 0",
        "@reboot",
    ],
)
def test_invalid_macros_raise_cron_error(expr):
    with pytest.raises(CronError):
        parse_cron(expr)


def test_question_mark_in_day_fields():
    # ? acts as * in day-of-month or day-of-week
    assert last_fire("0 9 ? * 1", at(2026, 12, 16, 12, 0)) == at(2026, 12, 14, 9, 0)
    assert last_fire("0 9 1 * ?", at(2026, 12, 16, 12, 0)) == at(2026, 12, 1, 9, 0)
    assert last_fire("0 9 ? * ?", at(2026, 12, 16, 12, 0)) == at(2026, 12, 16, 9, 0)
    assert parse_cron("0 9 ? * 1").match_both_days is True
    assert parse_cron("0 9 1 * ?").match_both_days is True


@pytest.mark.parametrize("field_idx", [0, 1, 3])
def test_question_mark_rejected_outside_day_fields(field_idx):
    fields = ["0", "0", "1", "1", "1"]
    fields[field_idx] = "?"
    with pytest.raises(CronError):
        parse_cron(" ".join(fields))


def test_three_letter_month_and_weekday_names():
    assert parse_cron("0 0 * jan,JUN,dec *").months == frozenset({1, 6, 12})
    assert parse_cron("0 0 * feb-apr *").months == frozenset({2, 3, 4})
    assert parse_cron("0 0 * * mon-fri").weekdays == frozenset({1, 2, 3, 4, 5})
    assert parse_cron("0 0 * * SUN,wed,SAT").weekdays == frozenset({0, 3, 6})
    assert parse_cron("0 0 * * mon-fri/2").weekdays == frozenset({1, 3, 5})

    # Wed 2026-12-16 -> Mon 2026-12-14
    assert last_fire("30 14 * dec MON", at(2026, 12, 16, 0, 0)) == at(
        2026, 12, 14, 14, 30
    )
    # 1st of Feb 2026
    assert last_fire("0 0 1 feb-apr *", at(2026, 3, 15, 0, 0)) == at(2026, 3, 1, 0, 0)


@pytest.mark.parametrize(
    "expr",
    [
        "0 0 * january *",
        "0 0 * * monday",
        "0 0 * dec-jan *",
        "0 0 * * fri-mon",
        "0 0 * mon *",
        "0 0 * * jan",
        "0 0 * * 8",
    ],
)
def test_invalid_named_or_bounded_fields(expr):
    with pytest.raises(CronError):
        parse_cron(expr)
