# long jobs start again when free memory is tight

`quick_reserve` was held back twice, from the budget and from the memory really free. On zeus, where
agents and the desktop use most of the memory outside the queue, 12G held back from 5 to 16G free
meant no long test job could start at all on 2026-12-30, however little was reserved. `quick_free`
in `/etc/heavy-slot.conf` now says how much of the reserve the long jobs must leave really free;
unset, it is the whole reserve, as before. A quick job already running counts towards it.
