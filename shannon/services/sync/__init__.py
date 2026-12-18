"""Bringing GitHub items into line with their Discord threads.

`items` is the path for one item, and the rest of the package serves it. `recording` is its
database half, which reads and writes the row and renders the block. `staleness` decides
whether a delivery is worth believing, `threads` owns the gap between Discord creating a thread
and the row knowing about it, and `policies`, `notifications`, `one_at_a_time` and `shutting` sit
around them. `announcements`, with `label_lines`, `state_lines`, `draft_lines` and
`commit_lines`, carries what a delivery must say out loud, because a rewritten block is silent in
Discord.

What runs that path by hand or in bulk: `manual` syncs one item from a link a command was given,
`regenerate` redraws one item from its thread, open or closed, `refresh` mirrors and redraws a
whole repository, and `relocation` moves the threads a changed channel mapping left behind, a few
each run. `draft_cards` says what a board's draft card is, for `refresh` and the board poller both.
"""
