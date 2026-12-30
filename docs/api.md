# FFCS OS — REST API Reference

Base URL: `http://localhost:8080/api`

All requests and responses use `application/json`.

---

## Health

### `GET /healthz`
Returns server status.

**Response 200**
```json
{ "status": "ok", "service": "ffcs-os-api", "timestamp": "2026-08-01T12:00:00.000Z" }
```

---

## Parse

### `POST /parse`
Validates and normalises the JSON array extracted from VTOP by the browser extension.

**Request body**
```json
{ "rawData": "[{ \"courseCode\": \"CSE1001\", ... }]" }
```

**Response 200**
```json
{
  "subjects": [
    {
      "courseCode": "CSE1001",
      "courseName": "Engineering Mathematics",
      "category": "TH",
      "credits": 4,
      "courseType": "Theory",
      "options": [
        {
          "facultyName": "Anil Kumar Sharma",
          "slot": "A1+TA1",
          "venue": "SJT-304",
          "building": "SJT",
          "seatsAvailable": 20,
          "totalSeats": 70,
          "classStatus": "Open",
          "courseType": "TH"
        }
      ]
    }
  ],
  "errors": [],
  "warnings": ["CSE2001: 1 option(s) skipped — no seats available"]
}
```

---

> Phase 1.2: Faculty rating preferences are deprecated and ignored by timetable optimization. Use `preferences.mode` (`PLANNING` or `LIVE_REGISTRATION`). Faculty names remain in results; ratings are not used to rank schedules.

#### Student-selected offerings

`POST /optimize` also accepts an optional `preferences.selectedOfferings` map keyed by course code. Each supplied value must be the exact `offeringId` from the parsed subject options. The parser preserves an imported ID or generates the extension's canonical composite identity when the import has none. A supplied entry locks that course to the exact offering while courses omitted from the map remain available for timetable alternatives. Omit the map (or send an empty map) to explore all offerings. Every locked offering is checked by the normal slot and seat validation; it is never silently replaced if it is ineligible. The frontend's complete-timetable validation and save operation still require one selection for every requested course.

```json
{
  "preferences": {
    "mode": "PLANNING",
    "selectedOfferings": {
      "CSE1001": "[\"CSE1001\",\"THEORY\",[\"A11\"],\"FACULTY A\",\"AB01-101\"]"
    }
  }
}
```

The response adds `selectionValid`, `selectionErrors`, and `selectionConflicts`. Unknown/ambiguous IDs and ineligible locked offerings return structured errors. A conflict includes both course codes, offering IDs, conflicting atomic slots, and `reason: "SLOT_CLASH"`. Each returned timetable preserves the exact identity and metadata of every locked offering, while unlocked courses can vary across alternatives.

## Optimize

### `POST /optimize`
Runs the CP-SAT optimizer and returns top-N ranked timetables.

**Request body**
```json
{
  "subjects": [ /* array of Subject objects from /parse */ ],
  "preferences": {
    "mode": "PLANNING",
    "mandatoryLunch": true,
    "selectedOfferings": { "CSE1001": "offering-id" }
  },
  "topN": 20
}
```

**Response 200**
```json
{
  "timetables": [
    {
      "rank": 1,
      "score": {
        "overall": 87.4,
        "teacherScore": -1.0,
        "gapScore": 85.0,
        "travelScore": 78.0,
        "difficulty": 2.8,
        "attendance": 82.5,
        "morningScore": 90.0,
        "conflictCount": 0
      },
      "courses": [
        {
          "courseCode": "CSE1001",
          "courseName": "Engineering Mathematics",
          "facultyName": "Anil Kumar Sharma",
          "slot": "A1+TA1",
          "venue": "SJT-304",
          "building": "SJT",
          "credits": 4,
          "rating": null,
          "difficulty": 2.5,
          "attendance": 85.0
        }
      ],
      "grid": [
        {
          "day": "Monday",
          "timeSlot": "08:30–10:05",
          "slotCode": "A1",
          "courseCode": "CSE1001",
          "courseName": "Engineering Mathematics",
          "facultyName": "Anil Kumar Sharma",
          "venue": "SJT-304",
          "building": "SJT"
        }
      ]
    }
  ],
  "durationMs": 1240,
  "feasibleCount": 48
}
```

**Notes:**
- Runs deterministic CP-SAT sequential optimization within a 20-second search budget
- Fixes each proven objective optimum before optimizing the next; topN returns distinct hard-feasible schedules ranked by the complete lexicographic preference order, including alternatives outside the best soft-preference tier
- Reports optimizationOptimal, enumerationComplete, and optimizationNote when proof or alternative enumeration is incomplete
- feasibleCount counts distinct complete assignments seen during enumeration plus a proven-stage incumbent if it was not enumerated; it is the total only when enumerationComplete is true

