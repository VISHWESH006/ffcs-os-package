"""Regression tests for deterministic lexicographic timetable optimization."""
import pytest

from backend.data_loader import DataStore
from backend.models import FacultyOption, OptimizeInput, PreferencesInput, RankedTimetable, Subject
from backend.optimizer import (_official_periods, _schedule_final_valid, _schedule_metrics,
                               compute_score, expand_slot, optimize, slots_clash)


def option(slot, faculty="Faculty A", building="AB01", seats=10, state="AVAILABLE", oid=None):
    return FacultyOption(facultyName=faculty, slot=slot, rawSlot=slot, slots=slot.split("+"),
        slotVerificationStatus="CONFIRMED_THEORY", venue=f"{building}-101" if building else None,
        building=building, seatsAvailable=seats, availableSeats=seats, totalSeats=60,
        seatState=state, componentType="Theory", offeringId=oid or f"{faculty}:{slot}")


def subject(code, *options):
    return Subject(courseCode=code, courseName=code, credits=3, options=list(options))


def run(subjects, **preferences):
    return optimize(OptimizeInput(subjects=subjects,
        preferences=PreferencesInput(mode="PLANNING", **preferences), topN=20))


def setup_function():
    DataStore.load()


def test_only_official_seven_teaching_periods_are_used():
    assert _official_periods() == [("08:30","10:00"),("10:05","11:35"),("11:40","13:10"),
        ("13:15","14:45"),("14:50","16:20"),("16:25","17:55"),("18:00","19:30")]
    assert len(DataStore.slot_times) == 42
    for slot in DataStore.slots:
        assert expand_slot(slot.slotCode) == [(slot.day, slot.timeStart, slot.timeEnd, slot.slotCode)]


def test_unknown_atomic_slot_is_rejected_with_specific_exclusion():
    result = run([subject("CSE1001", option("Z99", oid="unknown"))])
    assert not result.timetables
    assert "Z99" in result.excludedOfferings[0]["reason"]


def test_unverified_slot_or_missing_faculty_never_produces_a_timetable():
    invalid_slot = option("A11", oid="unverified")
    invalid_slot.slotVerificationStatus = "CONTAINS_UNVERIFIED"
    missing_faculty = option("B11", faculty=None, oid="no-faculty")
    result = run([subject("CSE1001", invalid_slot), subject("MAT1001", missing_faculty)])
    assert not result.timetables
    assert result.infeasibleCourses == ["CSE1001", "MAT1001"]
    assert {entry["offeringId"] for entry in result.excludedOfferings} == {"unverified", "no-faculty"}


def test_composite_slot_expands_every_weekly_meeting():
    expanded = expand_slot("A21+A22+A23")
    assert expanded == [("MON", "13:15", "14:45", "A21"),
                        ("WED", "13:15", "14:45", "A22"),
                        ("FRI", "13:15", "14:45", "A23")]


@pytest.mark.parametrize("left,right,expected", [
    ("AB01","AB01",0), ("AB02","AB02",0), ("AB01","AB02",1), ("AB02","AB01",1),
    ("AB02","AR",1), ("AR","AB02",1), ("AB02","LC",1), ("LC","AB02",1),
])
def test_ab02_transition_definition(left, right, expected):
    values = _schedule_metrics([option("A11", building=left), option("B11","Other",right)], False)
    assert values["ab02"] == expected


def test_transitions_on_different_days_do_not_count():
    assert _schedule_metrics([option("A11",building="AB02"), option("D11","Other","AR")],False)["ab02"] == 0


def test_zero_transition_tier_wins_over_later_schedule_with_transition():
    result = run([subject("CSE1001",
        option("A11",building="AB01",oid="zero"),
        option("B11",building="AB02",oid="transition")),
        subject("MAT1001",option("B11","Math","AB01",oid="math"))])
    assert result.timetables
    assert all(tt.courses[0].offeringId == "zero" for tt in result.timetables)
    assert all(tt.score.ab02Transitions == 0 for tt in result.timetables)


def test_evening_prefers_later_start_when_continuity_is_equal():
    later = run([subject("CSE1001", option("A11",oid="early"), option("B21",oid="late"))], timePreference="evening")
    assert later.timetables[0].courses[0].offeringId == "late"
    assert {tt.courses[0].offeringId for tt in later.timetables} == {"late"}
    early_only = run([subject("CSE1001",option("A11",oid="only"))])
    assert early_only.timetables and early_only.timetables[0].courses[0].offeringId == "only"


