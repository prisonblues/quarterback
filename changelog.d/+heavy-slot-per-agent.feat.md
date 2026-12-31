`heavy-slot` can limit how much memory one agent's jobs hold together (`agent_max`): past it, that
agent's next job waits for its own earlier ones and the queue moves on. `quick_users` names who may
use the quick lane, so a host can keep it for CI. What `/etc/heavy-slot.conf` sets is now final:
`HEAVY_SLOT_<KEY>` and `~/.config/heavy-slot.conf` can no longer override it.
