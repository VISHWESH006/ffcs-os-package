"""OR-Tools CP-SAT optimizer with lexicographic objectives and hard verified travel checks."""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

# pyrefly: ignore [missing-import]
from ortools.sat.python import cp_model

from .data_loader import DataStore
from .models import (
    FacultyOption,
    OptimizeInput,
    OptimizeResult,
    PreferencesInput,
    RankedTimetable,
    SelectedCourse,
    Subject,
    TimetableCell,
    TimetableScore,
)

# â”€â”€â”€ constants â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

_DAYS_ORDER   = ["MON", "TUE", "WED", "THU", "FRI", "SAT"]
_DISPLAY_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
_DAY_DISPLAY  = dict(zip(_DAYS_ORDER, _DISPLAY_DAYS))

def _official_periods() -> List[Tuple[str, str]]:
    """Return the seven unique periods in the authoritative slots.csv order."""
    periods: List[Tuple[str, str]] = []
    for slot in DataStore.slots:
        period = (slot.timeStart, slot.timeEnd)
        if period not in periods:
            periods.append(period)
    return periods


def _clock_minutes(value: str) -> int:
    hours, minutes = value.split(":", 1)
    return int(hours) * 60 + int(minutes)

# â”€â”€â”€ slot utilities â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def expand_slot(slot_str: str) -> List[Tuple[str, str, str, str]]:
    """Expand every atomic code; reject unknown or ambiguous mappings."""
    codes = [part.strip().upper() for part in re.split(r"[+,/\s]+", slot_str or "") if part.strip()]
    if not codes:
        raise ValueError("Slot string is empty.")
    if len(codes) != len(set(codes)):
        raise ValueError("Slot string contains a duplicate atomic slot.")
    result = []
    for code in codes:
        entries = DataStore.slot_times.get(code, [])
        if len(entries) != 1:
            reason = "unknown" if not entries else "ambiguous"
            raise ValueError(f"Slot code {code} has an {reason} official mapping.")
        day, ts, te = entries[0]
        result.append((day.upper(), ts, te, code))
    return result


def slots_clash(slot_a: str, slot_b: str) -> bool:
    """True if two slot strings share any (day, time_start) pair."""
    times_a = {(d, ts) for d, ts, _, _ in expand_slot(slot_a)}
    times_b = {(d, ts) for d, ts, _, _ in expand_slot(slot_b)}
    return bool(times_a & times_b)


# â”€â”€â”€ timetable quality scoring â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _walking_metrics(options: List[FacultyOption]) -> Tuple[Optional[float], int, int]:
    """Compute display-only travel diagnostics from known building routes."""
    schedule: List[Tuple[str, str, str]] = []
    for opt in options:
        # Only parser/model-confirmed building codes participate. A room label
        # such as AB305 or CR-008 is not sufficient evidence of a mapped route.
        b = opt.building if opt.building in DataStore.CONFIRMED_PHYSICAL_CODES else ""
        for d, ts, _, _ in expand_slot(opt.slot):
            schedule.append((d, ts, b))
    schedule.sort(key=lambda x: (_DAYS_ORDER.index(x[0]) if x[0] in _DAYS_ORDER else 99, x[1]))

    total_walking_minutes = 0.0
    transitions = 0
    unknown_transitions = 0
    for i in range(len(schedule) - 1):
        d1, _, b1 = schedule[i]
        d2, _, b2 = schedule[i + 1]
        if d1 == d2:
            mins = DataStore.get_walking_minutes(b1, b2)
            if mins is not None:
                total_walking_minutes += mins
                transitions += 1
            else:
                unknown_transitions += 1
                continue

    if transitions == 0:
        return None, 0, unknown_transitions
    avg_mins = total_walking_minutes / transitions
    return max(0.0, 1.0 - min(avg_mins / 10.0, 1.0)), transitions, unknown_transitions


def _known_building(code: Optional[str]) -> Optional[str]:
    value = (code or "").strip().upper()
    return value if value in DataStore.CONFIRMED_PHYSICAL_CODES else None


def _known_walking_minutes(options: List[FacultyOption]) -> int:
    meetings = []
    for option in options:
        building = _known_building(option.building)
        for day, start, end, _ in expand_slot(option.slot):
            meetings.append((day, start, end, building))
    meetings.sort(key=lambda event: (_DAYS_ORDER.index(event[0]), event[1]))
    total = 0
    for left, right in zip(meetings, meetings[1:]):
        if left[0] != right[0]:
            continue
        if left[3] and right[3]:
            minutes = DataStore.get_walking_minutes(left[3], right[3])
            if minutes is not None:
                total += int(minutes)
    return total


def _session_gap_count(indices: set[int], start: int, end: int) -> int:
    occupied = sorted(index for index in indices if start <= index <= end)
    return max(0, occupied[-1] - occupied[0] + 1 - len(occupied)) if occupied else 0