def test_evening_excludes_0830_but_keeps_later_offerings_and_composite_validation():
    result = run([subject("CSE1001", option("A11+C11", oid="composite-early"),
                            option("B21", oid="later"))], timePreference="evening")
    assert result.timetables
    assert {tt.courses[0].offeringId for tt in result.timetables} == {"later"}
    assert any(item["offeringId"] == "composite-early" and "08:30" in item["reason"]
               for item in result.excludedOfferings)


def test_evening_only_0830_is_infeasible_and_locked_choice_has_specific_error():
    only = option("A11", oid="only-early")
    result = run([subject("CSE1001", only)], timePreference="evening")
    assert not result.timetables
    assert result.infeasibleCourses == ["CSE1001"]
    assert result.optimizationOptimal is True
    assert result.optimizationNote == "Hard eligibility constraints proven infeasible."
    assert "08:30" in result.infeasibleExplanation
    assert result.excludedOfferings[0]["offeringId"] == "only-early"

    locked = optimize(OptimizeInput(subjects=[subject("CSE1001", only)], preferences=PreferencesInput(
        mode="PLANNING", timePreference="evening", selectedOfferings={"CSE1001": "only-early"})))
    assert not locked.timetables
    assert locked.selectionValid is False
    assert locked.selectionErrors[0]["reason"] == "EVENING_0830_EXCLUDED"
    assert "08:30" in locked.infeasibleExplanation


@pytest.mark.parametrize("time_preference", ["morning", "balanced"])
def test_morning_and_balanced_can_select_0830(time_preference):
    result = run([subject("CSE1001", option("A11", oid="early"))], timePreference=time_preference)
    assert result.timetables
    assert result.timetables[0].courses[0].offeringId == "early"


def test_morning_prioritizes_fewer_afternoon_periods_before_daily_finish():
    result = run([subject("CSE1001", option("A11+E21", oid="one-afternoon"),
                            option("C11", oid="no-afternoon"))], timePreference="morning")
    assert result.timetables[0].courses[0].offeringId == "no-afternoon"


def test_morning_uses_earlier_finish_when_afternoon_counts_match():
    result = run([subject("CSE1001", option("A11", oid="early-finish"),
                            option("C11", oid="later-finish"))], timePreference="morning")
    assert result.timetables[0].courses[0].offeringId == "early-finish"


def test_morning_prefers_earlier_finish_when_continuity_is_equal():
    result = run([subject("CSE1001", option("A11",oid="early"), option("A21",oid="later"))], timePreference="morning")
    assert result.timetables[0].courses[0].offeringId == "early"
    assert result.timetables[0].score.lastClassByDay["MON"] == "10:00"


def test_morning_returns_before_lunch_best_and_explains_post_lunch_alternative():
    result = run([subject("CSE1001", option("A11", oid="before-lunch"),
                            option("A21", oid="after-lunch"))], timePreference="morning")
    assert result.timetables[0].courses[0].offeringId == "before-lunch"
    assert result.policyFallbackNote is not None
    assert "Some returned Morning alternatives include post-lunch classes" in result.policyFallbackNote
    assert {tt.courses[0].offeringId for tt in result.timetables} == {"before-lunch", "after-lunch"}


def test_policy_and_lunch_fallback_notes_only_describe_returned_fallbacks():
    morning = run([subject("CSE1001", option("A21", oid="after-lunch"))],
                  timePreference="morning", mandatoryLunch=True)
    assert morning.policyFallbackNote and "post-lunch" in morning.policyFallbackNote
    assert morning.lunchPreferenceNote is not None

    evening = run([subject("CSE1001", option("B11", oid="before-lunch"))], timePreference="evening")
    assert evening.policyFallbackNote and "before 1:15 PM" in evening.policyFallbackNote
    assert "08:30" in evening.policyFallbackNote

    no_fallback = run([subject("CSE1001", option("C21", oid="later"))], timePreference="evening")
    assert no_fallback.policyFallbackNote is None
    lunch_off = run([subject("CSE1001", option("A21", oid="after-lunch"))],
                    timePreference="balanced", mandatoryLunch=False)
    assert lunch_off.lunchPreferenceNote is None
    lunch_adjacent = run([subject("CSE1001", option("C11", oid="before-lunch-period"))], mandatoryLunch=True)
    assert lunch_adjacent.lunchPreferenceNote is not None


def test_preference_model_defaults_match_planner_defaults():
    preferences = PreferencesInput()
    assert preferences.mandatoryLunch is True
    assert preferences.maxGap == 2
    assert preferences.walkingPriority is True
    assert preferences.maxClassesPerDay == 6


