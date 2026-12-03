# Hardware bring-up: driving a real liquid handler

This is the runbook for the first liquid-handling run on a real STAR through the
MCP server. Read it before you connect anything. The server ships in simulation;
the steps below are the deliberate ladder from "no motion" to "full cycle" so
nothing on the deck moves before you say so.

## The rule that matters most

`plr_setup_deck` with `home=true` (or any full PyLabRobot setup on a STAR) HOMES the
channels and iSWAP. That is real motion. Everything below is built so you reach
that step on purpose, with a clear deck, and never by accident.

The server enforces this: with `home=false` (the default) the STAR backend does
a zero-motion connect and every liquid-handling tool stays blocked until you
home. You cannot aspirate on an un-homed instrument through this server.

## Before you touch it

1. **Run the server where the USB cable is.** The STAR talks over USB, so the
   MCP server has to run on the computer attached to it, not on a laptop across
   the network. The server speaks MCP over stdio only: the client starts it as
   a child process and cannot reach one already running on another computer.
   So run the MCP client on that computer too, or have the client start the
   server there over SSH, with a server command such as
   `ssh lab@robot-pc 'PLR_MCP_BACKEND=star PLR_MCP_RUN_DIR=/home/lab/plr-runs/star-bringup /home/lab/plr-mcp/.venv/bin/plr-mcp'`
   (with your own user, host and paths; an SSH command often cannot find a bare
   `plr-mcp` installed in a virtual environment, so give its absolute path).
2. **1 PyLabRobot driver at a time.** Make sure no other PyLabRobot process,
   notebook, or script has the STAR open. 2 drivers on 1 USB link is how you
   get garbage responses and unsafe state.
3. **Match the PyLabRobot version.** Confirm the PyLabRobot on that computer is
   the one you validated against, within the pinned range (`>=0.2.1,<0.3`).
   `plr_connect_check` reports the installed version and asks the firmware
   whether it is initialized and which channels hold tips, so a link or
   protocol problem shows up before any motion. It does not read the firmware
   version.
4. **Have your MCP client start the server against the STAR backend, with a
   run record.** Typed into a terminal, `plr-mcp` only waits for a client on
   stdin. In Claude Code on the computer attached to the STAR, run this in the
   folder you will start Claude Code from, outside this repo (by default
   `claude mcp add` registers the server for that folder only; add
   `--scope user` to register it for every folder), for example:

   ```bash
   claude mcp add --transport stdio plr-star --env PLR_MCP_BACKEND=star PLR_MCP_RUN_DIR=/home/lab/plr-runs/star-bringup -- /home/lab/plr-mcp/.venv/bin/plr-mcp
   ```

   Over SSH, use the server command from item 1. Start the client outside this
   repo, so its `.mcp.json` does not also start the simulation `plr` server,
   and check that `plr_connect_check` reports `backend: star`.

   The backend is fixed when the server starts. A `plr_setup_deck` call can
   name only that backend or `chatterbox`, so a tool call cannot switch a
   simulation server onto the STAR. Keep the run record on for every real
   run: a resent liquid-handling `action_id` then replays its recorded result
   instead of running again, and a move whose outcome was never recorded holds
   the run for a person.

## The ladder

### 1. Connect, zero motion

Call `plr_connect_check`, before `plr_setup_deck`. It opens the USB link,
reads the channel count, initialization status, and per-channel tip presence,
then closes. It also reports the installed PyLabRobot version so you can
confirm it is the one you validated. It does NOT move the arm. Once the deck
is set up it refuses (`ok: false`), opens no link and changes nothing.

Expect `ok: true`, `motion: "none"`, a `num_channels` that matches your
instrument, and `instrument_initialized` (whether the firmware reports itself
initialized). If this fails, stop: the cause is the link, the version, or
another driver holding the STAR, not something to push past.

