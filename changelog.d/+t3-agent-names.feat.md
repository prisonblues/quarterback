# T3 Code threads carry their board name, and board mail reaches them

An agent in T3 Code had a board name nobody could see from T3. Codex threads had no presence at
all, and an Antigravity thread could hold two names at once, one from its hook and one from its
MCP server, so mail to one of them went nowhere.

`qb-t3-host` runs once per machine. It gives every open thread one board name, puts that name at
the front of the thread title, where both the desktop and phone apps show it, and delivers directed
asks and their replies into the thread, waking it if it is idle (#886). It needs
`board.t3Environment` set, and nothing changes until it is started.