@pytest.mark.parametrize("time_preference", ["morning", "evening", "balanced"])
def test_late_only_offering_remains_feasible_for_every_time_preference(time_preference):
    result = run([subject("CSE1001", option("C21", oid="after-six"))], timePreference=time_preference)
    assert result.timetables
    assert result.timetables[0].courses[0].offeringId == "after-six"


def test_balanced_is_neutral_and_deterministically_keeps_both_equal_options():
    subjects = [subject("CSE1001", option("A11",oid="early"), option("C21",oid="late"))]
    first = run(subjects, timePreference="balanced")
    second = run(subjects, timePreference="balanced")
    assert {item.courses[0].offeringId for item in first.timetables} == {"early", "late"}
    assert [item.courses[0].offeringId for item in first.timetables] == [item.courses[0].offeringId for item in second.timetables]


def test_late_preference_does_not_override_hard_slot_clash():
    result = run([subject("CSE1001", option("A21",oid="late"),option("B11",oid="early")),
                  subject("MAT1001",option("A21","Math",oid="math"))])
    assert result.timetables
    assert all(tt.courses[0].offeringId == "early" for tt in result.timetables)
    assert all(not slots_clash(tt.courses[0].slot,tt.courses[1].slot) for tt in result.timetables)


def test_continuity_outranks_evening_preference():
    result = run([subject("CSE1001", option("A21+A14",oid="continuous"),
                            option("A14+C21",oid="late-but-gapped"))], timePreference="evening")
    assert result.timetables[0].courses[0].offeringId == "continuous"
    assert result.timetables[0].score.totalWeeklyGaps == 0


def test_lunch_is_soft_and_can_be_used_when_only_offering():
    result = run([subject("CSE1001",option("A21",oid="lunch"))],mandatoryLunch=True)
    assert result.timetables and result.timetables[0].courses[0].offeringId == "lunch"


def test_lunch_preference_breaks_tie_after_late_and_compactness():
    # Equal late penalty, gap, isolated-day and weekday metrics; lunch breaks the tie.
    result = run([subject("CSE1001",option("A11+B23+E23",oid="free"),option("C11+D21+E23",oid="occupied"))],
                 mandatoryLunch=True)
    assert result.timetables
    assert result.timetables[0].courses[0].offeringId == "free"


def test_lunch_disabled_does_not_add_lunch_objective_penalty():
    result = run([subject("CSE1001",option("A11+B23+E23",oid="free"),option("C11+D21+E23",oid="occupied"))],
                 mandatoryLunch=False)
    assert {tt.courses[0].offeringId for tt in result.timetables} == {"free","occupied"}


def test_gaps_use_official_occupied_periods_not_slot_strings():
    metrics = _schedule_metrics([option("A11+B11")],False)
    assert metrics["gaps"] == 0
    assert _schedule_metrics([option("A11+C11")],False)["gaps"] == 1
    assert _schedule_metrics([option("A11+C21")],False)["gaps"] == 0  # different sessions; lunch is not a gap
    assert _schedule_metrics([option("C11+A21")],False)["gaps"] == 0  # periods 3 and 4 straddle lunch
    assert _schedule_metrics([option("A21+C21")],False)["gaps"] == 2  # afternoon periods 4 and 7
    assert _schedule_metrics([option("C21")],False)["gaps"] == 0  # no leading free-time penalty
    weekly = _schedule_metrics([option("A11+C11"), option("D11+F11")],False)
    assert weekly["gaps"] == 2  # one real gap on each of two weekdays


def test_continuity_is_primary_even_when_time_preference_prefers_fragmented_option():
    result = run([subject("CSE1001",option("A21+A14",oid="continuous"),option("A14+C21",oid="fragmented"))],
                 timePreference="evening")
    assert result.timetables[0].courses[0].offeringId == "continuous"
    assert result.timetables[0].score.internalGapPeriods == 0


def test_unavoidable_gap_remains_feasible_and_reports_proven_minimum():
    result = run([subject("CSE1001", option("A11+C11", oid="only-gapped"))])
    assert result.timetables
    assert result.timetables[0].score.totalWeeklyGaps == 1
    assert "proven minimum of 1 weekly internal gap" in (result.optimizationNote or "")


def test_weekday_coverage_is_soft_and_saturday_is_not_penalized():
    result = run([subject("CSE1001",option("A11",oid="mon"),option("D13",oid="sat"))])
    assert result.timetables[0].courses[0].offeringId == "mon"


