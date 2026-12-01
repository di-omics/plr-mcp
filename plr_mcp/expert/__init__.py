"""Expert calls: a scientist's judgement written so that an agent can act on it.

An expert call has 4 parts, put in the run record before any plate is judged:

  saw     what made the scientist hesitate, as something code can measure
  rule    the line that decides it
  action  what the lab does next, as calls the instruments can run
  check   what must be true afterwards before anything is reported

The only call so far is second_plate: "the curve is still rising, so spend 1
more plate at higher doses before ranking this peptide". The MCP tool is
plr_expert_call; run the whole loop with `uv run plr-mcp-second-plate`.

  second_plate.json  the card: the 4 parts, and the limits, doses and volumes
  curves.py          controls, curve fit and label for a 384-well plate
  series.py          the dose series as plr-mcp calls, and what those calls made
  second_plate.py    the open, decide and check steps behind the MCP tool
  sim_assay.py       a simulated assay, standing in for the wet lab
  compare.py         the choices for a flagged curve, scored on the simulator
  figure.py          draws row J before and after its second plate
  demo.py            the runner and the command line

Everything here is simulation only.
"""
