"""The gate runner (axor-core plan phase 2b, C2; fleet spec §2a ``axor gate``).

Runs a route gate's world checks on a clean fetch of the reported commit, in
its own clone, under its own key — never in a node's workspace, never on a
node's host — and signs what it observed. A gate is reached only on that
record.
"""