@pytest.mark.parametrize("time_preference", ["morning", "evening", "balanced"])
def test_legacy_day_scholar_value_does_not_affect_any_time_preference(time_preference):
    subjects = [subject("CSE1001", option("A11", oid="early"), option("B21", oid="late"), option("C21", oid="latest"))]
    ordinary = run(subjects, timePreference=time_preference)
    legacy_day_scholar = run(subjects, timePreference=time_preference, dayScholar=True)
    ordinary_ids = [tt.courses[0].offeringId for tt in ordinary.timetables]
    legacy_ids = [tt.courses[0].offeringId for tt in legacy_day_scholar.timetables]
    assert legacy_ids == ordinary_ids
    assert all(tt.score.dayScholarPenalty == 0 for tt in legacy_day_scholar.timetables)


def test_preferred_day_off_is_only_applied_when_selected():
    subjects = [subject("CSE1001",option("A11",oid="mon"),option("D11",oid="tue"))]
    assert {tt.courses[0].offeringId for tt in run(subjects).timetables} == {"mon", "tue"}
    chosen = run(subjects, preferredFreeDay="MON")
    assert chosen.timetables[0].courses[0].offeringId == "tue"


def test_max_gap_zero_is_a_soft_preference_and_ranks_distribution():
    result = run([subject("CSE1001", option("A21+C21", oid="one-long-gap"),
                            option("A11+C11+D11+F11", oid="two-short-gaps"))], maxGap=0)
    assert result.timetables
    assert result.timetables[0].courses[0].offeringId == "two-short-gaps"
    assert result.timetables[0].score.totalWeeklyGaps == 2
    # The setting does not make a nonzero-gap schedule infeasible.
    only = run([subject("MAT1001", option("A11+C11", oid="unavoidable"))], maxGap=0)
    assert only.timetables and only.timetables[0].score.maxGapPenalty == 1


def test_max_gap_priority_can_outweigh_lunch_cost_without_rejecting_either_schedule():
    long_gap = option("A21+C21", oid="one-two-period-gap")
    shorter_gaps = option("A11+C11+A21+B21", oid="two-one-period-gaps")
    result = run([subject("CSE1001", long_gap, shorter_gaps)], maxGap=1, mandatoryLunch=True,
                 timePreference="balanced")
    assert result.timetables
    assert result.timetables[0].courses[0].offeringId == "two-one-period-gaps"
    assert result.timetables[0].score.totalWeeklyGaps == 2
    assert result.timetables[0].score.maxGapPenalty == 0
    assert result.timetables[0].score.lunchPenalty > 0
    assert {tt.courses[0].offeringId for tt in result.timetables} == {"one-two-period-gap", "two-one-period-gaps"}


def test_partial_lock_is_exact_while_unlocked_course_explores():
    locked = option("A11+A12","Chosen","AB01",0,"FULL","locked")
    free_a = option("D11","Flexible A","AB01",None,"UNKNOWN","free-a")
    free_b = option("E11","Flexible B","AB01",None,"UNKNOWN","free-b")
    result = run([subject("CSE1001",locked,option("E11","Other",oid="other")),
                  subject("MAT1001",free_a,free_b)],selectedOfferings={"CSE1001":"locked"})
    assert result.selectionValid is True and result.timetables
    assert all(tt.courses[0].offeringId == "locked" and tt.courses[0].facultyName == "Chosen" for tt in result.timetables)
    assert all(tt.courses[0].slot == "A11+A12" and tt.courses[0].venue == locked.venue for tt in result.timetables)
    assert all(tt.courses[0].seatsAvailable == 0 and tt.courses[0].totalSeats == 60 for tt in result.timetables)
    assert {tt.courses[1].offeringId for tt in result.timetables} == {"free-a", "free-b"}
    assert result.timetables[0].courses[1].offeringId == "free-a"
    assert result.timetables[0].courses[1].offeringId != "locked"
    assert all(tt.courses[0].seatState == "FULL" for tt in result.timetables)


def test_stale_lock_fails_but_empty_partial_lock_allows_exploration():
    available = subject("CSE1001", option("A11", oid="a"), option("B11", oid="b"))
    stale = optimize(OptimizeInput(subjects=[available], preferences=PreferencesInput(
        mode="PLANNING", selectedOfferings={"CSE1001": "stale"})))
    assert not stale.timetables
    assert stale.selectionValid is False
    assert stale.selectionErrors[0]["reason"] == "UNKNOWN_OFFERING"

    unlocked = optimize(OptimizeInput(subjects=[available], preferences=PreferencesInput(
        mode="PLANNING", selectedOfferings={}), topN=10))
    assert unlocked.selectionValid is True
    assert {tt.courses[0].offeringId for tt in unlocked.timetables} == {"a", "b"}


