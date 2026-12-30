# a pull request's quick checks no longer wait behind the long suites

`heavy-slot` admitted strictly first come first served, so on 2026-12-29 one lexray suite waiting
for memory held every pull request behind it for four to ten minutes. A host can now keep some
memory for quick jobs (`quick_reserve` in `/etc/heavy-slot.conf`; 0, the default, changes
nothing), and a job that sets `HEAVY_SLOT_LANE=quick` queues only behind other quick jobs.
