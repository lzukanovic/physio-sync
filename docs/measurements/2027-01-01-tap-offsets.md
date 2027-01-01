# Tap offsets and the BITalino start time, 2027-01-01

Six takes with BITalino and Tobii, the PPG clip tapped on the glasses frame five times after
each of two cues. Question: is the first BITalino sample better placed at `t_start` (lower
bound) or at the earliest time the arrivals allow (upper bound)?

**Result: favours the upper bound, not conclusive.** If a bound were right, the tap offset
would be the same in every take. It varies less with the upper bound (standard deviation
7.0 ms, against 12.2 ms), for every detection setting tried. Without take `622679db`, which
has the largest distance between the bounds, it does not (7.4 against 6.7 ms).

- The offset itself does not show which bound is right: the PPG reacts to light and can drop
  before the clip touches the frame.
- Weak taps are excluded because their start in the accelerometer is uncertain. Steps of
  1 to 3 m/s² can also be movements that are not taps, as in `39675397`, where all ten taps
  were found besides the two listed.

Output of `python docs/measurements/tap_offsets.py DATA_ROOT 2e79b7a0 39675397 3c73370e
622679db 125fb5b5 c28a5da8`:

```
Settings: step starts above 1 m/s2 and reaches 3 m/s2; steps within 0.5 s are one; PPG at or below 5 within 150 ms; upper bound from the first 60 s of arrivals.

take      distance (whole take)  taps  lower: median (range)     upper: median (range)
2e79b7a0   41.6 ms ( 41.6)       9/10   -35.3 (-75 to +10)     +6.3 (-34 to +52)
39675397   45.9 ms ( 39.6)      10/10   -49.0 (-68 to +12)     -3.1 (-22 to +58)
3c73370e   58.5 ms ( 58.5)       6/10   -47.4 (-60 to +8)    +11.1 (-1 to +67)
622679db   68.5 ms ( 68.5)       8/10   -69.0 (-78 to -58)     -0.5 (-9 to +10)
125fb5b5   44.8 ms ( 44.8)      10/10   -47.2 (-64 to -3)     -2.4 (-19 to +42)
c28a5da8   49.1 ms ( 49.1)       8/10   -36.2 (-64 to +59)    +12.8 (-15 to +108)

Excluded (times in s from the first BITalino sample):
  2e79b7a0 first cue, 15.15 s, step 5.6: PPG not at 0 within 150 ms, first at +249 ms
  39675397 second cue, 1747.43 s, step 1.6: step only 1.6 m/s2
  39675397 second cue, 1754.21 s, step 1.9: step only 1.9 m/s2
  3c73370e first cue, 13.06 s, step 1.1: step only 1.1 m/s2
  3c73370e second cue, 34.00 s, step 2.3: step only 2.3 m/s2
  3c73370e second cue, 40.45 s, step 1.0: step only 1.0 m/s2
  3c73370e second cue, 43.74 s, step 1.2: step only 1.2 m/s2
  622679db first cue, 3.98 s, step 2.0: step only 2.0 m/s2
  622679db first cue, 8.20 s, step 1.5: step only 1.5 m/s2
  c28a5da8 first cue, 8.18 s, step 2.6: step only 2.6 m/s2
  c28a5da8 first cue, 12.61 s, step 2.9: step only 2.9 m/s2

Spread between takes (standard deviation of the medians):
  peak 3, start 1, PPG <= 5, within 150 ms: lower 12.2, upper 7.0 ms; upper smaller in 93% of resamplings
  peak 2, start 1, PPG <= 5, within 150 ms: lower 10.9, upper 5.2 ms; upper smaller in 94% of resamplings
  peak 1.5, start 1, PPG <= 5, within 150 ms: lower 10.4, upper 5.1 ms; upper smaller in 92% of resamplings
  peak 4, start 1, PPG <= 5, within 150 ms: lower 15.6, upper 8.4 ms; upper smaller in 100% of resamplings
  peak 3, start 1, PPG <= 5, within 100 ms: lower 12.2, upper 7.0 ms; upper smaller in 94% of resamplings
  peak 2, start 1, PPG <= 50, within 150 ms: lower 11.5, upper 4.8 ms; upper smaller in 95% of resamplings
  peak 2, start 1.5, PPG <= 5, within 150 ms: lower 11.0, upper 7.3 ms; upper smaller in 89% of resamplings
  without 2e79b7a0: lower 11.9, upper 7.7 ms
  without 39675397: lower 13.6, upper 6.8 ms
  without 3c73370e: lower 13.6, upper 6.8 ms
  without 622679db: lower 6.7, upper 7.4 ms
  without 125fb5b5: lower 13.6, upper 7.0 ms
  without c28a5da8: lower 12.2, upper 6.2 ms
  expected from the scatter of single taps alone: 9.5 ms
```
