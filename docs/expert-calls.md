# Expert calls

An expert call is a scientist's judgement written so that an agent can act on
it. Each call has 4 parts, put in the run record before any plate is judged:

| Part | The question it answers |
|------|-------------------------|
| **Saw** | What made the scientist hesitate, as something code can measure? |
| **Rule** | Where is the line? |
| **Action** | What does the lab do next, as calls the instruments can run? |
| **Check** | What must be true afterwards before anything is reported? |

There is 1 call so far, `second_plate`. Its card,
[`second_plate.json`](../plr_mcp/expert/second_plate.json), holds the 4 parts
and the limits, doses and volumes. The curve fit and the order of the checks
are code ([`curves.py`](../plr_mcp/expert/curves.py)). **Everything on this
page is simulated.** The limits are examples and have not been tested on real
plates.

## The second-plate call

You read a dose-response plate, and 1 curve is still rising at its top dose.
You cannot tell where it levels off, so you cannot trust its midpoint (EC50),
the dose that gives half of the curve's full height. Do you report it anyway,
run the same plate again, or spend a second plate at higher doses?

`decide` judges all 16 rows of a 384-well plate, with 1 peptide per row.
Responses are scaled so that vehicle is 0 and the reference agonist is 1. It
checks the controls first, then tries these lines in order for each row:

| What it finds | Label | What happens |
|---------------|-------|--------------|
| Z prime is under 0.5, or a control CV is over 20% | `failed_controls` | Nothing on the plate counts and no doses move. Repeat it once at the same doses. If the repeat fails too, a person decides. |
| The duplicates differ by more than 0.35, or the fit is off by more than 0.10 (rms) | `review` | A person looks. |
| The fitted curve levels off below half the reference response | `no_response` | Dropped, with no second plate, even if the row is still rising. |
| The fitted midpoint is below 3 times the lowest dose | `needs_lower_doses` | Not reported. Second plate, doses 64-fold lower. |
| The fitted midpoint is above a third of the top dose | `needs_higher_doses` | Not reported. Second plate, doses 64-fold higher. |
| The mean of the 2 lowest doses is not below half the curve's height, or the mean of the 2 highest is not above it | `review` | A person looks. |
| A curve taller than 1.5 times the reference would fit better | `review` | A person looks. |
| None of these | `usable` | Report the midpoint. |

**A plate that is turned around is refused.** Turn a plate 180 degrees, and its
vehicle and reference wells swap places. Its controls still pass, and its
reversed curves look real. So the card says which way each assay's signal goes
as the response rises: ip1 falls, and camp and arr rise. If the controls pass
but the signal goes the other way, the step is refused and nothing is judged,
so the plate can be read again.

**How the fit works.** It tries every pair of a midpoint (12% apart) and a slope
(0.6 to 1.7), and keeps the pair that fits best. So a reported midpoint is good
to about 2 digits. On a first plate, the highest midpoint it tries is 381.5 nM.
A flat row can end up there. Every curve it tries starts at vehicle (0) and
levels off between 0 and 1.5 times the reference. A row that needs a taller
curve bends the fit to a midpoint that is too low, even while the row is still
rising. So if it would otherwise be `usable`, it goes to a person.

`check` applies the same lines to the rows that moved. `usable` reports a
midpoint and `no_response` drops the row. Anything else, including a second
plate whose controls fail, is a person's decision. After a row's doses have
moved, no further plate is automatic.

1 rack of 96 tips can make the new doses for 10 rows moved up or 6 moved down
(9 or 15 tips per row). If the rule flags more than that, `decide` returns
`person_decides` and no worklist. The results of the other rows still stand.

## The steps

`plr_expert_call` makes the call in 3 steps. It moves nothing, and it needs a
run record (`PLR_MCP_RUN_DIR`). Only the files it writes hold the worklist, so
the client must be able to open files in the run directory.

1. **`open`** records the 4 parts, with the sha256 of the card and of the code
   that applies it (`curves.py`, `series.py` and `second_plate.py`, read when
   the server starts). It copies the whole card, with its limits, into
   `calls/`. If the card or that code changes after that, `decide` and `check`
   refuse: a rule is fixed before its run.
