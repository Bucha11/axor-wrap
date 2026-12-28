"""The person's own tools, beside axor (docs/outside-tools-v0.1.md).

Each tool has an adapter here: it finds the tool and its version, connects it
(``axor-wrap tools connect``), checks the guard inside it (``tools check``)
and says at what level axor holds there (:mod:`axor_wrap.tools.levels`).
Orca and bb hand work to axor (:mod:`axor_wrap.tools.orca`,
:mod:`axor_wrap.tools.bb`), each with a plugin shipped as files beside its
adapter. What this computer reports of them is :mod:`axor_wrap.tools.report`.

Engines (:mod:`axor_wrap.tools.engine`) are tools axor hands a piece of its
work to: Gnomish, Legion, or a command named in the factory's settings.
"""
