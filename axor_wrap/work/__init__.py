"""Work handed to axor by another tool on this computer: Orca, bb, a Gnomish
stage, a terminal (outside-tools v0.1 §3-§5).

One local API in the daemon (``api``: a Unix socket, a named pipe on Windows)
takes it into the factory of the repository as an item beside its issues
(``source``, ``items``); a CLI, an MCP server and an ACP agent are its
callers (``cli``, ``mcp``, ``acp``, and ``gnomish``, a Gnomish stage's
executor whose work goes back into its working copy, ``into``), each a thin
one over ``client``.
"""