def _schedule_metrics(options: List[FacultyOption], lunch_enabled: bool) -> Dict[str, Any]:
    periods = _official_periods()
    index = {start: i for i, (start, _) in enumerate(periods)}
    events = []
    occupied: Dict[str, set[int]] = {}
    for option in options:
        for day, start, end, _ in expand_slot(option.slot):
            if start in index:
                i = index[start]
                events.append((day, i, _known_building(option.building)))
                occupied.setdefault(day, set()).add(i)
    events.sort()
    transitions = 0
    for day in _DAYS_ORDER:
        day_events = [e for e in events if e[0] == day]
        for (_, _, left), (_, _, right) in zip(day_events, day_events[1:]):
            if left and right and ((left == "AB02" and right in {"AB01", "AR", "LC"}) or (right == "AB02" and left in {"AB01", "AR", "LC"})):
                transitions += 1
    late = sum(len(periods) - 1 - i for _, i, _ in events)
    gaps_by_day = {
        day: _session_gap_count(occupied.get(day, set()), 0, 2)
             + _session_gap_count(occupied.get(day, set()), 3, 6)
        for day in _DAYS_ORDER
    }
    gaps = sum(gaps_by_day.values())
    isolated = sum(1 for slots in occupied.values() if len(slots) == 1)
    weekdays = sum(bool(occupied.get(day)) for day in _DAYS_ORDER[:5])
    lunch = 0
    if lunch_enabled:
        for slots in occupied.values():
            before, after = 2 in slots, 3 in slots
            lunch += int(before) + int(after) + int(before and after)
    first = {day: min(occupied[day]) for day in _DAYS_ORDER if occupied.get(day)}
    last = {day: max(occupied[day]) for day in _DAYS_ORDER if occupied.get(day)}
    return {"ab02": transitions, "late": late, "gaps": gaps, "gaps_by_day": gaps_by_day,
            "first": first, "last": last, "isolated": isolated, "weekdays": weekdays, "lunch": lunch}


def compute_score(selected: List[Tuple[Subject, FacultyOption]], prefs: PreferencesInput) -> TimetableScore:
    """Display diagnostics only; solver ranking uses separate lexicographic objectives."""
    options = [option for _, option in selected]
    values = _schedule_metrics(options, bool(prefs.mandatoryLunch))
    travel, known, unknown = _walking_metrics(options)
    mode = prefs.timePreference
    mode_penalty = (sum(values["last"].values()) if mode == "morning" else
                    sum(6 - index for index in values["first"].values()) if mode == "evening" else 0)
    preferred_day = (prefs.preferredFreeDay or "").strip().upper()[:3]
    preferred_day_penalty = int(bool(preferred_day and preferred_day in values["last"]))
    max_gap_penalty = 0
    if prefs.maxGap is not None:
        limit = max(0, int(prefs.maxGap))
        for day in _DAYS_ORDER:
            indices = {i for option in options for d, start, _, _ in expand_slot(option.slot)
                       if d == day for i, (period_start, _) in enumerate(_official_periods()) if start == period_start}
            for low, high in ((0, 2), (3, 6)):
                occupied = sorted(i for i in indices if low <= i <= high)
                for left, right in zip(occupied, occupied[1:]):
                    max_gap_penalty += max(0, right - left - 1 - limit) ** 2
    walking_penalty = _known_walking_minutes(options) if prefs.walkingPriority else 0
    display_penalty = (values["gaps"] * 20 + mode_penalty * 5
                       + preferred_day_penalty * 5 + max_gap_penalty * 3
                       + values["ab02"] * 2 + values["lunch"] * 2
                       + min(walking_penalty, 100))
    return TimetableScore(
        overall=round(100/(1+display_penalty), 2),
        teacherScore=-1.0, gapScore=float(max(0, 100-values["gaps"]*10)),
        travelScore=round(travel*100, 2) if travel is not None else None,
        travelKnownTransitions=known, travelUnknownTransitions=unknown,
        lunchScore=float(max(0, 100-values["lunch"]*25)), morningScore=0.0,
        difficultyScore=50.0, attendanceScore=50.0,
        preferenceMatch=float(max(0, 100-mode_penalty*10-preferred_day_penalty*10)), conflictCount=0,
        teacherDataAvailable=False, ab02Transitions=values["ab02"],
        lateClassPenalty=values["late"], internalGapPeriods=values["gaps"],
        isolatedDays=values["isolated"], lunchPenalty=values["lunch"],
        weekdaysCovered=values["weekdays"],
        timePreference=mode, timePreferencePenalty=mode_penalty,
        dayScholarPenalty=0, preferredFreeDayPenalty=preferred_day_penalty,
        maxGapPenalty=max_gap_penalty,
        walkingPenalty=walking_penalty,
        totalWeeklyGaps=values["gaps"], gapsByDay=values["gaps_by_day"],
        firstClassByDay={day: _official_periods()[index][0] for day, index in values["first"].items()},
        lastClassByDay={day: _official_periods()[index][1] for day, index in values["last"].items()},
        zeroGap=values["gaps"] == 0,
    )