---

## Preferences

### `GET /preferences`
Returns the stored preferences object. If a user has no saved value for a field, the defaults in the table below are returned; existing per-user values continue to override those defaults.

### `PUT /preferences`
Saves preferences. Body: same `PreferencesInput` schema as the `preferences` field in `/optimize`.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| mode | PLANNING or LIVE_REGISTRATION | LIVE_REGISTRATION | Planning retains full or unknown-seat offers; Live requires known positive seats. |
| timePreference | morning, evening, balanced | balanced | Applied after weekly continuity. Morning lexicographically minimizes occupied afternoon periods, then daily finish periods. Evening excludes any offering containing an 08:30 AM meeting, then prefers later first classes. Balanced adds no early/late objective. |
| selectedOfferings | object or null | null | Optional partial course-code to exact-offering-ID map. Locked offers cannot be substituted. |
| preferredFreeDay | weekday or null | null | Soft preference; only applied when a weekday is selected. |
| dayScholar | boolean | null | Legacy compatibility input only. It is ignored by optimization and stripped when preferences are saved or returned by `GET /preferences`; the score's legacy `dayScholarPenalty` field remains zero for response compatibility. |
| maxGap | non-negative integer or null | 2 | Soft preference for keeping internal session gaps within this size. |
| walkingPriority | boolean or null | true | Softly minimizes known mapped walking time. Unknown routes remain unknown. |
| mandatoryLunch | boolean or null | true | Legacy field name for the soft lunch preference; never a hard prohibition. |
| maxClassesPerDay | number or null | 6 | Retained for compatibility; not enforced by the current optimizer. |
| avoidEarlyMorning, avoidSaturday | boolean or null | false/null | Accepted for compatibility; not separate objectives in the current optimizer. |
| teacherPriority, prioritizeDifficulty, prioritizeAttendance | deprecated | n/a | Accepted for compatibility; ignored by the optimizer. |

The solver minimizes internal weekly gaps first, separating periods 1–3 from 4–7 so lunch does not count as a gap. Morning mode then minimizes occupied afternoon periods and daily finish periods; Evening mode excludes offerings with any 08:30 AM component, then prefers later starts. Enabled additional preferences follow lexicographically. `/slots` serves the frontend timetable from `backend/data/slots.csv`. After optimization, the solver enumerates hard-feasible assignments and ranks them by the same objective order. `optimizationOptimal`, `enumerationComplete`, and `optimizationNote` expose proof and timeout status. When enumeration completes, `feasibleCount` is the total distinct hard-feasible combinations; otherwise it reports the distinct combinations encountered plus any missing staged incumbent. See [OPTIMIZATION_FLOW.md](OPTIMIZATION_FLOW.md) for exact order and semantics.
## Timetables (Saved)

### `GET /timetables`
Returns list of saved timetables (without `grid` for brevity).

### `POST /timetables`
Save a timetable only after the API reparses the imported source JSON and reruns the optimizer with the complete exact-offering selection. Client-supplied scores, courses, grids, validation flags, and timestamps are ignored. Invalid selections return `422` and are not persisted. Body:
```json
{
  "name": "My Best Schedule",
  "notes": "Free Wednesday!",
  "rawData": "{\"schemaVersion\":\"1.5.0\",\"courses\":[...]}",
  "preferences": { "mode": "PLANNING" },
  "courseCodes": ["CSE1001", "MAT1001"],
  "selectedOfferings": {
    "CSE1001": "<exact offeringId>",
    "MAT1001": "<exact offeringId>"
  }
}
```

The response contains canonical timetable course details, score, and grid computed by the server. The source JSON is the import trust boundary; the API cannot independently verify that a user-provided export is authentic VTOP data.

### `GET /timetables/:id`
Returns full timetable including `grid`.

### `DELETE /timetables/:id`
Deletes a timetable. Returns `204 No Content`.

---

## History

### `GET /history`
Returns past optimization runs (most recent first, up to 50 entries, without the full subjects/preferences payload).

---

## Reference Data

### `GET /faculty/search?q=<query>`
Fuzzy-searches the bundled `faculty_ratings.csv`. Returns matching faculty with rating, difficulty, attendance, internalMarks, and building info.

### `GET /slots`
Returns the 42 official slot definitions loaded from `backend/data/slots.csv`. The frontend timetable view uses this response so the slot mapping has one source.
### `GET /buildings`
Returns campus buildings with walking penalty scores.

### `GET /stats`
Returns dashboard summary:
```json
{
  "savedTimetables": 3,
  "totalOptimizations": 12,
  "avgScore": 84,
  "lastOptimization": "2026-08-01T10:30:00.000Z"
}
```
