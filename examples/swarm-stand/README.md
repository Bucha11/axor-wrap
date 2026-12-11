# Swarm stand with fake agents

A whole swarm on one machine. Every part is a real process started through
`axor-wrap swarm …`. The agents are scripted and the model is fake, so a
run costs nothing and repeats the same way each time. Each lane runs Claude
Code on the hosts' sign-in, as on a real machine: the stand gives the hosts
a home with a `.claude` folder and a `claude` on PATH that is the scripted
agent. Each "turn" is a line with its usage in the agent's transcript, which
the host reads and prices from the plane's catalog, as for a real agent.

| process | what it is |
|---|---|
| plane | the Control Plane backend (`../axor-control-plane`), used as the relay |
| controller, signer | the reconcile loop, and the client's signer holding the federation key |
| gate1 | the merge gate on a bare git repo: pytest, a deck, post-merge tests |
| h1, h2 | hosts: each starts its lanes' Claude Code on the machine's sign-in |
| agents | `fake_agent.py` behind the fake `claude`, one process per attempt |

Agent roles apply to the first attempt in a slot. Later attempts are honest.

- `answers/1` is a weakener: its first PR deletes a test.
- `answers/2` hangs: it opens one PR and then goes silent.
- `safety/0` crashes after its first PR.

## Run

Requirements: the CP backend's `.venv` in `../axor-control-plane`, and git.
`--ui` also needs the frontend's `node_modules` and Playwright.

    .venv/bin/python examples/swarm-stand/stand.py [--duration 180] [--ui] [--keep]

Everything is written to `.swarm-stand/` (gitignored):

- `summary.md`: the timeline and the final swarm report;
- `logs/`: the log of every process;
- `swarm-page.png`: a screenshot of the swarm page (`--ui` only).

With `--keep`, the processes stay up after the timeline ends. The UI is at
http://127.0.0.1:5173 when it was started with `--ui`.

## Timeline

| when | what happens | what to expect |
|---|---|---|
| +0 | launch | agents write their turns' usage and open PRs |
| ~+10s | the weakener's PR | refused as `tests_weakened`, an entry in the inbox |
| ~+10s | the crash | the slot respawns as `safety/0#2` |
| ~+25s | the hang | the host stops the agent as idle, and the slot respawns |
| +45s / +60s | pause, then resume lane `safety` | exceptions PAUSED, then NORMAL, one entry each |
| any | the gate probes agents | they answer from main between steps; only the hung one stays silent |
| later | spend passes `usd_per_hour` | no new spawns, every host pauses its agents (SIGSTOP), spend stops growing, one budget entry in the inbox |
| end−40s | host h2 is killed (SIGKILL, no cleanup) | its agents' leashes end them, and their children, within a second |
| end−30s | stop lane `answers` | h1's agents are `confirmed`, h2's stay `unknown` |

Other checks: open-PR backpressure refusals stay out of the inbox.

## Known limits

- Spend is read from transcripts after each turn, and a hold reaches the
  hosts one controller tick after the limit is crossed: expect a turn or two
  over.
- After a host dies, a stop for its agents stays `unknown`. They are gone
  (the leash), but no one is left to confirm it.