def build_grid(selected: List[Tuple[Subject, FacultyOption]]) -> List[TimetableCell]:
    cells = []
    for subj, opt in selected:
        for d, ts, te, code in expand_slot(opt.slot):
            cells.append(TimetableCell(
                day=_DAY_DISPLAY.get(d, d),
                timeSlot=ts,
                slotCode=code,
                courseCode=subj.courseCode,
                courseName=subj.courseName,
                facultyName=opt.facultyName,
                venue=opt.venue,
                building=opt.building,
            ))
    return cells


def build_courses(selected: List[Tuple[Subject, FacultyOption]]) -> List[SelectedCourse]:
    """Build course list with full faculty data for display.

    Faculty names stay visible; no rating lookup or faculty score is returned.
    """
    courses = []
    for subj, opt in selected:
        courses.append(SelectedCourse(
            courseCode=subj.courseCode,
            courseName=subj.courseName,
            facultyName=opt.facultyName,
            slot=opt.slot,
            offeringId=opt.offeringId,
            componentType=opt.componentType,
            slots=list(opt.slots),
            seatState=opt.seatState,
            seatsAvailable=opt.seatsAvailable,
            availableSeats=opt.availableSeats,
            totalSeats=opt.totalSeats,
            classStatus=opt.classStatus,
            venue=opt.venue,
            building=opt.building,
            credits=subj.credits,
            overallRating=None, reviewCount=None, difficulty=None,
            attendanceLeniency=None, internalMarks=None, wouldTakeAgain=None,
            recommendedPercentage=None, lastUpdated=None, confidenceScore=None,
        ))
    return courses