def test_final_validation_rejects_locked_offering_or_metadata_substitution():
    selected = option("A11+A12", faculty="Chosen faculty", building="AB02", oid="locked")
    alternate = option("B11", faculty="Other faculty", building="AB01", oid="alternate")
    inp = OptimizeInput(subjects=[subject("CSE1001", selected, alternate)], preferences=PreferencesInput(
        mode="PLANNING", selectedOfferings={"CSE1001": "locked"}))
    timetable = optimize(inp).timetables[0]
    assert _schedule_final_valid(timetable, inp)

    original_id = timetable.courses[0].offeringId
    timetable.courses[0].offeringId = "alternate"
    assert not _schedule_final_valid(timetable, inp)
    timetable.courses[0].offeringId = original_id
    timetable.courses[0].venue = alternate.venue
    assert not _schedule_final_valid(timetable, inp)


def test_all_simultaneous_locked_slot_conflicts_are_reported():
    subjects = [subject(code, option("A11+A12", faculty=faculty, oid=code.lower()))
                for code, faculty in (("CSE1001", "Faculty A"), ("MAT1001", "Faculty B"),
                                      ("PHY1001", "Faculty C"))]
    choices = {course.courseCode: course.options[0].offeringId for course in subjects}
    result = optimize(OptimizeInput(subjects=subjects,
        preferences=PreferencesInput(mode="PLANNING", selectedOfferings=choices)))
    assert not result.timetables
    assert result.selectionValid is False
    assert result.optimizationOptimal is True
    assert result.optimizationNote == "Hard constraints proven infeasible."
    assert {tuple(conflict["courseCodes"]) for conflict in result.selectionConflicts} == {
        ("CSE1001", "MAT1001"), ("CSE1001", "PHY1001"), ("MAT1001", "PHY1001")}
    assert all(conflict["slots"] == ["A11", "A12"] for conflict in result.selectionConflicts)


@pytest.mark.parametrize("time_preference", ["morning", "evening", "balanced"])
def test_locks_remain_exact_with_combined_student_preferences(time_preference):
    locked = option("C11+C12", "Selected faculty", "AB02", 0, "FULL", "locked-id")
    unlocked_a = option("D21", "Flexible A", "AB01", None, "UNKNOWN", "flex-a")
    unlocked_b = option("D21", "Flexible B", "AB01", None, "UNKNOWN", "flex-b")
    result = run([subject("CSE1001", locked, option("B11", "Other", oid="not-locked")),
                  subject("MAT1001", unlocked_a, unlocked_b)],
                 selectedOfferings={"CSE1001": "locked-id"}, timePreference=time_preference,
                 preferredFreeDay="FRI", maxGap=0,
                 mandatoryLunch=True, walkingPriority=True)
    assert result.timetables
    assert {tt.courses[0].offeringId for tt in result.timetables} == {"locked-id"}
    assert {tt.courses[0].facultyName for tt in result.timetables} == {"Selected faculty"}
    assert {tt.courses[0].slot for tt in result.timetables} == {"C11+C12"}
    assert {tt.courses[0].venue for tt in result.timetables} == {locked.venue}
    assert {tt.courses[1].offeringId for tt in result.timetables} == {"flex-a", "flex-b"}


def test_locked_ineligible_offering_is_not_substituted():
    chosen = option("A11",seats=None,state="UNKNOWN",oid="chosen")
    alternate = option("B11",oid="alternative")
    result = optimize(OptimizeInput(subjects=[subject("CSE1001",chosen,alternate)],
        preferences=PreferencesInput(mode="LIVE_REGISTRATION",selectedOfferings={"CSE1001":"chosen"})))
    assert not result.timetables
    assert result.selectionErrors[0]["reason"] == "OFFERING_NOT_ELIGIBLE"
    assert result.excludedOfferings[0]["offeringId"] == "chosen"


@pytest.mark.parametrize(("seats", "state", "oid"), [(0, "FULL", "zero"), (None, "UNKNOWN", "unknown")])
def test_live_mode_seat_eligibility_and_planning_mode_support(seats, state, oid):
    unavailable = option("A11", seats=seats, state=state, oid=oid)
    assert run([subject("CSE1001", unavailable)]).timetables
    result = optimize(OptimizeInput(subjects=[subject("CSE1001", unavailable)],
        preferences=PreferencesInput(mode="LIVE_REGISTRATION")))
    assert not result.timetables and result.infeasibleCourses == ["CSE1001"]


