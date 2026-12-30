# Timetable optimization behavior

## Hard constraints

- Every requested course receives exactly one eligible offering.
- Every selected offering must have a faculty identity and a confirmed, exact slot mapping. Every atomic slot in a combined offering is expanded into its own weekly meeting; unknown or ambiguous slot codes are rejected with a specific reason.
- Selected offerings reserve every mapped day and period. No overlapping course meetings are allowed.
- `LIVE_REGISTRATION` requires a known positive seat count. `PLANNING` retains full and unknown-seat offerings.
- A supplied `selectedOfferings` entry fixes that course to the exact offering ID and metadata. A mode eligibility failure is reported; another section is never substituted.
- Evening mode excludes every offering whose expanded weekly meetings include period 1 (08:30 AM), including composite offerings. The independent validator enforces the same rule.
- A known building travel duration must fit between consecutive same-day classes. Unknown buildings and routes stay unknown and do not invent a distance.
- Every returned timetable is independently checked for complete course coverage, exact offering identity and metadata, mapping, seats, clashes, and known travel.

Preferences never override a hard constraint. Faculty ratings do not affect eligibility or ranking.

## Authoritative slot map and lunch

`backend/data/slots.csv` is the only slot map. The backend optimizer, independent validator, and frontend timetable display consume its parsed rows; the frontend uses `GET /api/slots`. The seven teaching periods follow the CSV order. Lunch lies between periods 3 and 4 and is not a teaching period or a continuity gap.

Each day is evaluated as two independent sessions: periods 1–3 and periods 4–7. For each nonempty session, internal idle gaps are `last - first + 1 - occupied`. Empty periods before the first or after the last meeting do not count. A day with no classes has zero gaps. Thus periods 3 and 4 on the same day have zero gaps between them.

## Lexicographic optimization

CP-SAT solves integer objectives in order and fixes each proven optimum before moving to the next. A lower priority cannot trade away a continuity improvement:

1. **Weekly internal gaps**, summed over the morning and afternoon sessions.
2. **Selected class-time preference**: Morning first minimizes the number of occupied periods 4–7 across active teaching days, then minimizes the sum of each active day final occupied period. Evening first applies its period-1 hard exclusion, then minimizes `6 - first occupied period`; Balanced applies no early/late objective.
3. **Preferred day off**, only when a weekday is selected.
4. **Maximum gap preference**: among schedules tied on total gaps, penalizes internal gaps above the chosen maximum. It is soft.
5. **Known walking time**, when `walkingPriority` is enabled; only mapped distances are considered.
6. AB02 transitions, isolated teaching days, optional lunch occupancy, then weekday coverage.

The legacy `dayScholar` request field is accepted for compatibility but is ignored. It has no effect on Morning, Evening, or Balanced optimization, and the compatibility score field `dayScholarPenalty` is always zero.

The “Keep the lunch period free” setting remains a soft preference: it reduces use of 11:40 and 13:15 periods, with an additional cost when both occur on one day. Lunch is never a hard prohibition. If no zero-gap schedule exists, the solver keeps the minimum-gap valid tier and returns it.

## Proof and alternatives

The optimizer uses one CP-SAT Boolean per candidate offering and exactly-one constraints per required course. It explores weekly combinations, applies hard clashes and known travel constraints, and then fixes the proven minimum gap and selected-time-preference tiers before enumerating alternatives. It ranks alternatives in that tier by the remaining preferences and a stable offering signature. Manual locks remain fixed in every alternative.

All CP-SAT stages share one absolute 20-second deadline, including alternative enumeration. An objective value is fixed only after that stage returns `OPTIMAL`. A `FEASIBLE` result retains and independently validates its incumbent, stops lower-priority stages, and never fixes that unproven value. In particular, an incomplete first continuity stage does not become a proven minimum-gap constraint. The second-stage optimum is fixed only after it is proven, so later objectives cannot worsen either proven tier.

For a nonempty result, `optimizationOptimal` is true only when all ranked preference tiers are proven and alternative enumeration completes. If a lower-priority solve is interrupted, exhaustive enumeration of the fully proven continuity/time tier can still establish the remaining preference ranking. False means the returned timetable is feasible but its global optimality is unproven. An empty result with `optimizationOptimal: true` and a hard-constraint explanation is proven infeasible; an empty result with `optimizationOptimal: false` and an incomplete note is unknown or interrupted, not proven infeasible. The response does not expose a separate raw CP-SAT status enum. `enumerationComplete` reports whether the restricted alternative tier was fully enumerated. `feasibleCount` counts complete assignments visited by the enumeration callback, not the total possible feasible schedule count or only the returned top-N.

The returned score fields are presentation diagnostics. In particular, `overall` is not a weighted substitute for the lexicographic CP-SAT ranking and does not decide feasibility or schedule order.

## Actual code flow

```mermaid
flowchart TD
  A[Frontend posts courses, preferences, and partial locks] --> B[API forwards request to Python optimizer]
  B --> C[Validate faculty, exact slot map, lock identity, and seat mode]
  C --> D[One Boolean choice per eligible offering; exactly one per course]
  D --> E[Hard overlap and known consecutive-travel constraints]
  E --> F[Minimize morning and afternoon internal gaps]
  F --> G{Gap stage OPTIMAL?}
  G -->|OPTIMAL| H[Fix proven gap optimum]
  G -->|FEASIBLE| X[Return validated incumbent as incomplete; do not fix gap value]
  H --> I[Morning: minimize afternoon occupancy, then daily finish; Evening: later start; Balanced: no time objective]
  I --> J{Selected time stage OPTIMAL?}
  J -->|OPTIMAL| K[Fix proven time-preference optimum]
  J -->|FEASIBLE| Y[Return validated incumbent; keep proven continuity tier]
  K --> L[Apply remaining enabled soft preferences lexicographically]
  L --> M[Enumerate and rank alternatives in the best proven prefix]
  M --> N[Independently validate exact offerings, times, seats, clashes, and travel]
  N --> O[Return schedules and proof status]
```

## Limits

Walking preference and hard travel checks use only known routes in `backend/data/buildings.csv`. Unknown mappings are not treated as zero travel. No global travel optimum is claimed. A no-gap explanation is not inferred from an incomplete search; the response reports the achieved gap count and solver proof status.
