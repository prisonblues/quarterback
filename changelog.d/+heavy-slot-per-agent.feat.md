`heavy-slot` can limit how much memory one agent's jobs hold together (`agent_max`): past it, that
agent's next job waits for its own earlier ones and the queue moves on. `quick_users` names who may
use the quick lane, so a host can keep it for CI.