def test_known_travel_distance_is_a_hard_validator_check(monkeypatch):
    course1 = subject("CSE1001",option("A11",building="AB01",oid="one"))
    course2 = subject("MAT1001",option("B11","Math","AB02",oid="two"))
    inp = OptimizeInput(subjects=[course1,course2],preferences=PreferencesInput(mode="PLANNING"))
    out = run([course1,course2])
    assert out.timetables
    monkeypatch.setattr(DataStore,"get_walking_minutes",classmethod(lambda cls,a,b: 10 if (a,b)==("AB01","AB02") else 0))
    assert not _schedule_final_valid(out.timetables[0],inp) # only five minutes are available


def _manual_timetable(options, prefs=None):
    from backend import optimizer
    selected = [(subject(f"CSE{index:04d}", offering), offering)
                for index, offering in enumerate(options, start=1001)]
    preferences = prefs or PreferencesInput(mode="PLANNING")
    return (RankedTimetable(rank=1, score=compute_score(selected, preferences), grid=[],
                            courses=optimizer.build_courses(selected)),
            OptimizeInput(subjects=[item[0] for item in selected], preferences=preferences))


def test_validator_checks_long_distance_across_empty_period_and_respects_intervening_class(monkeypatch):
    from backend import optimizer
    monkeypatch.setattr(DataStore, "get_walking_minutes", classmethod(lambda cls, a, b: 101))
    empty_gap, empty_input = _manual_timetable([
        option("A11", building="AB01", oid="first"),
        option("C11", "Second", "AB02", oid="second"),
    ])
    assert not _schedule_final_valid(empty_gap, empty_input)  # 100 minutes available, route requires 101

    monkeypatch.setattr(DataStore, "get_walking_minutes", classmethod(
        lambda cls, a, b: 101 if {a, b} == {"AB01", "AB02"} else 0))
    through_class, through_input = _manual_timetable([
        option("A11", building="AB01", oid="first"),
        option("B11", "Middle", "AB03", oid="middle"),
        option("C11", "Last", "AB02", oid="last"),
    ])
    assert _schedule_final_valid(through_class, through_input)


def test_validator_handles_adjacent_unknown_routes_and_composite_weekly_offerings(monkeypatch):
    from backend import optimizer
    monkeypatch.setattr(DataStore, "get_walking_minutes", classmethod(lambda cls, a, b: 10))
    adjacent, adjacent_input = _manual_timetable([
        option("A11", building="AB01", oid="first"),
        option("B11", "Second", "AB02", oid="second"),
    ])
    assert not _schedule_final_valid(adjacent, adjacent_input)

    monkeypatch.setattr(DataStore, "get_walking_minutes", classmethod(lambda cls, a, b: None))
    unknown, unknown_input = _manual_timetable([
        option("A11", building="AB01", oid="first"),
        option("C11", "Second", "AB02", oid="second"),
    ])
    assert _schedule_final_valid(unknown, unknown_input)

    monkeypatch.setattr(DataStore, "get_walking_minutes", classmethod(lambda cls, a, b: 10))
    composite, composite_input = _manual_timetable([
        option("A11+A12", building="AB01", oid="composite-one"),
        option("B11+B12", "Second", "AB02", oid="composite-two"),
    ])
    assert not _schedule_final_valid(composite, composite_input)


def test_cp_sat_uses_alternative_to_satisfy_known_travel(monkeypatch):
    monkeypatch.setattr(DataStore,"get_walking_minutes",classmethod(
        lambda cls,a,b: 10 if (a,b)==("AB01","AB02") else (0 if a==b else None)))
    result=run([subject("CSE1001",option("A11",building="AB01",oid="first")),
                subject("MAT1001",option("B11","Math","AB02",oid="too-far"),
                        option("B11","Math same block","AB01",oid="walkable"))])
    assert result.timetables
    assert {tt.courses[1].offeringId for tt in result.timetables} == {"walkable"}


@pytest.mark.parametrize(("second_start","expected"),[("10:05",False),("10:15",True)])
def test_ten_minute_travel_requires_five_or_fifteen_minute_gap(monkeypatch,second_start,expected):
    from backend import optimizer
    original = DataStore.slot_times
    DataStore.slot_times = dict(original)
    DataStore.slot_times["A11"] = [("MON","09:00","10:00")]
    DataStore.slot_times["B11"] = [("MON",second_start,"11:00")]
    one, two = option("A11",building="AB01",oid="one"), option("B11",building="AB02",oid="two")
    s1,s2 = subject("CSE1001",one),subject("MAT1001",two)
    tt = RankedTimetable(rank=1,score=compute_score([(s1,one),(s2,two)],PreferencesInput()),grid=[],
        courses=optimizer.build_courses([(s1,one),(s2,two)]))
    monkeypatch.setattr(DataStore,"get_walking_minutes",classmethod(lambda cls,a,b: 10))
    try:
        assert _schedule_final_valid(tt,OptimizeInput(subjects=[s1,s2],preferences=PreferencesInput(mode="PLANNING"))) is expected
    finally:
        DataStore.slot_times = original