2. **`decide`** (with `read`) judges a plate made at the first dose range: a
   first plate, or a repeat that `decide` asked for. For a second plate it
   writes the **worklist**. It refuses to write one if this run directory
   already has liquid-handling calls, because the record then cannot show that
   the tips are unused and the plate is empty. So each new series needs its own
   run directory. (`plr_run_pcr_enrichment_round1` counts as a liquid-handling
   call, except for a simulated `deck` run.) After a `second_plate` decision,
   `decide` refuses every other plate here until `check` is done. If that second
   plate will not be run, judge the next plate in a new run directory.
3. A person or a dispenser loads the tips, the plate and the starting wells. In
   simulation there is nothing to load. Then send the worklist exactly as
   written: `plr_setup_deck`, then each move. These are ordinary plr-mcp calls,
   so each one is in the run record with its intent and its outcome.
4. **`check`** (with `read` and `decision_id`) judges the second plate. First
   it compares the record with the worklist. If only the last moves have not
   run, it says the series is not finished. If a call was skipped, added,
   changed or out of order, ran in another server session, is not marked
   simulated or has no known outcome, it refuses, and a person must look at the
   plate. Then it replays the recorded moves on the starting wells to work out
   the doses.

**If a repeat comes back and you are in a new run directory,** copy both reads
there. Decide the failed first plate again, then the repeat you already have. Do
not make it again.

**Make the whole series in 1 server session.** Each server has its own deck and
tips. If the server restarts before the first move, set up the deck again. If it
restarts after the first move and before the last, the series cannot be
finished: stop and tell a person. A restart after the last move is fine.

The rule, the decision, every move and the check sit in 1 hash chain, in the
order they happened. `decide` and `check` return the midpoints to report
(`midpoints_nM`), so the record holds those too. Report a midpoint only if a
completed step returned it, never from a file alone. `check` can return
midpoints even when its outcome is `person_decides`, because some rows can
settle while others do not.

`decide` and `check` also write a file in `calls/`, and the record holds the
sha256 of that file and of the plate read. `check` refuses if the decision file
was changed. Evidence is never overwritten with something else.