**Check `tips_present`.** If any channel reports a tip (left over from an
aborted run), physically eject those tips from the channels before you home.
Homing with tips still mounted can drive a tipped channel into labware or the
deck. Re-run `plr_connect_check` and confirm `tips_present` is all false before
moving on.

### 2. Build the deck, still zero motion

Call `plr_setup_deck` with `home=false` (default) and the labware that is
**physically** on the deck:

```
plr_setup_deck(
  home=false,
  tip_rack="hamilton_96_tiprack_1000uL_filter",  # the tips actually loaded
  plate="Cor_96_wellplate_360ul_Fb",             # the plate actually loaded
  tip_rail=1,                                      # the rail it sits on
  plate_rail=10,
)
```

Wrong labware or wrong rail here is what turns the first move into a crash. The
definition has to match the real tip type (Z height) and the real rail. The
response reports `homed: false` and reminds you the arm is not homed.

### 3. Clear the deck, then home

`home=true` MOVES the arm every time, whether or not `plr_connect_check` reported
the instrument as initialized. Do not treat a reported-initialized instrument as
"already homed and safe" -- watch it on every home.

Physically confirm the deck is clear of anything the channels or iSWAP could hit,
and that no tips are left on the channels (step 1). Then, and only then:

```
plr_setup_deck(home=true, tip_rack=..., plate=..., tip_rail=..., plate_rail=...)
```

This runs the full firmware init and homes the channels and iSWAP. Watch the
instrument. The response reports `homed: true` and
`motion: "homes channels and iSWAP"`. The `tip_rack` / `plate` / rail values are
software geometry describing what you will load; they are assigned after the
home motion, so homing itself does not touch deck positions.

After the home completes, physically place (or restore) your labware so it
matches the definitions and rails you passed. You do not need to call
`plr_setup_deck` again; the session stays connected and homed. If you do re-run
it, the server first releases the open link so you never end up with 2 drivers
on the USB, and that ends the homed state: after a re-run with `home=false`,
the liquid-handling tools stay blocked until you clear the deck and home again
(this step). A `plr_run_pcr_enrichment_round1` run on `star`
closes the server's link too, so the same applies after it.

### 4. Full cycle

Now the liquid-handling tools unlock. Before the cycle, put liquid in A1:H1,
for example 200 uL of water. The tools pass only wells and a volume, so
PyLabRobot 0.2.x aspirates and dispenses at the well bottom with liquid-level
detection off, at its default flow rates. Check that this suits your plate and
tips before the first wet run.

Run the cycle step by step, watching the deck on each. Give every call its own
`action_id`, and new ones each time you repeat the cycle:

```
plr_pick_up_tips(wells="A1:H1", action_id="bringup-1.pick-up")
plr_aspirate(wells="A1:H1", volume=50, action_id="bringup-1.aspirate")
plr_dispense(wells="A1:H1", volume=50, action_id="bringup-1.dispense")
plr_drop_tips(wells="A1:H1", action_id="bringup-1.drop")
```

Start with a small volume and a single column. `plr_deck_state` shows what the
server thinks is on the deck at any point.

## If a move looks wrong

Hit the physical e-stop / pause on the instrument. Do not try to "fix" a bad
move through the server. Once stopped, disconnect (stop the server process) and
check the deck. A move cut off by the stop puts the run directory on hold, and
a held directory refuses `plr_setup_deck` too: move it aside (or set
`PLR_MCP_RUN_DIR` to a new folder), then restart from step 1.

## Notes

- The zero-motion connect uses PyLabRobot's liquid handler base setup (the USB link
  plus the response reader) and deliberately skips the STAR firmware
  initialization that homes the arm. It is the same idea as calling
  `io.setup()` yourself.
- The instruments other than the liquid handler (plate reader, thermocycler,
  heater-shaker) run on simulation in this server. Wire real backends in
  `plr_mcp/lab.py` (the `_ensure_*` methods) before trusting them on hardware.
- Nothing here has been run on a physical STAR from this repo. Treat the first
  run as a supervised bring-up, not a walk-away.