def test_unknown_travel_is_not_assumed_zero_or_rejected(monkeypatch):
    from backend import optimizer
    monkeypatch.setattr(DataStore,"get_walking_minutes",classmethod(lambda cls,a,b: None))
    a,b=option("A11",building=None,oid="a"),option("B11",building="AB02",oid="b")
    s1,s2=subject("CSE1001",a),subject("MAT1001",b)
    tt=RankedTimetable(rank=1,score=compute_score([(s1,a),(s2,b)],PreferencesInput()),grid=[],
        courses=optimizer.build_courses([(s1,a),(s2,b)]))
    assert _schedule_final_valid(tt,OptimizeInput(subjects=[s1,s2],preferences=PreferencesInput(mode="PLANNING")))


def test_same_building_needs_no_interbuilding_travel(monkeypatch):
    monkeypatch.setattr(DataStore,"get_walking_minutes",classmethod(lambda cls,a,b: 0 if a==b else None))
    result=run([subject("CSE1001",option("A11",building="AB01")),
                subject("MAT1001",option("B11","Math","AB01"))])
    assert result.timetables


def test_faculty_ratings_never_change_score_or_appear_as_fabricated_values():
    a,b=option("A11",oid="a"),option("A11","Faculty B",oid="b")
    s=subject("CSE1001",a,b)
    assert compute_score([(s,a)],PreferencesInput()).overall == compute_score([(s,b)],PreferencesInput()).overall
    result=run([s])
    assert result.timetables
    assert all(course.overallRating is None for tt in result.timetables for course in tt.courses)


def test_every_returned_alternative_passes_independent_validation():
    subjects = [subject("CSE1001", option("A11", oid="cse-a"), option("B11", oid="cse-b")),
                subject("MAT1001", option("C11", "Math", oid="mat-c"), option("D11", "Math", oid="mat-d"))]
    inp = OptimizeInput(subjects=subjects, preferences=PreferencesInput(mode="PLANNING"), topN=10)
    result = optimize(inp)
    assert len(result.timetables) == 4  # the gapped combination remains valid and is returned after zero-gap choices
    assert result.optimizationOptimal is True
    assert result.enumerationComplete is True
    assert all(_schedule_final_valid(timetable, inp) for timetable in result.timetables)
    signatures = [tuple(course.offeringId for course in timetable.courses) for timetable in result.timetables]
    assert len(signatures) == len(set(signatures))


def test_top_n_limits_distinct_valid_combinations_without_duplicates():
    subjects = [subject("CSE1001", option("A11", oid="cse-mon-early"), option("B11", oid="cse-mon-late")),
                subject("MAT1001", option("D11", "Math", oid="mat-tue-early"),
                        option("E11", "Math", oid="mat-tue-late"))]
    inp = OptimizeInput(subjects=subjects, preferences=PreferencesInput(mode="PLANNING"), topN=2)
    result = optimize(inp)
    assert len(result.timetables) == 2
    signatures = [tuple(course.offeringId for course in timetable.courses) for timetable in result.timetables]
    assert len(signatures) == len(set(signatures))
    assert all(_schedule_final_valid(timetable, inp) for timetable in result.timetables)
    assert result.feasibleCount == 4
    assert result.enumerationComplete is True


def test_only_one_valid_combination_is_reported_after_complete_enumeration():
    inp = OptimizeInput(subjects=[subject("CSE1001", option("A11", oid="only"))],
        preferences=PreferencesInput(mode="PLANNING"), topN=20)
    result = optimize(inp)
    assert len(result.timetables) == 1
    assert result.feasibleCount == 1
    assert result.enumerationComplete is True
    assert result.optimizationOptimal is True


def test_enumeration_reports_optimality_and_feasible_count_consistently():
    result=run([subject("CSE1001",option("A11",oid="a"),option("A11","B",oid="b"))])
    assert result.timetables
    assert result.feasibleCount >= len(result.timetables)
    assert not result.optimizationOptimal or result.enumerationComplete


