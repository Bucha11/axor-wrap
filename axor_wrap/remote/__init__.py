"""Remote sessions: a laptop's terminal agents, watched and driven from a phone.

``axor-wrap host`` (``host.py``) is the laptop's half of the relay described in
the control plane's docs/remote-sessions-protocol-v0.1.md:

* every hook invocation records its session in a small registry
  (``registry.py``) — status, transcript path, the terminal pane it runs in,
  what identifies its account;
* the host reads that registry, names each session's account
  (``profiles.py``), reads the agent's transcript into chat events
  (``transcript.py``), and types into the pane through the terminal's own API
  (``terminal.py`` — WezTerm first);
* it posts all that to the plane and long-polls for what its owner typed.

Phase 1.0: no end-to-end encryption yet, WezTerm as the only terminal backend.
"""