| In the file | What it holds |
|-------------|---------------|
| `controls` | Whether they pass, Z prime and the CVs. |
| `rows` | If the controls pass, each row's label, doses, responses, fit, duplicate gap, `bracketed`, `too_tall` and `reported_midpoint_M` (null unless the row is `usable`). |
| `worklist` (`decide`) | `load` and `to_assay_plate` (notes for a person), `start` (what each well holds first), `deck` (the setup call), `moves` (each call with its own `action_id`) and `dose_wells` (each row's doses, lowest first). Null if there is no second plate. |
| `doses_made_M`, `moves_matched` (`check`) | The doses that the recorded moves made, and which record lines they are. |

**If a reply to a move is lost,** ask `plr_action_status`. If the move has no
recorded outcome, or failed after it may have run, the run is on hold like any
other, and no step runs until a person has looked (see [the run
record](run-record.md)). If its outcome is recorded, there is no hold. But if
the server stopped before the last move, its deck is gone and the series cannot
be finished. Midpoints that a completed step returned still stand if a move
puts the run on hold later. If `chain_ok` is false, the record was changed or
damaged: report nothing from it until a person has checked it.

**If a move is refused before it runs** (`failed`, `executed: no`), such as a
typo in a well, correct it and send it again under the same `action_id`. But if
it says the deck is not set up after any move has run, this is not the server
that set up the deck (it may have restarted). Do not set up the deck or send any
move: stop and tell a person.

**If a step is refused or fails,** it is recorded as `failed` with
`executed: no`. It holds nothing, and it can run again under the same
`action_id`, also with a corrected `read` or `decision_id`. If it says the plate
may be turned around, have the plate checked and read again into a new file,
then send the step again. If the run record refuses the call (when it is on
hold, for example) or an input is not valid, nothing is written. If the server
stops before a step's outcome line is written, only that `action_id` is blocked.
(If it stopped while `open` was writing its file, start a new run directory.)

Only 1 step at a time runs on a run directory, even with several servers (not
on Windows). If 1 server is paused during a step, another server that asks for
a step answers nothing until the first one goes on.

### The dose series

Each peptide gets its own row of a 384-well dilution plate, with the same
letter as its row on the assay plate. Column 1 holds its stock, which gives the
top of the series: 6.4 uM. Every next well is 4-fold weaker: 8 uL into 24 uL,
then 3 mixes, with a new tip. The 10 doses are 10 wells in a row, so moving
them 64-fold higher (4 x 4 x 4) means starting 3 wells earlier. Each move uses
1 channel, because the rows of a 384-well plate are closer together than the
channels of an 8-channel head.

**Load the wells stronger than the worklist says.** Every concentration here is
the final dose in the assay well, which the worklist calls `final_M`. Moving
liquid from this plate into the assay plate dilutes every well by the same
amount, and this call does not cover that step. If it dilutes N-fold, load N
times `final_M`. The check cannot see a wrong stock. If row J's wells hold
`final_M` itself and the next step dilutes them 10-fold, the check still
settles, but at 613 nM instead of 54.7 nM.

**Start with new labware.** Each worklist starts at tip A1, and used tips go
back into the rack, so a used rack looks full. Load a full rack of unused tips
and a new, empty plate. Wells with `final_M` 0 hold diluent without peptide,
matched to the vehicle.

**Moving the doses to the assay plate reverses the columns.** Each row's
`dose_wells` go from its lowest dose to its highest. The first one goes to
columns 3 and 13 of the same row on the assay plate, and so on up to the last
one, which goes to columns 12 and 22. Use the new dilution plate, not the one
that held the first doses. The check cannot see a mistake here (see
[Limits](#limits)).

**Fill the controls in all 16 rows of the second plate,** even if only 1 row
moved: vehicle in columns 1-2 and reference in columns 23-24. Without them the
controls fail. Only the moved rows are judged, so the other rows' sample wells
do not affect the result.

`series.py` replays the moves to work out what each well holds, and refuses
when it cannot know: liquid taken from a well that was not mixed, a tip used
twice or taken anywhere but from 1 well to 1 other, more liquid than a well or
tip can hold, or a well nobody described. Every worklist is replayed this way
before it is handed out. The replay trusts 2 things that no record line shows:
how the wells were filled, and that every call moved the volume it asked for. It
ends at this plate: nothing records how the assay plate was made from it.

### The plate read

A read is a JSON file in `<PLR_MCP_RUN_DIR>/reads/`:

```json
{"assay": "ip1", "plate": 1, "simulated": true, "signal": [5180.2, "... 384 numbers, A1 to P24"]}
```

A person or a reader puts it there. `plr_read_plate` does not write one. Each
row holds 1 peptide. Columns 1-2 are vehicle, columns 23-24 are the reference
agonist, columns 3-12 are the 10 doses (lowest first), and columns 13-22 repeat
them. The assay must be 1 of the 3 on the card.

The read does not say what the doses were. First plates (1 to 30), and a repeat
that the run asked for, use the first range (100 nM down to 0.38 pM). For the
rows that moved, `check` works out the doses. Plate n's second plate, or its
repeat, is plate n + 30. A read that is not marked `simulated`, or that has the
same field twice, is refused.

## Was the second plate worth it?

`python -m plr_mcp.expert.compare --out results` judges 90 simulated first
plates (30 for each of 3 assays). Of these, 81 pass their controls (28 of 30 for
IP-1). The rule would repeat the other 9. The comparison does not follow
repeats, so their rows and plates are not counted.

The 81 plates flag 95 rows, all of them needing higher doses. Each row is taken
5 ways, and only then are the simulator's hidden midpoints used. A reported
midpoint is **right** if it is within 2-fold of the hidden one, and **wrong**
if not. All the second plates share the same noise, so only the doses differ.
Each cell shows right / wrong:

| What you do with each flagged row | IP-1: 37 rows, 22 plates | cAMP: 30 rows, 13 plates | beta-arrestin: 28 rows, 16 plates | All: 95 rows, 51 plates |
|---|---|---|---|---|
| Second plate, doses moved (the rule) | 18 / 0 | 27 / 0 | 22 / 0 | 67 / 0 |
| Second plate, same doses, judged by the rule | 10 / 0 | 5 / 0 | 3 / 0 | 18 / 0 |
| Second plate, same doses, fit if inside the doses | 12 / 1 | 19 / 2 | 17 / 2 | 48 / 5 |
| No second plate, first fit if inside the doses | 12 / 5 | 22 / 1 | 19 / 3 | 53 / 9 |
| No second plate, every first fit | 13 / 24 | 27 / 3 | 24 / 4 | 64 / 31 |

The plates in the header are second plates, so only the first 3 choices use
them. Every flagged row is in
[`second_plate_rows.csv`](../results/second_plate_rows.csv), and every count is
in [`second_plate_summary.csv`](../results/second_plate_summary.csv).

- **The same doses are scored 2 ways.** The rule reports no midpoint above a
  third of the top dose. At the same doses that is 33.3 nM, and every flagged
  row's first fit was above it. So 51 of the 95 rows still need higher doses.
  The 2 "inside the doses" choices go up to the 100 nM top dose, so compare
  those 2 with each other. Both also need the duplicates, the fit and the
  response to pass. A same-dose fit inside the rule's own range must pass its
  bracket and height checks too.
- **The fair test of "no second plate" is the fit inside the doses.** Few
  scientists would report a midpoint above the highest dose they tested. Of the
  31 wrong first fits, 22 are above the 100 nM top dose (19 of the 24 for
  IP-1), and 12 of those are 381.5 nM, the highest midpoint the fit tries. For
  IP-1, 12 of the 19 are flat rows (hidden response under 0.1), where a
  midpoint means little.
- **Moving the doses finds 14 more right midpoints than that fair test, and
  avoids its 9 wrong ones.** That is 6 more on IP-1, 5 more on cAMP and 3 more
  on beta-arrestin. It also finds 19 more than the same doses with the same
  100 nM limit. Of the 67 midpoints it reports in this screen, 0 are wrong.
  Row J's first fit (48 nM) happened to be right.
- **It does not always find more than reporting every fit.** On cAMP, each is
  right 27 times, 24 of them on the same rows. Of the 3 rows only the first fit
  got right, 2 were on a second plate whose controls failed, and 1 went to
  `review`. On beta-arrestin the first fit is right 24 times and the second
  plate 22. Of the 4 rows only the first fit got right, 3 were on second plates
  whose controls failed and 1 was called `no_response`.
- **On these second plates, the rule dropped only rows it should.** With the
  doses moved, 14 rows were called `no_response`, and all 14 respond less than
  half as much as the reference. Repeating at the same doses wrongly dropped 1
  row that does respond.
- **It is not free.** The 95 rows take 51 second plates. After them, 14 rows
  are still open: 13 are on second plates whose controls failed, and 1 needs a
  person to look at its curve.
- **A stricter count** also asks for a hidden response of at least half the
  reference. In the table's order, the 5 choices then get 66, 18, 47, 51 and 61
  right for all 3 assays, and 17, 10, 12, 11 and 11 for IP-1.

### The rule's mistakes on the first plates

The table scores only the rows the rule flags. The same rule also reports and
drops rows on those 81 first plates, and it makes mistakes there. Every count is
in [`second_plate_first_pass.csv`](../results/second_plate_first_pass.csv).

- **Wrong midpoints.** Of the 606 midpoints it reports, 5 are wrong (2.0 to
  2.3-fold off).
- **Rows it should not drop.** Of the 588 rows it drops, 32 respond at
  least half as much as the reference. The hidden response of 19 of them is
  0.50 to 0.55.
- **Rows this call is for.** On these plates, 73 rows respond at least half as
  much as the reference and have a hidden midpoint above a third of the top
  dose. They come from 46 peptides, because the 3 assays test the same 480. The
  rule flags 52 of these rows and drops 12. It reports the other 9 straight
  away, and all 9 are right.
- **Rows that are still rising.** The fit can also guess that a rising row will
  level off below half the reference response. Because the rule checks that
  first, it drops 119 rows whose fitted midpoint is above a third of the top
  dose. Of those, 9 respond at least half as much as the reference. On IP-1
  plate 8, row I reaches 0.41 at 100 nM and its hidden response is 0.69, but
  the fit levels off at 0.49, so the rule drops it. If the doses of those 119
  rows moved too, they would add 6 right midpoints and 0 wrong ones, and take
  65 second plates instead of 51. Which check should come first is a question
  for a scientist.

### 500 other random draws

Everything above comes from 1 fixed random draw of peptides and noise. Add
`--draws 500` to score 500 more draws, 1 line each in
[`second_plate_draws.csv`](../results/second_plate_draws.csv) (a few minutes).
They flag 58,167 rows in all:

| For each flagged row | Right midpoint (share of flagged rows) | Wrong (share of reported midpoints) |
|---|---|---|
| Second plate, doses moved (the rule) | 74% | 0.2% |
| Second plate, same doses, judged by the rule | 16% | 7.6% |
| Second plate, same doses, fit if inside the doses | 49% | 8.6% |
| No second plate, first fit if inside the doses | 52% | 15.7% |
| No second plate, every first fit | 64% | 36.5% |

- **0 wrong midpoints is not guaranteed.** In 84 of the 500 draws, the rule
  reports at least 1 wrong midpoint for a moved row, and never more than 2.
- **The gain holds up.** In every draw, the rule finds more right midpoints than
  the same doses (scored either way) and than the first fit inside the doses. It
  beats reporting every first fit in 476 of the 500 draws.
- **Second plates drop some rows that respond.** That is 4.2% of their
  `no_response` calls when the doses move, and 33.5% at the same doses.
- **The first plates make mistakes too.** Of the midpoints they report, 1.3%
  are wrong. Of the rows they drop, 4.3% respond at least half as much as the
  reference.

These draws use the same simulator, with the same mix of plates and the same
chance of a bad plate. They show how much is luck, not how the rule would do in
a real lab.

## Limits

- **All simulated.** The liquid handler is PyLabRobot's chatterbox. The assay
  and its reader are a model (`sim_assay.py`), not plr-mcp calls. Filling the
  dilution plate, incubation and moving plates are not simulated.
- **The check trusts what was loaded.** It works out the doses from the
  recorded moves, the planned starting wells and the volumes each call asked
  for. Nothing records how the wells were filled, shows that the tips and plate
  were new, or measures a volume.
- **The check trusts how the assay plate was made.** Nothing records which
  wells it was made from, and the check does not compare the 2 plates where
  their doses overlap. So a mix-up can settle on a wrong midpoint. These counts
  come from making the same mistake on every second plate in the simulated
  screen (draw 0). If every well is 1 off, so every dose is 4-fold too weak,
  all 66 midpoints it reports are wrong, and 36 of the 51 plates settle with a
  wrong one. If every plate is made from the first plate's doses, all 18
  midpoints it reports are 33 to 70-fold too high, and 6 plates settle with a
  wrong one.
- **The model favors the fit.** Its curves have the same S shape the fit
  assumes, start at vehicle and never go above 1.05 times the reference. Real
  curves will be harder. Even without noise, a curve with a slope of 0.5 or less
  can be reported more than 2-fold off. The fit also has no baseline of its own.
  Even without noise, a row that starts 0.1 above vehicle can be reported more
  than 10-fold off, even when its midpoint is above the top dose. From a start
  of 0.2, it can be more than 40-fold off.
- **The rule goes by the fit, so it flags flat rows too.** The fit can guess a
  curve past the top dose. Row P is flat up to 100 nM, and the rule still
  spends a second series on it. Of the 37 flagged IP-1 rows, 15 respond less
  than half as much as the reference. On their second plates, 12 of those 15
  were called `no_response`, 1 got a midpoint within 2-fold, and 2 were on
  plates whose controls failed. Whether a flat row deserves a second plate is
  a question for a scientist.
- **No AI model picks the steps.** The demo's runner is plain code. Any MCP
  client that can open files in the run directory can make this call, but no
  AI agent has been tested with it.
- **The record shows what ran, not who sent it.** `check` sees only the calls
  recorded in this run directory. It refuses when there are extra ones, but it
  cannot stop them. It cannot see a server that uses another run directory, or
  that keeps no record.
- **`open` fixes the card and 3 code files,** not Python or its libraries.
- **A read is a file.** Its sha256 is in the record, but nothing proves that a
  reader wrote it. A plate turned 180 degrees is refused, but swapped rows,
  such as A and P, cannot be caught: every row has the same controls.

## Writing the next call

1. Ask a scientist for 1 result that made them hesitate, and what they saw.
2. Turn what they saw into a number the lab already measures, and draw the
   line. Write down when not to act, too.
3. Make the action something an instrument can run, and decide what must be
   true before anyone reports a result.
4. Test each named mistake against the check written to catch it.
5. Score the call against what a careful scientist would do without it, and
   count the wrong answers as well as the right ones.