def test_feasible_count_is_visited_assignments_not_returned_top_n():
    result = optimize(OptimizeInput(subjects=[subject("CSE1001", option("A11", oid="a"),
                                                       option("B11", oid="b"))],
        preferences=PreferencesInput(mode="PLANNING"), topN=1))
    assert len(result.timetables) == 1
    assert result.feasibleCount == 2
    assert result.optimizationOptimal is True


def test_interrupted_optimization_does_not_claim_global_optimality(monkeypatch):
    from types import SimpleNamespace
    from backend import optimizer
    observed = {}

    class InterruptedSolver:
        def __init__(self):
            self.parameters = SimpleNamespace()
            self.solve_calls = 0
        def Solve(self, model, callback=None):
            if callback is None:
                self.solve_calls += 1
                observed["model"] = model
                observed["constraint_count"] = len(model.Proto().constraints)
                observed["solve_calls"] = self.solve_calls
            return optimizer.cp_model.FEASIBLE
        def Value(self, variable):
            return variable.Name() == "pick_0_0"

    monkeypatch.setattr(optimizer.cp_model,"CpSolver",InterruptedSolver)
    result=run([subject("CSE1001",option("A11",oid="only"))])
    assert result.timetables
    assert result.optimizationOptimal is False
    assert result.enumerationComplete is False
    assert "interrupted" in (result.optimizationNote or "")
    assert observed["solve_calls"] == 1
    assert len(observed["model"].Proto().constraints) == observed["constraint_count"]


def test_unknown_solver_status_does_not_claim_infeasibility_or_optimality(monkeypatch):
    from types import SimpleNamespace
    from backend import optimizer

    class UnknownSolver:
        def __init__(self):
            self.parameters = SimpleNamespace()
        def Solve(self, model):
            return optimizer.cp_model.UNKNOWN

    monkeypatch.setattr(optimizer.cp_model, "CpSolver", UnknownSolver)
    result = run([subject("CSE1001", option("A11", oid="only"))])
    assert not result.timetables
    assert result.optimizationOptimal is False
    assert "incomplete" in (result.optimizationNote or "").lower()
    assert result.infeasibleExplanation == result.optimizationNote


def test_solver_stages_share_one_twenty_second_deadline(monkeypatch):
    from types import SimpleNamespace
    from backend import optimizer

    now = [0.0]
    budgets = []

    class AdvancingOptimalSolver:
        def __init__(self):
            self.parameters = SimpleNamespace(max_time_in_seconds=0.0)
        def Solve(self, model):
            budgets.append(self.parameters.max_time_in_seconds)
            now[0] += 3.0
            return optimizer.cp_model.OPTIMAL
        def Value(self, variable):
            return variable.Name() == "pick_0_0"
        def ObjectiveValue(self):
            return 0.0

    monkeypatch.setattr(optimizer.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(optimizer.cp_model, "CpSolver", AdvancingOptimalSolver)
    result = run([subject("CSE1001", option("A11", oid="only"))])
    assert result.timetables
    assert budgets == [20.0, 17.0, 14.0, 11.0, 8.0, 5.0, 2.0]
    assert result.optimizationOptimal is False  # enumeration had no time left on the same deadline


def test_interrupted_alternative_enumeration_returns_valid_incumbent_with_honest_note(monkeypatch):
    from types import SimpleNamespace
    from backend import optimizer

    now = [0.0]
    enumeration_budgets = []

    class InterruptedEnumerationSolver:
        def __init__(self):
            self.parameters = SimpleNamespace(max_time_in_seconds=0.0, enumerate_all_solutions=False)
        def Solve(self, model, callback=None):
            now[0] += 1.0
            if callback is not None:
                enumeration_budgets.append(self.parameters.max_time_in_seconds)
                return optimizer.cp_model.FEASIBLE
            return optimizer.cp_model.OPTIMAL
        def Value(self, variable):
            return variable.Name() == "pick_0_0"
        def ObjectiveValue(self):
            return 0.0

    monkeypatch.setattr(optimizer.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(optimizer.cp_model, "CpSolver", InterruptedEnumerationSolver)
    inp = OptimizeInput(subjects=[subject("CSE1001", option("A11", oid="one"), option("B11", oid="two"))],
        preferences=PreferencesInput(mode="PLANNING"), topN=5)
    result = optimize(inp)
    assert len(result.timetables) == 1
    assert _schedule_final_valid(result.timetables[0], inp)
    assert result.enumerationComplete is False
    assert result.optimizationOptimal is False
    assert result.feasibleCount == 1
    assert "enumeration of valid alternatives was interrupted" in (result.optimizationNote or "").lower()
    assert enumeration_budgets and enumeration_budgets[0] <= 20
