# Caption

Caption produces session titles from completed primary-thread input.
It owns its title generation work, retries, and shutdown. Its thread facet
does not opt in to delegated threads. The owner design is in
`XBotv2/caption/doc/design.md`.