# â”€â”€â”€ CP-SAT solution callback â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def optimize(inp: OptimizeInput) -> OptimizeResult:
    """Optimize complete schedules by sequential CP-SAT lexicographic objectives."""
    start_ms = int(time.monotonic() * 1000)
    prefs = inp.preferences
    mode = (prefs.mode or "LIVE_REGISTRATION").strip().upper()
    top_n = max(1, min(inp.topN, 20))
    budget_seconds = 20.0
    deadline = time.monotonic() + budget_seconds
    selection_map = prefs.selectedOfferings

    if not inp.subjects:
        return OptimizeResult(timetables=[], durationMs=0, feasibleCount=0, mode=mode,
                              infeasibleExplanation="No subjects provided for optimization.")

    selected_by_code: Dict[str, FacultyOption] = {}
    selection_errors: List[Dict[str, Any]] = []
    if selection_map is not None:
        by_code = {subject.courseCode.upper(): subject for subject in inp.subjects}
        for raw_code, offering_id in selection_map.items():
            code = str(raw_code).upper()
            subject = by_code.get(code)
            if subject is None:
                selection_errors.append({"courseCode": raw_code, "reason": "UNKNOWN_COURSE"})
                continue
            matches = [option for option in subject.options if option.offeringId == offering_id]
            if len(matches) != 1:
                selection_errors.append({"courseCode": subject.courseCode, "offeringId": offering_id,
                    "reason": "UNKNOWN_OFFERING" if not matches else "AMBIGUOUS_OFFERING"})
            else:
                selected_by_code[code] = matches[0]
    if selection_errors:
        return OptimizeResult(timetables=[], durationMs=0, feasibleCount=0, mode=mode,
            selectionValid=False, selectionErrors=selection_errors,
            infeasibleExplanation="One or more locked offerings could not be validated.")

    filtered: List[Subject] = []
    excluded: List[Dict[str, Any]] = []
    infeasible_courses: List[str] = []
    for subject in inp.subjects:
        locked = selected_by_code.get(subject.courseCode.upper())
        candidates = [locked] if locked is not None else subject.options
        eligible: List[FacultyOption] = []
        for option in candidates:
            reason = None
            atomic = option.slots or [part.strip().upper() for part in re.split(r"[+,/\s]+", option.slot) if part.strip()]
            try:
                expanded = expand_slot(option.slot)
                mapped_codes = [code for _, _, _, code in expanded]
            except ValueError as error:
                expanded = []
                mapped_codes = []
                slot_error = str(error)
            else:
                slot_error = ""
            if not option.facultyName or not option.facultyName.strip():
                reason = "Faculty name is missing."
            elif (option.slotVerificationStatus in ("CONTAINS_UNVERIFIED", "MISSING_OR_INVALID")
                  or not atomic or any(code not in DataStore.slot_times for code in atomic)
                  or not expanded or set(atomic) != set(mapped_codes)):
                reason = f"Offering has an unverified or invalid slot. {slot_error}".strip()
            elif prefs.timePreference == "evening" and any(start == "08:30" for _, start, _, _ in expanded):
                reason = "Evening mode excludes offerings containing an 08:30 AM class."
            elif mode == "LIVE_REGISTRATION" and (
                option.seatState in ("UNKNOWN", "FULL") or option.seatsAvailable is None or option.seatsAvailable <= 0
            ):
                reason = "Live registration requires a known positive available seat count."
            if reason:
                excluded.append({"courseCode": subject.courseCode, "offeringId": option.offeringId,
                    "facultyName": option.facultyName, "slot": option.slot, "reason": reason})
            else:
                eligible.append(option)
        if not eligible:
            infeasible_courses.append(subject.courseCode)
        else:
            filtered.append(subject.model_copy(update={"options": eligible}))
    if infeasible_courses:
        locked_codes = {code.upper() for code in selected_by_code}
        errors = [{"courseCode": code, "offeringId": selected_by_code[code.upper()].offeringId,
                   "reason": ("EVENING_0830_EXCLUDED" if prefs.timePreference == "evening" and any(
                       start == "08:30" for _, start, _, _ in expand_slot(selected_by_code[code.upper()].slot))
                       else "OFFERING_NOT_ELIGIBLE")}
                  for code in infeasible_courses if code.upper() in locked_codes]
        evening_excluded_courses = [code for code in infeasible_courses if any(
            item["courseCode"] == code and item["reason"] == "Evening mode excludes offerings containing an 08:30 AM class."
            for item in excluded)] if prefs.timePreference == "evening" else []
        specific_evening_message = bool(evening_excluded_courses)
        return OptimizeResult(timetables=[], durationMs=int(time.monotonic()*1000)-start_ms,
            feasibleCount=0, mode=mode,
            infeasibleExplanation=(
                f"Cannot schedule {', '.join(evening_excluded_courses)} in Evening mode because the eligible offerings contain an 08:30 AM class, which Evening mode excludes. Select another offering or change the time preference."
                if specific_evening_message else
                f"Cannot schedule timetable: required course(s) {', '.join(infeasible_courses)} have no available or verified offerings in {mode} mode."
            ),
            infeasibleCourses=infeasible_courses, excludedOfferings=excluded,
            selectionValid=False if selection_map is not None else None, selectionErrors=errors,
            optimizationOptimal=True, optimizationNote="Hard eligibility constraints proven infeasible.")

    model = cp_model.CpModel()
    periods = _official_periods()
    period_index = {start: i for i, (start, _) in enumerate(periods)}
    option_lists = [subject.options for subject in filtered]
    selected_literals: List[List[Any]] = []
    event_literals: List[Tuple[int, int, FacultyOption, Any]] = []
    occupancy_terms: Dict[Tuple[str, int], List[Any]] = {(day, i): [] for day in _DAYS_ORDER for i in range(len(periods))}
    for si, options in enumerate(option_lists):
        literals = [model.NewBoolVar(f"pick_{si}_{oi}") for oi in range(len(options))]
        model.AddExactlyOne(literals)
        selected_literals.append(literals)
        for oi, option in enumerate(options):
            for day, start, end, _ in expand_slot(option.slot):
                if start in period_index:
                    pi = period_index[start]
                    occupancy_terms[(day, pi)].append(literals[oi])
                    event_literals.append((si, pi, option, literals[oi]))

    # Hard clashes between distinct course offerings.
    for i in range(len(filtered)):
        for j in range(i + 1, len(filtered)):
            for oi, left in enumerate(option_lists[i]):
                for oj, right in enumerate(option_lists[j]):
                    if slots_clash(left.slot, right.slot):
                        model.AddBoolOr([selected_literals[i][oi].Not(), selected_literals[j][oj].Not()])

    occupied: Dict[Tuple[str, int], Any] = {}
    for key, terms in occupancy_terms.items():
        value = model.NewBoolVar(f"occupied_{key[0]}_{key[1]}")
        if terms:
            model.AddMaxEquality(value, terms)
        else:
            model.Add(value == 0)
        occupied[key] = value

    def conjunction(terms: List[Any], name: str) -> Any:
        result = model.NewBoolVar(name)
        model.AddBoolAnd(terms).OnlyEnforceIf(result)
        model.AddBoolOr([term.Not() for term in terms] + [result])
        return result

    ab02_terms: List[Any] = []
    walking_terms: List[Any] = []
    for a in range(len(event_literals)):
        for b in range(a + 1, len(event_literals)):
            si, first_pi, first_option, first_lit = event_literals[a]
            sj, second_pi, second_option, second_lit = event_literals[b]
            if si == sj or first_pi == second_pi:
                continue
            if first_pi < second_pi:
                pi, pj, left, right = first_pi, second_pi, first_option, second_option
                left_lit, right_lit = first_lit, second_lit
            else:
                pi, pj, left, right = second_pi, first_pi, second_option, first_option
                left_lit, right_lit = second_lit, first_lit
            for day in _DAYS_ORDER:
                left_meet = any(d == day and period_index.get(st) == pi for d, st, _, _ in expand_slot(left.slot))
                right_meet = any(d == day and period_index.get(st) == pj for d, st, _, _ in expand_slot(right.slot))
                if not (left_meet and right_meet):
                    continue
                between = [occupied[(day, k)] for k in range(pi + 1, pj)]
                lb, rb = _known_building(left.building), _known_building(right.building)
                travel = DataStore.get_walking_minutes(lb, rb) if lb and rb else None
                available = _clock_minutes(periods[pj][0]) - _clock_minutes(periods[pi][1])
                if travel is not None and travel > available:
                    model.AddBoolOr([left_lit.Not(), right_lit.Not()] + between)
                if prefs.walkingPriority and travel is not None:
                    walking_terms.append(int(round(travel * 10)) * conjunction([left_lit, right_lit] +
                        [term.Not() for term in between], f"walk_{si}_{pi}_{sj}_{pj}_{len(walking_terms)}"))
                if lb and rb and ((lb == "AB02" and rb in {"AB01", "AR", "LC"}) or
                                  (rb == "AB02" and lb in {"AB01", "AR", "LC"})):
                    ab02_terms.append(conjunction([left_lit, right_lit] +
                        [term.Not() for term in between], f"ab02_{si}_{pi}_{sj}_{pj}_{len(ab02_terms)}"))

    gap_terms = []
    max_gap_terms = []
    isolated_terms = []
    lunch_terms = []
    weekday_active = []
    afternoon_terms = []
    finish_terms = []
    evening_terms = []
    preferred_day_terms = []
    preferred_day = (prefs.preferredFreeDay or "").strip().upper()[:3]
    max_gap = max(0, int(prefs.maxGap if prefs.maxGap is not None else 2))
    day_last_literals: Dict[str, List[Tuple[int, Any]]] = {}
    day_first_literals: Dict[str, List[Tuple[int, Any]]] = {}
    for day in _DAYS_ORDER:
        day_occ = [occupied[(day, i)] for i in range(len(periods))]
        for session_start, session_end in ((0, 2), (3, 6)):
            for i in range(session_start, session_end + 1):
                for j in range(i + 1, session_end + 1):
                    segment = [day_occ[i], day_occ[j]] + [day_occ[k].Not() for k in range(i + 1, j)]
                    gap = conjunction(segment, f"gap_{day}_{i}_{j}")
                    gap_terms.append((j - i - 1) * gap)
                    if j - i - 1 > max_gap:
                        max_gap_terms.append(((j - i - 1 - max_gap) ** 2) * gap)
        active = model.NewBoolVar(f"active_{day}")
        model.AddMaxEquality(active, day_occ)
        if day in _DAYS_ORDER[:5]:
            weekday_active.append(active)
        if preferred_day and day == preferred_day:
            preferred_day_terms.append(active)

        last_for_day = []
        first_for_day = []
        for i in range(len(periods)):
            last = conjunction([day_occ[i]] + [day_occ[k].Not() for k in range(i + 1, len(periods))], f"last_{day}_{i}")
            first = conjunction([day_occ[i]] + [day_occ[k].Not() for k in range(0, i)], f"first_{day}_{i}")
            last_for_day.append((i, last))
            first_for_day.append((i, first))
        day_last_literals[day] = last_for_day
        day_first_literals[day] = first_for_day
        if prefs.timePreference == "morning":
            afternoon_terms.extend(day_occ[i] for i in range(3, len(periods)))
            finish_terms.extend(i * literal for i, literal in last_for_day)
        elif prefs.timePreference == "evening":
            evening_terms.extend((len(periods) - 1 - i) * literal for i, literal in first_for_day)
        single = model.NewBoolVar(f"isolated_{day}")
        model.Add(sum(day_occ) == 1).OnlyEnforceIf(single)
        model.Add(sum(day_occ) != 1).OnlyEnforceIf(single.Not())
        isolated_terms.append(single)
        if prefs.mandatoryLunch:
            lunch_terms.extend([day_occ[2], day_occ[3]])
            lunch_terms.append(conjunction([day_occ[2], day_occ[3]], f"lunch_pair_{day}"))

    objectives = [("weekly continuity", sum(gap_terms))]
    if prefs.timePreference == "morning":
        objectives.extend([
            ("morning afternoon-period count", sum(afternoon_terms)),
            ("morning daily finish time", sum(finish_terms)),
        ])
    elif prefs.timePreference == "evening":
        objectives.append(("evening later-start preference", sum(evening_terms)))
    if preferred_day:
        objectives.append(("preferred day off", sum(preferred_day_terms)))
    objectives.extend([
        ("maximum internal gap preference", sum(max_gap_terms)),
        ("known walking time", sum(walking_terms)),
        ("AB02 transition count", sum(ab02_terms)),
        ("isolated days", sum(isolated_terms)),
        ("lunch occupancy", sum(lunch_terms)),
        ("weekday coverage", 5 - sum(weekday_active)),
    ])
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 0
    incumbent: Optional[Tuple[List[Tuple[Subject, FacultyOption]], TimetableScore]] = None
    best_prefix_model = None
    all_stages_optimal = True
    note = None
    continuity_optimum: Optional[int] = None
    for label, objective in objectives:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            all_stages_optimal = False
            note = f"Time limit reached before proving the {label} objective."
            break
        solver.parameters.max_time_in_seconds = remaining
        model.Minimize(objective)
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            if status == cp_model.INFEASIBLE:
                conflicts: List[Dict[str, Any]] = []
                locked = [(subject, selected_by_code[subject.courseCode.upper()])
                          for subject in inp.subjects if subject.courseCode.upper() in selected_by_code]
                for index, (left_subject, left_option) in enumerate(locked):
                    for right_subject, right_option in locked[index + 1:]:
                        if slots_clash(left_option.slot, right_option.slot):
                            left_slots = left_option.slots or left_option.slot.split("+")
                            right_slots = right_option.slots or right_option.slot.split("+")
                            conflicts.append({"courseCodes": [left_subject.courseCode, right_subject.courseCode],
                                "offeringIds": [left_option.offeringId, right_option.offeringId],
                                "slots": sorted(set(left_slots).intersection(right_slots)), "reason": "SLOT_CLASH"})
                return OptimizeResult(timetables=[], durationMs=int(time.monotonic()*1000)-start_ms,
                    feasibleCount=0, mode=mode, infeasibleExplanation="No complete timetable satisfies the hard scheduling and travel constraints.",
                    excludedOfferings=excluded, selectionValid=(False if conflicts else (True if selection_map is not None else None)),
                    selectionConflicts=conflicts, optimizationOptimal=True, optimizationNote="Hard constraints proven infeasible.")
            all_stages_optimal = False
            note = f"Optimization incomplete while solving {label}; no lower-priority policy relaxation was applied."
            break
        chosen = [(filtered[i], option_lists[i][next(j for j, lit in enumerate(lits) if solver.Value(lit))])
                  for i, lits in enumerate(selected_literals)]
        incumbent = (chosen, compute_score(chosen, prefs))
        if status != cp_model.OPTIMAL:
            all_stages_optimal = False
            note = f"Time limit reached before proving the {label} objective optimum."
            break
        optimum = int(round(solver.ObjectiveValue()))
        if label == "weekly continuity":
            continuity_optimum = optimum
        model.Add(objective == optimum)
        model.ClearObjective()
        mode_stage_finished = (label == "morning daily finish time" if prefs.timePreference == "morning" else
                               label == "evening later-start preference" if prefs.timePreference == "evening" else
                               label == "weekly continuity")
        if mode_stage_finished:
            best_prefix_model = model.Clone()

    if incumbent is None:
        return OptimizeResult(timetables=[], durationMs=int(time.monotonic()*1000)-start_ms,
            feasibleCount=0, mode=mode, infeasibleExplanation=note or "Optimization did not find a complete timetable.",
            excludedOfferings=excluded, optimizationOptimal=False, optimizationNote=note)

    # Enumeration uses the fixed lexicographic optimum. Reuse a compact callback over the one-hot variables.
    class Collector(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__(); self.visited = 0; self.solutions = []
        def on_solution_callback(self):
            chosen = [(filtered[i], option_lists[i][next(j for j, lit in enumerate(selected_literals[i]) if self.Value(lit))])
                      for i in range(len(filtered))]
            signature = tuple((subject.courseCode, repr((option.offeringId, option.facultyName, option.slot,
                tuple(option.slots), option.venue, option.building, option.componentType, option.seatState,
                option.seatsAvailable, option.availableSeats, option.totalSeats, option.classStatus)))
                for subject, option in chosen)
            if any(existing[2] == signature for existing in self.solutions):
                return
            self.visited += 1
            score = compute_score(chosen, prefs)
            self.solutions.append((chosen, score, signature))
            self.solutions.sort(key=lambda item: (item[1].preferredFreeDayPenalty,
                item[1].maxGapPenalty, item[1].walkingPenalty,
                item[1].ab02Transitions, item[1].isolatedDays, item[1].lunchPenalty,
                5-item[1].weekdaysCovered,
                tuple((subject.courseCode, option.offeringId or "") for subject, option in item[0])))
            self.solutions = self.solutions[:top_n]
    collector = Collector()
    enum_status = cp_model.UNKNOWN
    remaining = deadline - time.monotonic()
    if best_prefix_model is not None and remaining > 0:
        tier_literals = [[best_prefix_model.GetBoolVarFromProtoIndex(lit.Index()) for lit in group]
                         for group in selected_literals]
        # The collector uses the original variables only for callback identity, so
        # bind it to the equivalent literals in the cloned minimum-AB02 model.
        original_literals = selected_literals
        selected_literals = tier_literals
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.enumerate_all_solutions = True
        enum_status = solver.Solve(best_prefix_model, collector)
        selected_literals = original_literals
    else:
        fallback_signature = tuple((subject.courseCode, repr((option.offeringId, option.facultyName, option.slot,
            tuple(option.slots), option.venue, option.building, option.componentType, option.seatState,
            option.seatsAvailable, option.availableSeats, option.totalSeats, option.classStatus)))
            for subject, option in incumbent[0])
        collector.solutions = [(incumbent[0], incumbent[1], fallback_signature)]
        collector.visited = 1
    enumeration_complete = enum_status == cp_model.OPTIMAL
    if enumeration_complete and best_prefix_model is not None:
        # Exhaustive ranking of the proven continuity/time tier also proves
        # every later lexicographic objective, even if a staged solve timed out.
        all_stages_optimal = True
        note = None
    elif not enumeration_complete:
        if best_prefix_model is None:
            note = f"{note or 'The best continuity/time tier was not proven; the returned feasible schedule may not be globally optimal.'} Alternative enumeration did not complete; optimization is incomplete."
        else:
            note = "The best proven continuity/time tier is fixed, but enumeration was interrupted; lower-priority ranking and alternatives may be incomplete."

    # Preserve the fully optimized incumbent even if tier enumeration ended early.
    incumbent_signature = tuple((subject.courseCode, repr((option.offeringId, option.facultyName, option.slot,
        tuple(option.slots), option.venue, option.building, option.componentType, option.seatState,
        option.seatsAvailable, option.availableSeats, option.totalSeats, option.classStatus)))
        for subject, option in incumbent[0])
    if not any(item[2] == incumbent_signature for item in collector.solutions):
        collector.solutions.append((incumbent[0], incumbent[1], incumbent_signature))
    collector.solutions.sort(key=lambda item: (item[1].preferredFreeDayPenalty,
        item[1].maxGapPenalty, item[1].walkingPenalty,
        item[1].ab02Transitions, item[1].isolatedDays, item[1].lunchPenalty,
        5-item[1].weekdaysCovered, item[2]))
    collector.solutions = collector.solutions[:top_n]

    timetables = []
    validated_count = 0
    for chosen, score, _ in collector.solutions:
        candidate = RankedTimetable(rank=len(timetables)+1, score=score,
            grid=build_grid(chosen), courses=build_courses(chosen))
        if _schedule_final_valid(candidate, inp):
            validated_count += 1
            timetables.append(candidate)
    if not timetables:
        return OptimizeResult(timetables=[], durationMs=int(time.monotonic()*1000)-start_ms,
            feasibleCount=collector.visited, mode=mode,
            infeasibleExplanation="No candidate timetable passed independent validation.",
            excludedOfferings=excluded, optimizationOptimal=False, optimizationNote=note)
    if continuity_optimum is not None and continuity_optimum > 0 and note is None:
        note = (f"No zero-gap timetable is feasible with the selected courses, eligible offerings, and hard constraints. "
                f"These options have the proven minimum of {continuity_optimum} weekly internal gap(s).")
    returned_meetings = [meeting for timetable in timetables for course in timetable.courses
                         for meeting in expand_slot(course.slot)]
    lunch_note = None
    if prefs.mandatoryLunch and any(start in ("11:40", "13:15") for _, start, _, _ in returned_meetings):
        lunch_note = "Returned alternatives use an 11:40 AM or 1:15 PM class because the lunch preference is soft."
        paired_day = any(
            {"11:40", "13:15"}.issubset({start for course in timetable.courses
                for day, start, _, _ in expand_slot(course.slot) if day == target_day})
            for timetable in timetables for target_day in _DAYS_ORDER
        )
        if paired_day:
            lunch_note += " Some returned alternatives also use 11:40 AM on that day."
    policy_fallback_note = None
    if prefs.timePreference == "morning" and any(start >= "13:15" for _, start, _, _ in returned_meetings):
        policy_fallback_note = "Some returned Morning alternatives include post-lunch classes; alternatives are ranked by fewer afternoon periods, then earlier daily finishes."
    elif prefs.timePreference == "evening" and any(start < "13:15" for _, start, _, _ in returned_meetings):
        policy_fallback_note = "Some returned Evening alternatives start before 1:15 PM; Evening mode favors later starts among eligible schedules, and 08:30 AM classes are excluded."
    return OptimizeResult(timetables=timetables, durationMs=int(time.monotonic()*1000)-start_ms,
        feasibleCount=collector.visited, mode=mode, excludedOfferings=excluded,
        selectionValid=True if selection_map is not None else None,
        lunchPreferenceNote=lunch_note, policyFallbackNote=policy_fallback_note,
        optimizationOptimal=all_stages_optimal and enumeration_complete,
        optimizationNote=note, enumerationComplete=enumeration_complete)


def _schedule_final_valid(timetable: RankedTimetable, inp: OptimizeInput) -> bool:
    """Independently verify completeness, exact offerings, seats, clashes and known travel."""
    mode = (inp.preferences.mode or "LIVE_REGISTRATION").upper()
    expected = {subject.courseCode.upper(): subject for subject in inp.subjects}
    actual = [course.courseCode.upper() for course in timetable.courses]
    if len(actual) != len(set(actual)) or set(actual) != set(expected):
        return False
    locks = {str(code).upper(): offering_id for code, offering_id in (inp.preferences.selectedOfferings or {}).items()}
    if any(code not in expected for code in locks):
        return False
    chosen_options = []
    for course in timetable.courses:
        subject = expected[course.courseCode.upper()]
        matches = [option for option in subject.options if option.offeringId == course.offeringId] if course.offeringId else [
            option for option in subject.options if option.slot == course.slot and option.facultyName == course.facultyName]
        if len(matches) != 1:
            return False
        option = matches[0]
        if locks.get(course.courseCode.upper()) is not None and course.offeringId != locks[course.courseCode.upper()]:
            return False
        if (course.facultyName != option.facultyName or course.slot != option.slot or course.slots != option.slots
            or course.venue != option.venue or course.building != option.building
            or course.componentType != option.componentType or course.seatState != option.seatState
            or course.seatsAvailable != option.seatsAvailable or course.availableSeats != option.availableSeats
            or course.totalSeats != option.totalSeats or course.classStatus != option.classStatus):
            return False
        if option.slotVerificationStatus in ("CONTAINS_UNVERIFIED", "MISSING_OR_INVALID"):
            return False
        atomic = option.slots or [part.strip().upper() for part in re.split(r"[+,/\s]+", option.slot) if part.strip()]
        try:
            expanded = expand_slot(option.slot)
        except ValueError:
            return False
        mapped_codes = [code for _, _, _, code in expanded]
        if (not atomic or any(code not in DataStore.slot_times for code in atomic) or not expanded
                or len(atomic) != len(set(atomic)) or set(atomic) != set(mapped_codes)):
            return False
        if mode == "LIVE_REGISTRATION" and (option.seatState in ("UNKNOWN", "FULL")
                or option.seatsAvailable is None or option.seatsAvailable <= 0):
            return False
        if inp.preferences.timePreference == "evening" and any(start == "08:30" for _, start, _, _ in expanded):
            return False
        chosen_options.append((course, option))
    for i, (_, left) in enumerate(chosen_options):
        for _, right in chosen_options[i+1:]:
            if slots_clash(left.slot, right.slot):
                return False
    meetings = []
    for course, option in chosen_options:
        for day, start, end, _ in expand_slot(option.slot):
            meetings.append((day, _clock_minutes(start), _clock_minutes(end),
                             _known_building(option.building), course.courseCode))
    meetings.sort(key=lambda item: (item[0], item[1]))
    # Sorted adjacent events have no intervening class. Empty official periods
    # do not waive a known route check; an actual meeting would be adjacent here.
    for previous, current in zip(meetings, meetings[1:]):
        if previous[0] != current[0] or previous[4] == current[4]:
            continue
        left, right = previous[3], current[3]
        if left and right:
            required = DataStore.get_walking_minutes(left, right)
            available = current[1] - previous[2]
            if required is not None and required > available:
                return False
    recomputed = compute_score([(expected[course.courseCode.upper()], option)
                                for course, option in chosen_options], inp.preferences)
    reported = timetable.score
    for field in ("totalWeeklyGaps", "gapsByDay", "firstClassByDay", "lastClassByDay",
                  "timePreference", "timePreferencePenalty", "dayScholarPenalty",
                  "preferredFreeDayPenalty", "maxGapPenalty", "lunchPenalty", "zeroGap"):
        if getattr(reported, field) != getattr(recomputed, field):
            return False
    return True
