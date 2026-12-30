# Lunch preference

The timetable builder’s **Keep the lunch period free** control enables a soft preference.

Lunch is between official teaching periods 3 and 4. The continuity objective calculates the morning session (periods 1–3) and afternoon session (periods 4–7) separately, so lunch never contributes an idle-gap penalty. The lunch preference can favor leaving the 11:40 and 13:15 periods unused, with an extra penalty when both are used on one day. It never makes an offering ineligible or rejects an otherwise valid schedule.

Continuity is optimized before the selected Morning, Evening, or Balanced time preference. Lunch is applied after those priorities and cannot make a schedule with more internal weekly gaps outrank one with fewer. See [OPTIMIZATION_FLOW.md](OPTIMIZATION_FLOW.md) for the complete order and timeout behavior.
