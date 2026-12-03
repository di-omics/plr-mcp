"""The second-plate call: the simulated assay, the published numbers, the rule, the
dose series, the steps and the demo.

Simulation only. The simulated assay and the judging are checked against
tests/data/second_plate_reference.json, which the author's original JavaScript
model wrote once.
"""

import asyncio
import copy
import csv
import io
import json
import math
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from plr_mcp import runlog
from plr_mcp.expert import compare, curves, demo, figure, second_plate, sim_assay
from plr_mcp.expert.curves import ROWS
from plr_mcp.expert.second_plate import CallRefused
from plr_mcp.expert.series import (
    LOAD,
    PCR_TOOL,
    SETUP_TOOL,
    TO_ASSAY_PLATE,
    SeriesError,
    SeriesTooLarge,
    SeriesUnfinished,
    doses_made,
    made,
    match,
    ran_after,
    worklist,
)
from plr_mcp.lab import Lab
from plr_mcp.protocols import PCR_ENRICHMENT_ROUND1_SCRIPT
from plr_mcp.runlog import RECORD_FILE, RunLog, check_record
from plr_mcp.slice.runner import Printer

REPO = Path(__file__).resolve().parents[1]
CARD = second_plate.load_card()[0]
DOSES, LIMITS, SERIES = CARD["doses"], CARD["limits"], CARD["series"]
FIRST_TOP, HIGH_TOP = DOSES["first_top_M"], 6.4e-6
FIRST = [curves.series_doses(FIRST_TOP, DOSES)] * len(ROWS)
REFERENCE = json.loads((REPO / "tests/data/second_plate_reference.json").read_text())


def run(coro):
    return asyncio.run(coro)


def flat(text):
    """Text with every run of spaces and line breaks made 1 space."""
    return " ".join(text.split())


def near(a, b, rel=1e-9):
    return math.isclose(a, b, rel_tol=rel, abs_tol=1e-12)


def quoted(text, facts):
    """Every fact must be in the text, whatever its line breaks."""
    for fact in facts:
        assert flat(fact) in flat(text), fact


@pytest.fixture(scope="module")
def screen():
    return compare.run_screen(CARD)


@pytest.fixture(scope="module")
def flagged(screen):
    return compare.flagged_rows(screen)


# ------------------------------------- A the simulated assay, a port of the model


def test_every_read_matches_the_original_model():
    names, tops_after = REFERENCE["labels"], {}
    for assay, plate, kind, labels, z, signals, mids, plateaus, rms, gaps in REFERENCE["reads"]:
        key = (assay, plate - 30)
        tops = tops_after[key] if kind == "shifted" else [FIRST_TOP] * 16
        doses = [curves.series_doses(top, DOSES) for top in tops]
        signal = sim_assay.simulate_read(assay, plate, doses)
        result = curves.judge(signal, CARD, tops)
        assert [names[c] for c in labels] == list(result.labels.values()), (assay, plate, kind)
        if kind == "first":
            tops_after[(assay, plate)] = [
                curves.next_top(FIRST_TOP, what, DOSES) for what in result.labels.values()
            ]
        fits = [curves.fit_row(signal, r, result.controls, tops[r], DOSES) for r in range(16)]
        got = (
            result.controls.z_prime,
            sum(signal),
            sum(math.log10(f.midpoint) for f in fits),
            sum(f.plateau for f in fits),
            sum(f.rms for f in fits),
            sum(f.duplicate_gap for f in fits),
        )
        wanted = (z, signals, mids, plateaus, rms, gaps)
        assert all(near(a, b) for a, b in zip(got, wanted)), (assay, plate, kind)
    assert len(REFERENCE["reads"]) == 192


def test_every_flagged_row_matches_the_original_model(flagged):
    names = REFERENCE["labels"]
    assert len(flagged) == len(REFERENCE["flagged"]) == 95
    for row, old in zip(flagged, REFERENCE["flagged"]):
        assert [row.assay, row.plate, row.row] == old[:3]
        assert near(row.taken["first_fit"][1], old[3])
        assert near(row.hidden.midpoint, old[4]) and near(row.hidden.response, old[5])
        for choice, what, midpoint in (("moved", old[6], old[7]), ("same", old[8], old[9])):
            label, reported = row.taken[choice]
            assert label == names[what]
            assert reported is None if midpoint is None else near(reported, midpoint)


# ------------------------------------------------------ B the published numbers


def test_headline_numbers(flagged):
    scores = compare.summary(flagged)
    choices = ("moved", "same", "same_inside", "first_fit_inside", "first_fit")
    assert compare.CHOICES == choices
    ip1 = [scores["ip1", c] for c in choices]
    assert {s["flagged_rows"] for s in ip1} == {37}
    assert [s["second_plates"] for s in ip1] == [22, 22, 22, 0, 0]
    assert [s["within_2_fold"] for s in ip1] == [18, 10, 12, 12, 13]
    assert [s["over_2_fold_off"] for s in ip1] == [0, 0, 1, 5, 24]
    # With the stricter rule, which also needs a hidden response of at least 0.5:
    assert [s["within_2_fold_and_responding"] for s in ip1] == [17, 10, 12, 11, 11]
    everything = [scores["all", c] for c in choices]
    assert {s["flagged_rows"] for s in everything} == {95}
    assert [s["within_2_fold"] for s in everything] == [67, 18, 48, 53, 64]
    assert [s["over_2_fold_off"] for s in everything] == [0, 0, 5, 9, 31]
    assert [s["within_2_fold_and_responding"] for s in everything] == [66, 18, 47, 51, 61]
    for s in scores.values():  # every flagged row ends in exactly 1 group
        parts = ("midpoints_reported", "called_no_response", "failed_controls", "still_open")
        assert sum(s[k] for k in parts) == s["flagged_rows"]
    row_j = flagged[0]
    assert (row_j.assay, row_j.plate, row_j.row) == ("ip1", 1, "J")
    assert near(row_j.taken["moved"][1] * 1e9, 54.656, rel=1e-4)
    assert row_j.taken["same"] == (curves.NEEDS_HIGHER, None)
    assert near(row_j.hidden.midpoint * 1e9, 46.535, rel=1e-4)


def test_a_first_fit_counts_as_inside_only_up_to_the_top_dose(flagged):
    for row in flagged:
        fit = row.taken["first_fit"][1]
        what, reported = row.taken["first_fit_inside"]
        assert reported == (fit if fit <= FIRST_TOP else None)
        assert what == (curves.USABLE if reported else curves.NEEDS_HIGHER)


def test_the_same_doses_are_also_scored_with_the_first_fits_limit(flagged):
    """The rule stops at a third of the top dose. The fit inside the doses does not."""
    edge, more = FIRST_TOP / LIMITS["edge_fold"], 0
    for row in flagged:
        (what, strict), (_, inside) = row.taken["same"], row.taken["same_inside"]
        if what == curves.NEEDS_HIGHER:
            assert strict is None and (inside is None or edge < inside <= FIRST_TOP)
            more += inside is not None
        else:  # usable: the same midpoint. Anything else: no midpoint from either.
            assert strict == inside and (strict is None or strict <= edge)
    labels = [row.taken["same"][0] for row in flagged]
    assert (labels.count(curves.USABLE), labels.count(curves.NEEDS_HIGHER), more) == (18, 51, 35)


def test_the_published_result_files_are_what_the_code_gives(tmp_path, screen):
    for new in compare.write_results(tmp_path, screen):
        with open(new) as a, open(REPO / "results" / new.name) as b:
            fresh, published = list(csv.reader(a)), list(csv.reader(b))
        assert len(fresh) == len(published) and fresh[0] == published[0]
        for got, old in zip(fresh[1:], published[1:]):
            for x, y in zip(got, old):
                same = x == y
                if not same:  # the last printed digit may differ between platforms
                    same = math.isclose(float(x), float(y), rel_tol=2e-3, abs_tol=2e-3)
                assert same, (new.name, got, old)


PAGE_CHOICES = {  # as both tables on the page name them
    "moved": "Second plate, doses moved (the rule)",
    "same": "Second plate, same doses, judged by the rule",
    "same_inside": "Second plate, same doses, fit if inside the doses",
    "first_fit_inside": "No second plate, first fit if inside the doses",
    "first_fit": "No second plate, every first fit",
}


def test_every_choice_can_be_scored_from_the_published_rows():
    """The rows file holds each choice's midpoints, so anyone can check the tables."""
    with open(REPO / "results" / compare.ROWS_CSV) as f:
        rows = list(csv.DictReader(f))
    top = FIRST_TOP * 1e9
    reported = {
        "moved": lambda row: row["moved_nM"],
        "same": lambda row: row["same_nM"],
        "same_inside": lambda row: row["same_inside_nM"],
        "first_fit_inside": lambda row: row["first_fit_nM"] * (float(row["first_fit_nM"]) <= top),
        "first_fit": lambda row: row["first_fit_nM"],
    }
    found = {}
    for choice, take in reported.items():
        folds = [float(take(r)) / float(r["hidden_midpoint_nM"]) for r in rows if take(r)]
        right = sum(1 for fold in folds if 0.5 <= fold <= 2)
        found[choice] = (right, len(folds) - right)
    assert list(found) == list(compare.CHOICES)
    assert list(found.values()) == [(67, 0), (18, 0), (48, 5), (53, 9), (64, 31)]


def published_draws():
    with open(REPO / "results" / compare.DRAWS_CSV) as f:
        return [{k: int(v) for k, v in line.items()} for line in csv.DictReader(f)]


def test_the_published_draws_are_what_the_code_gives(tmp_path):
    draws = published_draws()
    assert [line["draw"] for line in draws] == list(range(501))
    for draw in (0, 1, 250):
        assert compare.draw_totals(draw) == draws[draw]
    # Draw 0 is the published screen, and another draw has other peptides and other noise.
    assert sim_assay.hidden_peptides("ip1", 1, 0) == sim_assay.hidden_peptides("ip1", 1)
    assert sim_assay.hidden_peptides("ip1", 1, 1) != sim_assay.hidden_peptides("ip1", 1)
    assert sim_assay.hidden_peptides("ip1", 1, 1) == sim_assay.hidden_peptides("ip1", 31, 1)
    with open(compare.write_draws(tmp_path, 1)) as f:
        assert [line.split(",")[0] for line in f] == ["draw", "0", "1"]


def test_the_readme_and_the_page_quote_the_scores(flagged):
    scores = compare.summary(flagged)
    readme, page = (REPO / "README.md").read_text(), (REPO / "docs/expert-calls.md").read_text()
    for choice, text in (
        ("moved", "Move the doses 64-fold and run a second plate (the rule)"),
        ("same", "Run a second plate at the same doses, judged by the rule"),
        (
            "same_inside",
            "Run a second plate at the same doses, and report the fit if it is inside the doses",
        ),
        (
            "first_fit_inside",
            "Run no second plate, and report the first fit if it is inside the doses",
        ),
        ("first_fit", "Run no second plate, and report every first fit"),
    ):
        got = scores["all", choice]
        cells = ("second_plates", "midpoints_reported", "within_2_fold", "over_2_fold_off")
        assert f"| {text} | {' | '.join(str(got[c]) for c in cells)} |" in readme
    header, names = ["What you do with each flagged row"], {**demo.NAMES, "all": "All"}
    for assay, name in names.items():
        got = scores[assay, "moved"]
        header.append(f"{name}: {got['flagged_rows']} rows, {got['second_plates']} plates")
    assert f"| {' | '.join(header)} |" in page
    for choice, text in PAGE_CHOICES.items():
        cells = [text]
        for assay in names:
            got = scores[assay, choice]
            cells.append(f"{got['within_2_fold']} / {got['over_2_fold_off']}")
        assert f"| {' | '.join(cells)} |" in page

    right, wrong = "within_2_fold", "over_2_fold_off"
    strict, silent = "within_2_fold_and_responding", "called_no_response_and_not_responding"
    ip1 = {c: scores["ip1", c] for c in compare.CHOICES}
    every = {c: scores["all", c] for c in compare.CHOICES}
    moved, same, same_inside, inside, first = every.values()

    def in_order(assay):
        return [scores[assay, c][strict] for c in compare.CHOICES]

    def gain(assay):
        return scores[assay, "moved"][right] - scores[assay, "first_fit_inside"][right]

    off = [r for r in flagged if not r.right("first_fit")]
    off_ip1 = [r for r in off if r.assay == "ip1"]
    above = [r for r in off if r.taken["first_fit"][1] > FIRST_TOP]
    limit = curves.highest_tried(FIRST_TOP, DOSES)
    at_limit = [r for r in above if near(r.taken["first_fit"][1], limit)]
    above_ip1 = [r for r in above if r.assay == "ip1"]
    flat_ip1 = [r for r in above_ip1 if r.hidden.response < 0.1]
    quiet = [r for r in flagged if r.assay == "ip1" and r.hidden.response < compare.RESPONDING]
    quiet_labels = [r.taken["moved"][0] for r in quiet]

    def only_first(assay):
        rows = [r for r in flagged if r.assay == assay]
        return [r.taken["moved"][0] for r in rows if r.right("first_fit") > r.right("moved")]

    camp_both = [
        r for r in flagged if r.assay == "camp" and r.right("first_fit") and r.right("moved")
    ]
    same_labels = [r.taken["same"][0] for r in flagged]
    camp, arr = only_first("camp"), only_first("arr")
    controls, review = curves.FAILED_CONTROLS, curves.REVIEW
    none = curves.NO_RESPONSE
    quoted(page, [
        f"At the same doses that is {FIRST_TOP / LIMITS['edge_fold'] * 1e9:.1f} nM, and every "
        f"flagged row's first fit was above it. So {same_labels.count(curves.NEEDS_HIGHER)} of "
        f"the {len(flagged)} rows still need higher doses",
        f"Of the {len(off)} wrong first fits, {len(above)} are above the 100 nM top dose "
        f"({len(above_ip1)} of the {len(off_ip1)} for IP-1), and {len(at_limit)} of those are "
        f"{limit * 1e9:.1f} nM",
        f"For IP-1, {len(flat_ip1)} of the {len(above_ip1)} are flat rows",
        f"finds {moved[right] - inside[right]} more right midpoints than that fair test, and "
        f"avoids its {inside[wrong]} wrong ones",
        f"That is {gain('ip1')} more on IP-1, {gain('camp')} more on cAMP and {gain('arr')} "
        "more on beta-arrestin",
        f"It also finds {moved[right] - same_inside[right]} more than the same doses with the "
        "same 100 nM limit",
        f"Of the {moved['midpoints_reported']} midpoints it reports in this screen, "
        f"{moved[wrong]} are wrong",
        f"each is right {scores['camp', 'moved'][right]} times, {len(camp_both)} of them on the "
        "same rows",
        f"Of the {len(camp)} rows only the first fit got right, {camp.count(controls)} were on a "
        f"second plate whose controls failed, and {camp.count(review)} went to `review`",
        f"the first fit is right {scores['arr', 'first_fit'][right]} times and the second plate "
        f"{scores['arr', 'moved'][right]}. Of the {len(arr)} rows only the first fit got right, "
        f"{arr.count(controls)} were on second plates whose controls failed and "
        f"{arr.count(none)} was called `no_response`",
        f"{moved['called_no_response']} rows were called `no_response`, and all "
        f"{moved[silent]} respond less than half",
        f"wrongly dropped {same['called_no_response'] - same[silent]} row",
        f"{moved['flagged_rows']} rows take {moved['second_plates']} second plates",
        f"{moved['failed_controls'] + moved['still_open']} rows are still open: "
        f"{moved['failed_controls']} are on second plates whose controls failed, and "
        f"{moved['still_open']} needs",
        f"the {len(compare.CHOICES)} choices then",
        "get {}, {}, {}, {} and {} right for all 3 assays".format(*in_order("all")),
        "and {}, {}, {}, {} and {} for IP-1".format(*in_order("ip1")),
        f"Of the {ip1['moved']['flagged_rows']} flagged IP-1 rows, {len(quiet)} respond less",
        f"{quiet_labels.count(none)} of those {len(quiet)} were called `no_response`, "
        f"{quiet_labels.count(curves.USABLE)} got a midpoint within 2-fold, and "
        f"{quiet_labels.count(controls)} were on plates whose controls failed",
        "all of them needing higher doses",
        f"(a few minutes). They flag {sum(d['flagged_rows'] for d in published_draws()[1:]):,}",
    ])  # fmt: skip
    # "all of them needing higher doses": the first fit is at the top edge of every row.
    assert all(r.taken["first_fit"][1] > FIRST_TOP / LIMITS["edge_fold"] for r in flagged)
    flat_flagged_ip1 = [r for r in flagged if r.assay == "ip1" and r.hidden.response < 0.1]
    quoted(readme, [
        f"so flat rows get a second series too ({len(flat_flagged_ip1)} of the "
        f"{ip1['moved']['flagged_rows']} flagged IP-1 rows have a hidden response under 0.1)",
        f"| What you do with the {moved['flagged_rows']} flagged rows |",
        f"Against it, {moved['second_plates']} second plates buy {moved[right] - inside[right]} "
        f"more right midpoints and remove {inside[wrong] - moved[wrong]} wrong ones",
        f"Of the {moved['flagged_rows'] - moved['midpoints_reported']} rows left without a "
        f"midpoint, {moved['called_no_response']} stay under half the reference response, "
        f"{moved['failed_controls']} are on second plates whose controls failed, and "
        f"{moved['still_open']} goes to a person",
        f"The {moved[wrong]} wrong is 1 draw of a model that favors the fit",
        f"IP-1 alone ({ip1['moved']['flagged_rows']} rows on {ip1['moved']['second_plates']} "
        f"plates) gives {ip1['moved'][right]} right and {ip1['moved'][wrong]} wrong for the "
        f"rule, against {ip1['first_fit_inside'][right]} and "
        f"{ip1['first_fit_inside'][wrong]} for the fair baseline",
    ])  # fmt: skip


def test_the_text_quotes_the_rules_mistakes_on_first_plates(screen):
    counts, rows = compare.first_pass(screen), compare.first_rows(screen)
    ip1, got = counts["ip1"], counts["all"]
    passed = got["plates"] - got["plates_failed_controls"]
    assert got["rows_judged"] == len(rows) == 16 * passed
    labels = ("midpoints_reported", "called_no_response", "review", "flagged")
    assert sum(got[k] for k in labels) == got["rows_judged"]
    found = ("target_flagged", "target_called_no_response", "target_reported")
    assert sum(got[k] for k in found) == got["target_rows"]
    # The 3 assays test the same peptides, so these rows are fewer peptides.
    edge = FIRST_TOP / LIMITS["edge_fold"]
    target = [r for r in rows if r.responds and r.hidden.midpoint > edge]
    peptides = {(r.plate, r.number) for r in target}
    all_peptides = sim_assay.POSITIONS * len(ROWS)
    for plate in range(1, sim_assay.POSITIONS + 1):
        slopes = [[p.slope for p in sim_assay.hidden_peptides(a, plate)] for a in sim_assay.ASSAYS]
        assert slopes[0] == slopes[1] == slopes[2]
    assert len(target) == got["target_rows"]
    off = [
        max(r.curve.midpoint / r.hidden.midpoint, r.hidden.midpoint / r.curve.midpoint)
        for r in rows
        if r.label == curves.USABLE and not compare.is_right(r.curve.midpoint, r.hidden)
    ]
    missed = [r.hidden.response for r in rows if r.label == curves.NO_RESPONSE and r.responds]
    close = [response for response in missed if response <= 0.55]
    assert len(off) == got["over_2_fold_off"]
    example = next(r for r in rows if (r.assay, r.plate, ROWS[r.number]) == ("ip1", 8, "I"))
    assert example.label == curves.NO_RESPONSE and compare.above_top_edge(example, CARD)
    page, readme = (REPO / "docs/expert-calls.md").read_text(), (REPO / "README.md").read_text()
    quoted(page, [
        f"judges {got['plates']} simulated first plates",
        f"Of these, {passed} pass their controls "
        f"({ip1['plates'] - ip1['plates_failed_controls']} of {ip1['plates']} for IP-1). The "
        f"rule would repeat the other {got['plates_failed_controls']}",
        f"The {passed} plates flag {got['flagged']} rows",
        f"Of the {got['midpoints_reported']} midpoints it reports, {len(off)} are wrong "
        f"({min(off):.1f} to {max(off):.1f}-fold off)",
        f"Of the {got['called_no_response']} rows it drops, {len(missed)} respond",
        f"The hidden response of {len(close)} of them is 0.50 to 0.55",
        f"{got['target_rows']} rows respond at least half",
        f"They come from {len(peptides)} peptides, because the {len(sim_assay.ASSAYS)} assays "
        f"test the same {all_peptides}",
        f"The rule flags {got['target_flagged']} of these rows and drops "
        f"{got['target_called_no_response']}. It reports the other {got['target_reported']} "
        f"straight away, and all {got['target_reported_within_2_fold']} are right",
        f"it drops {got['dropped_above_edge']} rows whose fitted midpoint is above a third",
        f"Of those, {got['dropped_above_edge_but_responding']} respond at least half",
        f"row I reaches {example.curve.response[-1]:.2f} at 100 nM and its hidden response is "
        f"{example.hidden.response:.2f}, but the fit levels off at {example.curve.plateau:.2f}",
        f"they would add {got['second_plate_would_be_right']} right midpoints and "
        f"{got['second_plate_would_be_wrong']} wrong ones, and take "
        f"{got['second_plates_if_they_moved_too']} second plates instead of "
        f"{got['second_plates']}",
    ])  # fmt: skip
    quoted(readme, [
        f"In the simulated screen ({len(sim_assay.ASSAYS)} assays, {got['plates']} first "
        f"plates, {passed} with passing controls), the rule flags {got['flagged']} rows on "
        f"{got['second_plates']} plates",
        f"{len(off)} of the {got['midpoints_reported']} midpoints it reports there are wrong, "
        f"and {len(missed)} of the {got['called_no_response']} rows it drops respond",
    ])  # fmt: skip


def test_the_text_quotes_the_500_other_draws():
    draws = published_draws()[1:]

    def total(key):
        return sum(line[key] for line in draws)

    def wrong(choice):
        bad = total(f"{choice}_wrong")
        return f"{100 * bad / (bad + total(f'{choice}_right')):.1f}%"

    def share(part, whole):
        return f"{100 * total(part) / total(whole):.1f}%"

    page, readme = (REPO / "docs/expert-calls.md").read_text(), (REPO / "README.md").read_text()
    facts = []
    for choice, text in PAGE_CHOICES.items():
        found = 100 * total(f"{choice}_right") / total("flagged_rows")
        facts.append(f"| {text} | {found:.0f}% | {wrong(choice)} |")
    with_1_wrong = sum(1 for line in draws if line["moved_wrong"])
    assert max(line["moved_wrong"] for line in draws) == 2
    for line in draws:
        others = ("same", "same_inside", "first_fit_inside")
        assert line["moved_right"] > max(line[f"{choice}_right"] for choice in others)
    beats = sum(1 for line in draws if line["moved_right"] > line["first_fit_right"])
    silent = "called_no_response"
    quoted(page, facts + [
        f"### {len(draws)} other random draws",
        f"In {with_1_wrong} of the {len(draws)} draws, the rule reports at least 1 wrong "
        "midpoint for a moved row, and never more than 2",
        f"every first fit in {beats} of the {len(draws)} draws",
        f"{share(f'moved_{silent}_but_responding', f'moved_{silent}')} of their "
        "`no_response` calls when the doses move, and "
        f"{share(f'same_{silent}_but_responding', f'same_{silent}')} at the same doses",
        "Of the midpoints they report, "
        f"{share('first_plates_over_2_fold_off', 'first_plates_reported')} are wrong",
        "Of the rows they drop, "
        + share(f"first_plates_{silent}_but_responding", f"first_plates_{silent}")
        + " respond",
    ])  # fmt: skip
    quoted(readme, [
        f"Over {len(draws)} other random draws, {wrong('moved')} of the midpoints the rule "
        "reports for moved rows are wrong. Fits inside the doses are wrong "
        f"{wrong('same_inside')} of the time with a second plate at the same doses, and "
        f"{wrong('first_fit_inside')} without one. Every first fit is wrong "
        f"{wrong('first_fit')} of the time",
    ])  # fmt: skip


def test_the_figure_is_what_the_code_draws():
    assert (REPO / "docs" / "second_plate.svg").read_text() == figure.draw()
    assert "midpoint 54.7 nM" in figure.draw() and "top dose, 100 nM" in figure.draw()


def test_the_rule_table_on_the_page_uses_the_cards_limits():
    tips = SERIES["tips_in_rack"]
    up, down = (len({m["action_id"] for m in series_for({"J": top})["moves"]}) // 10
                for top in (HIGH_TOP, FIRST_TOP / 64))  # fmt: skip
    quoted((REPO / "docs/expert-calls.md").read_text(), [
        f"Z prime is under {LIMITS['z_prime_min']}, or a control CV is over "
        f"{LIMITS['control_cv_max_percent']}%",
        f"differ by more than {LIMITS['duplicate_gap_max']}, or the fit is off by more than "
        f"{LIMITS['fit_rms_max']:.2f}",
        "levels off below half the reference response",
        f"below {LIMITS['edge_fold']} times the lowest dose",
        f"Second plate, doses {DOSES['shift_fold']}-fold higher",
        f"{SERIES['transfer_uL']} uL into {SERIES['diluent_uL']} uL, then "
        f"{SERIES['mix_cycles']} mixes",
        f"which gives the top of the series: {curves.molar(SERIES['stock_M'])}",
        "(100 nM down to 0.38 pM)",
        f"plate n + {CARD['retest_plate_offset']}",
        f"1 rack of {tips} tips can make the new doses for {tips // up} rows moved up or "
        f"{tips // down} moved down ({up} or {down} tips per row)",
        "ip1 falls, and camp and arr rise",
        f"a midpoint ({100 * (10**curves._GRID_STEP - 1):.0f}% apart) and a slope "
        f"({min(curves._SLOPES)} to {max(curves._SLOPES)})",
        f"the highest midpoint it tries is {curves.highest_tried(FIRST_TOP, DOSES) * 1e9:.1f} nM",
    ])  # fmt: skip
    assert f"{FIRST[0][0] * 1e12:.2f}" == "0.38" and LIMITS["response_min"] == 0.5


def test_the_readme_gives_the_cards_4_parts_word_for_word():
    readme = (REPO / "README.md").read_text()
    for part in ("saw", "rule", "action", "check"):
        assert f"| **{part.title()}** | {CARD[part]} |" in readme


def test_the_command_in_the_readme_is_installed():
    assert (
        'plr-mcp-second-plate = "plr_mcp.expert.demo:main"' in (REPO / "pyproject.toml").read_text()
    )


# --------------------------------------------------------------- C the rule


def curve(**changes):
    """A curve every limit accepts."""
    base = curves.Curve(
        row="A",
        response=(0.0,) * 10,
        duplicate_gap=0.1,
        midpoint=1e-8,
        plateau=0.9,
        slope=1.0,
        rms=0.02,
        lowest_dose=FIRST[0][0],
        top_dose=FIRST_TOP,
        bracketed=True,
    )
    return replace(base, **changes)


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({}, curves.USABLE),
        ({"midpoint": FIRST_TOP / 3}, curves.USABLE),
        ({"midpoint": FIRST_TOP / 2.99}, curves.NEEDS_HIGHER),
        ({"midpoint": FIRST[0][0] * 3}, curves.USABLE),
        ({"midpoint": FIRST[0][0] * 2.99}, curves.NEEDS_LOWER),
        ({"plateau": 0.5}, curves.USABLE),
        ({"plateau": 0.499}, curves.NO_RESPONSE),
        ({"plateau": 0.499, "midpoint": FIRST_TOP}, curves.NO_RESPONSE),  # even if still rising
        ({"plateau": 0.499, "midpoint": FIRST[0][0]}, curves.NO_RESPONSE),
        ({"duplicate_gap": 0.35}, curves.USABLE),
        ({"duplicate_gap": 0.351, "midpoint": FIRST_TOP}, curves.REVIEW),
        ({"rms": 0.1}, curves.USABLE),
        ({"rms": 0.101, "plateau": 0.1}, curves.REVIEW),
        ({"too_tall": True}, curves.REVIEW),
        ({"too_tall": True, "midpoint": FIRST_TOP}, curves.NEEDS_HIGHER),
        ({"too_tall": True, "plateau": 0.1}, curves.NO_RESPONSE),
        ({"bracketed": False}, curves.REVIEW),
        ({"bracketed": False, "midpoint": FIRST_TOP}, curves.NEEDS_HIGHER),
    ],
)
def test_the_label_limits(changes, expected):
    assert curves.label(curve(**changes), LIMITS) == expected


def test_only_flagged_rows_move_and_only_to_the_caps():
    for what in (curves.USABLE, curves.NO_RESPONSE, curves.REVIEW, curves.FAILED_CONTROLS):
        assert curves.next_top(FIRST_TOP, what, DOSES) == FIRST_TOP
    assert near(curves.next_top(FIRST_TOP, curves.NEEDS_HIGHER, DOSES), HIGH_TOP)
    assert curves.next_top(HIGH_TOP, curves.NEEDS_HIGHER, DOSES) == DOSES["top_max_M"]
    assert near(curves.next_top(FIRST_TOP, curves.NEEDS_LOWER, DOSES), FIRST_TOP / 64)
    assert curves.next_top(1e-9, curves.NEEDS_LOWER, DOSES) == DOSES["top_min_M"]


def test_a_plate_whose_controls_fail_has_no_curves_and_moves_nothing():
    result = curves.judge(sim_assay.simulate_read("ip1", 21, FIRST), CARD)
    assert result.passed is False and result.curves == {} and result.flagged() == []
    assert set(result.labels.values()) == {curves.FAILED_CONTROLS}
    # Vehicle and reference wells that read the same are a failed plate, not a crash.
    flat = curves.judge([1000.0] * curves.N_WELLS, CARD)
    assert flat.passed is False and flat.controls.z_prime == -math.inf


@pytest.mark.parametrize("limit", ["z_prime_min", "control_cv_max_percent"])
def test_each_control_limit_can_fail_a_plate(limit):
    signal = sim_assay.simulate_read("ip1", 1, FIRST)
    card = copy.deepcopy(CARD)
    assert curves.judge(signal, card).passed
    card["limits"][limit] = 0.99 if limit == "z_prime_min" else 4.0  # plate 1 has a CV of 4.4%
    assert not curves.judge(signal, card).passed


def clean_read(rows=None, tops=None, assay="camp", slope=1.0, start=0.0):
    """384 signals with no noise. `rows` gives some rows a (midpoint, response); the
    rest are flat. `tops` gives some rows another top dose. Curves begin at `start`."""
    vehicle, reference, _ = sim_assay.ASSAYS[assay]
    out = []
    for name in ROWS:
        midpoint, response = (rows or {}).get(name, (1e-8, start))
        doses = curves.series_doses((tops or {}).get(name, FIRST_TOP), DOSES)
        parts = [d**slope / (midpoint**slope + d**slope) for d in doses]
        shape = [start + (response - start) * part for part in parts]
        fractions = [0.0, 0.0, *shape, *shape, 1.0, 1.0]
        out += [vehicle + (reference - vehicle) * f for f in fractions]
    return out


@pytest.mark.parametrize(
    "assay, columns, cv",
    [("camp", curves.VEHICLE_COLS, "vehicle_cv"), ("ip1", curves.REFERENCE_COLS, "reference_cv")],
)
def test_either_control_cv_alone_fails_a_plate(assay, columns, cv):
    signal = clean_read(assay=assay)
    for r in range(len(ROWS)):
        for col in columns:
            signal[r * curves.N_COLS + col] *= 1.25 if r % 2 else 0.75
    result = curves.judge(signal, CARD)
    assert result.controls.z_prime > LIMITS["z_prime_min"] and not result.passed
    failed = {c: getattr(result.controls, c) > 20 for c in ("vehicle_cv", "reference_cv")}
    assert failed.pop(cv) and not any(failed.values())


@pytest.mark.parametrize(
    "responses, halves",  # whether the 2 lowest doses, and the 2 highest, are as they should be
    [
        ([0, 0, 0, 0, 0.5, 1, 1, 1, 1, 1], (True, True)),
        ([0.6, 0.6, 0, 0, 0.5, 1, 1, 1, 1, 1], (False, True)),
        ([0, 0, 0, 0.5, 1, 1, 1, 1, 0.1, 0.1], (True, False)),
    ],
)
def test_a_midpoint_must_be_bracketed_on_both_sides(responses, halves):
    signal = clean_read()
    vehicle, reference, _ = sim_assay.ASSAYS["camp"]
    for start in curves.DOSE_COLS:
        for d, response in enumerate(responses):
            signal[start + d] = vehicle + (reference - vehicle) * response
    fit = curves.fit_row(signal, 0, curves.read_controls(signal), FIRST_TOP, DOSES)
    half = fit.plateau / 2
    assert (sum(responses[:2]) / 2 < half, half < sum(responses[-2:]) / 2) == halves
    assert fit.bracketed is all(halves)


def test_a_moved_row_is_judged_at_its_moved_doses():
    for top in (HIGH_TOP, FIRST_TOP, FIRST_TOP / 64):
        signal = clean_read({"A": (top / 100, 0.9)}, {"A": top})
        fit = curves.fit_row(signal, 0, curves.read_controls(signal), top, DOSES)
        assert near(fit.top_dose, top) and near(fit.lowest_dose, top / 4**9)
        assert near(fit.midpoint, top / 100, rel=0.07)
        assert near(curves.highest_tried(top, DOSES), 3.814697265625 * top)


def test_every_turned_plate_still_passes_its_controls_and_goes_the_wrong_way(screen):
    """The controls cannot see a plate turned 180 degrees. Only its direction gives it away."""
    for assay, (vehicle, reference, _) in sim_assay.ASSAYS.items():
        way = "falls" if reference < vehicle else "rises"
        assert CARD["assay_signal"][assay] == way
    assert set(CARD["assay_signal"]) == set(sim_assay.ASSAYS)
    passed = [key for key, result in screen.plates.items() if result.passed]
    assert len(passed) == 81
    for assay, plate in passed:
        signal = sim_assay.simulate_read(assay, plate, FIRST)
        turned = curves.judge(signal[::-1], CARD)
        assert screen.plates[assay, plate].controls.signal == CARD["assay_signal"][assay]
        assert turned.passed and turned.controls.signal != CARD["assay_signal"][assay]


def test_swapped_rows_cannot_be_caught_as_the_page_says():
    signal = sim_assay.simulate_read("ip1", 1, FIRST)
    rows = [signal[r * curves.N_COLS : (r + 1) * curves.N_COLS] for r in range(len(ROWS))]
    swapped = curves.read_controls([v for row in reversed(rows) for v in row])
    right = curves.read_controls(signal)
    assert near(swapped.z_prime, right.z_prime) and swapped.signal == right.signal
    quoted((REPO / "docs/expert-calls.md").read_text(), ["swapped rows, such as A and P"])


@pytest.mark.parametrize(
    "hidden_nm, response, slope, fitted_nm",
    [
        (55, 2.4, 1.0, 21.45),
        (79.4, 2.4, 1.0, 30.3),
        (69.2, 1.5, 0.65, 30.3),
        (57.5, 1.45, 0.66, 27.01),
        (199.5, 3.0, 0.65, 30.3),  # its midpoint is twice the top dose
    ],
)
def test_a_curve_too_tall_for_the_fit_goes_to_a_person(hidden_nm, response, slope, fitted_nm):
    """These curves still rise at the top dose, and the fit's height limit bends their
    midpoints to under a third of it. All of them used to be reported."""
    signal = clean_read({"A": (hidden_nm * 1e-9, response)}, slope=slope)
    result = curves.judge(signal, CARD, rows=[0])
    fit = result.curves[0]
    assert fit.response[-1] > 1.1 * fit.response[-2]
    assert fit.midpoint < FIRST_TOP / 3 and near(fit.midpoint * 1e9, fitted_nm, rel=2e-3)
    assert hidden_nm * 1e-9 / fit.midpoint > 2 and fit.bracketed and fit.too_tall
    assert result.labels[0] == curves.REVIEW


def test_no_tall_curve_is_reported_wrong_and_published_rows_are_not_tall(screen):
    tall = 0
    for slope in (0.6, 0.8, 1.0, 1.4, 1.7):
        for response in (1.5, 1.7, 2.0, 2.5, 3.0):
            for tenths in range(-90, -65, 2):
                hidden = 10 ** (tenths / 10)
                signal = clean_read({"A": (hidden, response)}, slope=slope)
                result = curves.judge(signal, CARD, rows=[0])
                tall += result.curves[0].too_tall
                if result.labels[0] == curves.USABLE:
                    fit = result.curves[0].midpoint
                    assert max(fit / hidden, hidden / fit) < 2, (slope, response, hidden)
    assert tall > 200
    reported = [r for r in compare.first_rows(screen) if r.label == curves.USABLE]
    assert max(r.curve.plateau for r in reported) < 1.2
    quoted((REPO / "docs/expert-calls.md").read_text(), [
        f"levels off between 0 and {curves._PLATEAU_MAX} times the reference",
        f"A curve taller than {curves._PLATEAU_MAX} times the reference would fit better",
    ])  # fmt: skip


def test_a_row_that_starts_above_vehicle_can_be_reported_wrong_as_the_page_says():
    off = {}
    for start, response, hidden in ((0.1, 1.03, 226e-9), (0.2, 0.6, 2e-9)):
        signal = clean_read({"A": (hidden, response)}, start=start, slope=0.8)
        result = curves.judge(signal, CARD, rows=[0])
        assert result.labels[0] == curves.USABLE
        fit = result.curves[0].midpoint
        off[start] = max(fit / hidden, hidden / fit)
    assert off[0.1] > 10 and off[0.2] > 40 and 226e-9 > FIRST_TOP
    quoted((REPO / "docs/expert-calls.md").read_text(), [
        "a row that starts 0.1 above vehicle can be reported more than 10-fold off, even when its "
        "midpoint is above the top dose. From a start of 0.2, it can be more than 40-fold off",
    ])  # fmt: skip


def test_a_shallow_curve_can_be_reported_wrong_as_the_page_says():
    worst = {}
    for slope in (0.5, 0.6, 1.0, 1.7):
        off = [1.0]
        for tenths in range(-115, -70):
            hidden = 10 ** (tenths / 10)
            signal = clean_read({"A": (hidden, 0.8)}, slope=slope)
            result = curves.judge(signal, CARD, rows=[0])
            if result.labels[0] == curves.USABLE:
                fit = result.curves[0].midpoint
                off.append(max(fit / hidden, hidden / fit))
        worst[slope] = max(off)
    assert worst.pop(0.5) > 2 and all(fold < 1.1 for fold in worst.values())
    quoted((REPO / "docs/expert-calls.md").read_text(), [
        "a curve with a slope of 0.5 or less can be reported more than 2-fold off",
    ])  # fmt: skip


def test_concentrations_read_like_concentrations():
    shown = [curves.molar(v) for v in (6.4e-6, 1e-7, 5.4656e-8, 2.44e-11, 9.996e-10, 1e-9)]
    assert shown == ["6.4 uM", "100 nM", "54.7 nM", "24.4 pM", "1 nM", "1 nM"]


# -------------------------------------------------------- D the dose series


def series_for(tops=None, prefix="d1"):
    return worklist({"J": HIGH_TOP} if tops is None else tops, CARD, prefix)


def test_the_worklist_makes_the_moved_doses_with_a_new_tip_and_mixes_every_step():
    work = series_for()
    doses = doses_made(work, work["moves"], CARD)["J"]
    assert all(near(a, b) for a, b in zip(doses, curves.series_doses(HIGH_TOP, DOSES)))
    tools = [m["tool"] for m in work["moves"]]
    assert len(tools) == 90 and tools.count("plr_pick_up_tips") == 9
    tips = [m["arguments"]["wells"] for m in work["moves"] if m["tool"] == "plr_pick_up_tips"]
    assert len(set(tips)) == 9
    ids = [m["action_id"] for m in work["moves"]]
    assert len(set(ids)) == 90 and ids[0] == "d1.001" and ids[-1] == "d1.090"
    assert tools.count("plr_dispense") == 9 * (1 + SERIES["mix_cycles"])
    # Moving 64-fold (4 x 4 x 4) starts the same series 3 wells earlier.
    assert (work["dose_wells"]["J"][-1], work["dose_wells"]["J"][0]) == ("J1", "J10")
    same = series_for({"J": FIRST_TOP})
    assert (same["dose_wells"]["J"][-1], same["dose_wells"]["J"][0]) == ("J4", "J13")


def test_every_dose_shift_the_rule_can_ask_for_is_made_exactly():
    for top in (HIGH_TOP, FIRST_TOP, FIRST_TOP / 64):
        work = series_for({"A": top, "P": top})
        for doses in doses_made(work, work["moves"], CARD).values():
            assert all(near(a, b) for a, b in zip(doses, curves.series_doses(top, DOSES)))
    mixed = series_for({"B": HIGH_TOP, "C": FIRST_TOP / 64})
    by_row = demo._by_row(mixed)
    assert {row: len(moves) for row, moves in by_row.items()} == {"B": 90, "C": 150}
    assert by_row["B"] + by_row["C"] == mixed["moves"]


@pytest.mark.parametrize(
    "tops, prefix, why",
    [
        ({"J": DOSES["top_max_M"]}, "d1", "not a 4-fold step"),
        ({"J": 3e-7}, "d1", "not a 4-fold step"),
        ({"J": HIGH_TOP / 4**15}, "d1", "a row has 24"),
        ({"J": HIGH_TOP}, "x" * 61, "too long"),
    ],
)
def test_a_series_that_cannot_be_made_is_refused(tops, prefix, why):
    with pytest.raises(SeriesError, match=why) as caught:
        worklist(tops, CARD, prefix)
    assert not isinstance(caught.value, SeriesTooLarge)


@pytest.mark.parametrize(
    "up, down, fits",
    [(10, 0, True), (11, 0, False), (0, 6, True), (0, 7, False), (5, 3, True), (5, 4, False)],
)
def test_1_rack_of_tips_limits_how_many_rows_can_move(up, down, fits):
    tops = {row: HIGH_TOP for row in ROWS[:up]}
    tops.update({row: FIRST_TOP / 64 for row in ROWS[up : up + down]})
    if fits:
        assert len(worklist(tops, CARD, "d1")["moves"]) == 90 * up + 150 * down
    else:
        with pytest.raises(SeriesTooLarge, match="96 tips"):
            worklist(tops, CARD, "d1")


def test_a_series_that_would_make_other_doses_is_never_handed_out():
    card = copy.deepcopy(CARD)
    card["series"]["diluent_uL"] = 16  # a 3-fold series, not the 4-fold one the card plans
    with pytest.raises(SeriesError, match="does not make its planned doses"):
        worklist({"J": HIGH_TOP}, card, "d1")


def test_the_worklist_says_how_to_load_and_stamp_it():
    work = series_for({"B": HIGH_TOP, "C": FIRST_TOP / 64})
    assert work["load"] == LOAD and work["to_assay_plate"] == TO_ASSAY_PLATE
    quoted(LOAD, [
        "unused tips", "new, empty plate", "N times final_M", "nothing to load",
        "Wells with final_M 0 hold diluent without peptide, matched to the vehicle",
    ])  # fmt: skip
    quoted(TO_ASSAY_PLATE, [
        "Use this new plate, not the one that held the first doses",
        "cannot tell which plate was used, or that every well was 1 off",
        "reference in columns 23-24 of all 16 rows, even if only 1 row moved",
    ])  # fmt: skip
    # final_M is the final dose: nothing in the worklist is called M, or is a stock strength.
    assert work["start"]["B1"] == {"uL": 32, "final_M": SERIES["stock_M"]}
    assert work["start"]["B2"] == {"uL": 24, "final_M": 0.0}
    assert work["deck"]["arguments"] == {
        "tip_rack": SERIES["tip_rack"], "plate": SERIES["plate"],
        "tip_rail": 1, "plate_rail": 10, "home": False,
    }  # fmt: skip
    first, last = (tuple(c + 1 + d for c in curves.DOSE_COLS) for d in (0, DOSES["points"] - 1))
    assert f"columns {first[0]} and {first[1]} of the same row" in TO_ASSAY_PLATE
    assert f"columns {last[0]} and {last[1]}" in TO_ASSAY_PLATE
    page = (REPO / "docs/expert-calls.md").read_text()
    quoted(page, [f"columns {first[0]} and {first[1]} of the same row on the assay plate",
                  f"columns {last[0]} and {last[1]}"])  # fmt: skip
    # The series runs the other way round: the lowest dose is in the highest column.
    for row, top_well, low_well in (("B", "B1", "B10"), ("C", "C7", "C16")):
        wells = work["dose_wells"][row]
        assert (wells[-1], wells[0]) == (top_well, low_well)
        assert [int(w[1:]) for w in wells] == sorted((int(w[1:]) for w in wells), reverse=True)


def test_a_stock_loaded_at_its_final_dose_is_not_caught_as_the_page_says():
    """The read cannot show that every dose was 10 times too weak, so the page warns about it."""
    planned = curves.series_doses(HIGH_TOP, DOSES)
    row, found = ROWS.index("J"), {}
    tops = [HIGH_TOP if r == row else FIRST_TOP for r in range(len(ROWS))]
    for dilution in (1, 10):
        plate = moved_plate("J", [dose / dilution for dose in planned])
        result = curves.judge(sim_assay.simulate_read("ip1", 31, plate), CARD, tops, [row])
        assert result.labels[row] == curves.USABLE
        found[dilution] = f"{result.curves[row].midpoint * 1e9:.3g} nM"
    quoted((REPO / "docs/expert-calls.md").read_text(),
           [f"the check still settles, but at {found[10]} instead of {found[1]}"])  # fmt: skip


def test_a_full_rack_of_tips_and_the_longest_id_still_work():
    work = worklist(dict.fromkeys("ABCDEFGHIJ", HIGH_TOP), CARD, "x" * 60)
    assert len(work["moves"]) == 900
    for move in work["moves"]:
        runlog.check_id(move["action_id"])


def change(n, **arguments):
    """Change the arguments of move n (from 1)."""

    def edit(moves):
        moves[n - 1]["arguments"].update(arguments)

    return edit


def drop(first, last):
    """Leave out moves first to last (from 1)."""

    def edit(moves):
        del moves[first - 1 : last]

    return edit


# 1 step is: 1 tip on, 2 aspirate, 3 dispense, 4 to 9 mix 3 times, 10 tip off.
MISTAKES = {
    "no mix": (drop(4, 9), "J2 was not mixed"),
    "only 2 mixes": (drop(8, 9), "J2 was not mixed"),
    "mixes too little": (
        lambda moves: [change(n, volume=5)(moves) for n in range(4, 10)],
        "J2 was not mixed",
    ),
    "mixes just under half of the well": (
        lambda moves: [change(n, volume=15.9)(moves) for n in range(4, 10)],
        "J2 was not mixed",
    ),
    "no mix in the last well": (drop(84, 89), "J10 was not mixed"),
    "tip used again": (
        lambda moves: [change(n, wells="A1")(moves) for n in (11, 20)],
        "tip A1 was used before",
    ),
    "a later tip used again": (
        lambda moves: [change(n, wells="B1")(moves) for n in (81, 90)],
        "tip B1 was used before",
    ),
    "the same tip under another name": (
        lambda moves: [change(n, wells="A1:A1")(moves) for n in (11, 20)],
        "a step uses 1 tip",
    ),
    "a whole column of tips": (
        lambda moves: [change(n, wells="A1:H1")(moves) for n in (1, 10)],
        "a step uses 1 tip",
    ),
    "a tip place that is not in the rack": (change(1, wells="A13"), "a step uses 1 tip"),
    "a tip that mixes 1 well and then another": (
        lambda moves: moves.extend(
            {"tool": tool, "arguments": arguments, "action_id": "more"}
            for tool, arguments in [
                ("plr_pick_up_tips", {"wells": "H12"}),
                ("plr_aspirate", {"wells": "J1", "volume": 8}),
                ("plr_dispense", {"wells": "J1", "volume": 8}),
                ("plr_aspirate", {"wells": "J10", "volume": 8}),
            ]
        ),
        "tip H12 was in J1, so it would carry peptide into J10",
    ),
    "1 tip for the whole series": (drop(10, 11), "has been in J1 and J2"),
    "tip goes back to the stock": (
        lambda moves: [change(n, wells="J1")(moves) for n in (4, 5)],
        "has been in J1 and J2, so it would carry peptide into J1",
    ),
    "well overfilled": (
        lambda moves: [change(n, volume=30)(moves) for n in (2, 3)],
        "54 uL is more than J2 holds",
    ),
    "more than the tip holds": (change(2, volume=51), "more than the tip holds"),
    "more than the well holds": (change(4, volume=45), "J2 holds only 32 uL"),
    "dispenses more than it took": (change(3, volume=12), "does not hold 12 uL"),
    "dispenses less than it took": (change(3, volume=4), "does not hold 4 uL"),
    "dispenses with an empty tip": (drop(2, 2), "does not hold 8 uL"),
    "aspirates twice": (drop(3, 3), "already liquid in the tip"),
    "drops a tip with liquid in it": (drop(9, 9), "still liquid in the tip"),
    "no tip": (drop(1, 1), "no tip on the channel"),
    "never drops its tip": (drop(10, 10), "tip A1 is still on"),
    "leaves the last tip on": (drop(90, 90), "after move 89: tip A2 is still on"),
    "drops another tip": (change(10, wells="H12"), "the tip on the channel is A1"),
    "uses a well nobody filled": (change(3, wells="J24"), "nothing says what J24 held"),
    "8 wells at once": (change(2, wells="A1:H1"), "nothing says what A1:H1 held"),
    "a tool the replay does not know": (
        lambda moves: moves[1].update(tool="plr_transfer"),
        "does not know what that tool does",
    ),
}


@pytest.mark.parametrize("name", MISTAKES)
def test_each_named_mistake_is_refused_for_its_own_reason(name):
    edit, why = MISTAKES[name]
    work = series_for()
    edit(work["moves"])
    with pytest.raises(SeriesError, match=why):
        doses_made(work, work["moves"], CARD)


def test_a_wrong_volume_changes_the_doses_and_then_the_read():
    """The second read follows the moves, so a wrong move shows up in the curve."""
    work = series_for()
    for n in (2, 3):  # the first transfer moves 2 uL, not 8
        change(n, volume=2)(work["moves"])
    weak = doses_made(work, work["moves"], CARD)["J"]
    assert near(weak[-1], HIGH_TOP) and near(weak[-2], HIGH_TOP * 2 / 26)
    right = curves.series_doses(HIGH_TOP, DOSES)
    row = ROWS.index("J")
    fitted = {}
    for name, doses in (("right", right), ("wrong", weak)):
        plate = list(FIRST)
        plate[row] = doses
        signal = sim_assay.simulate_read("ip1", 31, plate)
        tops = [HIGH_TOP if r == row else FIRST_TOP for r in range(16)]
        fitted[name] = curves.judge(signal, CARD, tops, [row]).curves[row]
    # Every dose below the top is now 3.25 times weaker than planned, so a fit
    # that trusted the plan would report a midpoint that is far too high.
    assert fitted["wrong"].midpoint > 2 * fitted["right"].midpoint


def test_liquid_is_never_taken_from_a_well_that_was_not_mixed():
    """F4 of a series moved lower holds no dose, so only this rule can catch its missing mix."""
    work = series_for({"F": FIRST_TOP / 64})
    assert "F4" not in work["dose_wells"]["F"]
    del work["moves"][23:29]  # the 3 mixes of the 3rd step, which fills F4
    with pytest.raises(SeriesError, match="F4 was not mixed, so what was taken from it"):
        doses_made(work, work["moves"], CARD)


def test_every_tip_is_remembered_not_only_the_first_ones():
    work = series_for({"J": HIGH_TOP, "P": HIGH_TOP})
    tips = [m for m in work["moves"] if m["tool"] in ("plr_pick_up_tips", "plr_drop_tips")]
    assert tips[16]["arguments"] == {"wells": "A2"}  # the 9th tip
    for move in tips[34:36]:  # the last step uses it again
        move["arguments"]["wells"] = "A2"
    with pytest.raises(SeriesError, match="tip A2 was used before"):
        doses_made(work, work["moves"], CARD)


def step_of(tip, source, dest, volume, mixes, mix_volume):
    """The moves of 1 step, for made()."""
    calls = [("plr_pick_up_tips", {"wells": tip})]
    calls.append(("plr_aspirate", {"wells": source, "volume": volume}))
    calls.append(("plr_dispense", {"wells": dest, "volume": volume}))
    for _ in range(mixes):
        for tool in ("plr_aspirate", "plr_dispense"):
            calls.append((tool, {"wells": dest, "volume": mix_volume}))
    calls.append(("plr_drop_tips", {"wells": tip}))
    return [{"tool": tool, "arguments": arguments} for tool, arguments in calls]


def test_new_liquid_starts_the_mix_count_again_and_empty_wells_hold_no_dose():
    start = {"J1": {"uL": 16, "final_M": 4e-6}, "J2": {"uL": 24, "final_M": 0.0}}
    once = step_of("A1", "J1", "J2", 8, 3, 16)
    assert near(made(start, once, SERIES)["J2"], 1e-6)
    # J2 was mixed 3 times, then got more liquid and only 1 more mix.
    assert "J2" not in made(start, once + step_of("B1", "J1", "J2", 8, 1, 20), SERIES)
    twice = made(start, once + step_of("B1", "J1", "J2", 8, 3, 20), SERIES)
    assert near(twice["J2"], 1.6e-6) and "J1" not in twice  # J1 is empty now


def as_recorded(work, first_seq=10):
    """What ran_after returns when exactly this worklist ran."""
    deck = {"backend": None, "host": None, **work["deck"]["arguments"]}
    ran = [{"tool": SETUP_TOOL, "arguments": deck, "action_id": "auto-1", "seq": first_seq}]
    for n, move in enumerate(work["moves"], start=1):
        ran.append({**copy.deepcopy(move), "seq": first_seq + 2 * n})
    return [{**call, "session": "s1", "status": "completed", "simulated": True} for call in ran]


def test_only_exactly_the_worklist_matches():
    work = series_for()
    ran = as_recorded(work)
    assert len(match(work, ran)) == 90
    for unfinished, session in (([], None), (ran[:1], None), (ran[:50], "s1")):
        with pytest.raises(SeriesUnfinished) as caught:
            match(work, unfinished)
        assert caught.value.session == session

    def edited(edit):
        out = copy.deepcopy(ran)
        edit(out)
        return out

    wrong = {
        "ran after the worklist ended": edited(lambda m: m.append({**m[1], "seq": 999})),
        "is not move 5 of": edited(lambda m: m[5]["arguments"].update(volume=19)),
        "is not move 7 of": edited(lambda m: m[7].update(action_id="someone-else")),
        "is not move 2 of": edited(lambda m: m.__setitem__(slice(2, 4), [m[3], m[2]])),
        "is not move 40 of": edited(lambda m: m.pop(40)),
        "is not move 30 of": edited(lambda m: m.insert(30, m[0])),  # a deck setup halfway
        "ran before the worklist's deck setup": edited(lambda m: m.pop(0)),
    }
    for why, moves in wrong.items():
        with pytest.raises(SeriesError, match=why) as caught:
            match(work, moves)
        assert not isinstance(caught.value, SeriesUnfinished)
    for key, value in (
        ("plate", "Cor_96_wellplate_360ul_Fb"),
        ("tip_rack", "hamilton_96_tiprack_1000uL_filter"),
        ("tip_rail", 3),
        ("plate_rail", 20),
        ("home", True),
    ):
        changed = edited(lambda m: m[0]["arguments"].update({key: value}))
        with pytest.raises(SeriesError, match="is not the worklist's deck setup"):
            match(work, changed)


def line(seq, tool, phase="outcome", status="completed", executed="yes", action_id=None):
    return dict(seq=seq, tool=tool, phase=phase, status=status, executed=executed,
                arguments={"wells": "J1"}, action_id=action_id or f"a-{seq}", session="s1",
                simulated=True)  # fmt: skip


def pcr(seq, mode, backend):
    return {**line(seq, PCR_TOOL), "arguments": {"mode": mode, "backend": backend}}


def test_the_replay_takes_every_setup_and_liquid_call_that_ran_or_may_have():
    lines = [
        line(2, "plr_aspirate"),  # before the decision
        line(3, "plr_aspirate", phase="intent", status="started", executed="no", action_id="b"),
        line(4, "plr_aspirate", action_id="b"),
        line(6, "plr_read_plate"),
        line(8, "plr_transfer", status="failed", executed="no"),  # never reached the robot
        line(9, SETUP_TOOL, phase="intent", status="started", executed="no"),  # no outcome
        line(10, SETUP_TOOL),
        line(12, "plr_transfer", status="failed", executed="maybe"),
        line(14, PCR_TOOL),
        pcr(16, "deck", "chatterbox"),  # only its own simulated deck
        {**pcr(18, "deck", "chatterbox"), "simulated": False},
        pcr(20, "pcr1-mm", "chatterbox"),
        # A server started on star can switch its own deck to chatterbox, so its lines say
        # simulated. This call still homes the real arm.
        pcr(22, "deck", "star"),
    ]
    ran = ran_after(lines, 2)
    assert [(call["seq"], call["status"]) for call in ran] == [
        (4, "completed"), (9, "started"), (10, "completed"), (12, "failed"), (14, "completed"),
        (18, "completed"), (20, "completed"), (22, "completed"),
    ]  # fmt: skip
    assert [call["seq"] for call in ran_after(lines, 0)] == [2, 4, 9, 10, 12, 14, 18, 20, 22]
    # A call that had no outcome when it was asked about, and then got one, counts once.
    late = [line(3, "plr_aspirate", phase="intent", status="started", action_id="b"),
            line(5, "plr_aspirate", status="failed", executed="no", action_id="b")]  # fmt: skip
    assert ran_after(late, 0) == []


def test_made_only_knows_mixed_wells():
    work = series_for()
    assert set(made(work["start"], [], SERIES)) == {f"J{n}" for n in range(1, 11)}
    assert "J2" not in made(work["start"], work["moves"][:3] + work["moves"][9:10], SERIES)


# ------------------------------------------- E the steps, through the server


def save_read(folder, assay="ip1", plate=8, doses=FIRST, signal=None, name=None, changes=None):
    read = {"assay": assay, "plate": plate, "simulated": True}
    read["signal"] = sim_assay.simulate_read(assay, plate, doses) if signal is None else signal
    read.update(changes or {})
    name = name or f"{assay}-{plate}.json"
    (folder / "reads").mkdir(exist_ok=True)
    (folder / "reads" / name).write_text(json.dumps(read))
    return name


class Server:
    """The in-process server, its run folder, and helpers to use both."""

    def __init__(self, module, folder):
        self.module, self.folder = module, folder

    def call(self, tool, **arguments):
        return run(self.module.mcp.call_tool(tool, arguments))[1]

    def step(self, step, action_id=None, **arguments):
        arguments["action_id"] = action_id or f"{step}-1"
        return self.call("plr_expert_call", step=step, **arguments)

    def refused(self, why, step, **arguments):
        """This step must be refused, recorded as not run, and hold nothing."""
        before = len(self.lines())
        arguments.setdefault("action_id", f"refused-{before}")  # never used before
        with pytest.raises(ToolError, match=why):
            self.step(step, **arguments)
        new = self.lines()[before:]
        assert [(ln["phase"], ln["executed"]) for ln in new] == [
            ("intent", "no"),
            ("outcome", "no"),
        ]
        assert new[1]["status"] == "failed"
        assert self.call("plr_run_log", last=1)["hold"] is False

    def lines(self):
        record = self.folder / RECORD_FILE
        check = check_record(record.read_bytes() if record.exists() else b"")
        assert check.chain_ok
        return check.lines

    def save(self, *args, **kwargs):
        return save_read(self.folder, *args, **kwargs)

    def evidence(self, reply):
        raw = (self.folder / reply["file"]).read_bytes()
        assert second_plate._sha256(raw) == reply["file_sha256"]
        return json.loads(raw)

    def send(self, work):
        self.call(work["deck"]["tool"], **work["deck"]["arguments"])
        for move in work["moves"]:
            reply = self.call(move["tool"], **move["arguments"], action_id=move["action_id"])
            assert reply["ok"] and reply["replayed"] is False


@pytest.fixture
def server(tmp_path, monkeypatch):
    from plr_mcp import server as module

    monkeypatch.setattr(runlog, "_durable", lambda fd: None)  # durability is tested elsewhere
    monkeypatch.setattr(module, "RUNLOG", RunLog(str(tmp_path), run_id="test-run"))
    monkeypatch.setattr(module, "LAB", Lab(backend="chatterbox"))
    return Server(module, tmp_path)


def test_only_the_moved_rows_matter_but_all_16_need_their_controls():
    """The other rows' sample wells can hold anything, but a plate needs all its controls."""
    plate = moved_plate("J", curves.series_doses(HIGH_TOP, DOSES))
    row = ROWS.index("J")
    tops = [HIGH_TOP if r == row else FIRST_TOP for r in range(len(ROWS))]
    signal = sim_assay.simulate_read("ip1", 31, plate)
    full = curves.judge(signal, CARD, tops, [row])
    vehicle = sim_assay.ASSAYS["ip1"][0]
    empty, no_reference = list(signal), list(signal)
    for r in range(len(ROWS)):
        if r != row:
            for col in range(2, 22):
                empty[r * curves.N_COLS + col] = vehicle
            for col in curves.REFERENCE_COLS:
                no_reference[r * curves.N_COLS + col] = vehicle
    assert curves.judge(empty, CARD, tops, [row]).curves[row] == full.curves[row]
    assert not curves.judge(no_reference, CARD, tops, [row]).passed


def test_an_assay_plate_made_from_the_wrong_wells_is_not_caught_as_the_page_says(flagged):
    """Nothing records how the assay plate was made, so the page gives these numbers."""
    plates, planned = {}, curves.series_doses(HIGH_TOP, DOSES)
    for row in flagged:
        plates.setdefault((row.assay, row.plate), []).append(ROWS.index(row.row))

    def mistake(doses):
        """Every second plate, with these doses in its moved rows, judged as planned."""
        off, settled_wrong, right = [], 0, 0
        for (assay, plate), rows in plates.items():
            tops = [HIGH_TOP if r in rows else FIRST_TOP for r in range(len(ROWS))]
            made = [doses if r in rows else FIRST[r] for r in range(len(ROWS))]
            signal = sim_assay.simulate_read(assay, plate + 30, made)
            result = curves.judge(signal, CARD, tops, rows)
            hidden, wrong = sim_assay.hidden_peptides(assay, plate), 0
            for r in rows:
                if result.labels[r] == curves.USABLE:
                    midpoint = result.curves[r].midpoint
                    if compare.is_right(midpoint, hidden[r]):
                        right += 1
                    else:
                        wrong += 1
                        off.append(midpoint / hidden[r].midpoint)
            done = (curves.USABLE, curves.NO_RESPONSE)
            settled_wrong += wrong > 0 and all(result.labels[r] in done for r in rows)
        return off, settled_wrong, right

    assert mistake(planned)[1:] == (0, 67) and len(plates) == 51
    weak, weak_plates, right = mistake([dose / 4 for dose in planned])
    assert right == 0
    old, old_plates, right = mistake(FIRST[0])
    assert right == 0
    quoted((REPO / "docs/expert-calls.md").read_text(), [
        f"If every well is 1 off, so every dose is 4-fold too weak, all {len(weak)} midpoints it "
        f"reports are wrong, and {weak_plates} of the {len(plates)} plates settle with a wrong one",
        f"If every plate is made from the first plate's doses, all {len(old)} midpoints it "
        f"reports are {min(old):.0f} to {max(old):.0f}-fold too high, and {old_plates} plates "
        "settle with a wrong one",
    ])  # fmt: skip
    # Stamped without reversing the columns, no midpoint is reported at all.
    assert mistake(planned[::-1])[::2] == ([], 0)


def moved_plate(row, doses):
    plate = list(FIRST)
    plate[ROWS.index(row)] = doses
    return plate


def test_the_call_end_to_end_and_every_way_out_of_order(server, monkeypatch, tmp_path):
    first = server.save(plate=8)  # 1 row of ip1 plate 8, G, needs higher doses
    server.refused("use step 'open' first", "decide", read=first)
    server.refused("use step 'open' first", "check", read=first, decision_id="decide-1")
    opened = server.step("open", action_id="open-2")
    assert opened["rule"] == CARD["rule"] and opened["card_sha256"] == opened["file_sha256"]
    assert (tmp_path / opened["file"]).read_bytes() == second_plate.CARD.read_bytes()
    again = server.step("open", action_id="open-3")
    assert "already open since record line" in again["notes"][0]
    server.refused("no decision with action_id", "check", read=first, decision_id="decide-9")
    server.refused("there is no read called", "decide", read="ip1-99.json")

    decided = server.step("decide", action_id="decide-2", read=first)
    assert (decided["decision"], decided["next_plate"]) == ("second_plate", 38)
    assert (decided["move_up"], decided["move_down"], decided["moves"]) == (["G"], [], 90)
    saw = server.evidence(decided)
    row = next(r for r in saw["rows"] if r["row"] == "G")
    assert row["label"] == curves.NEEDS_HIGHER and row["reported_midpoint_M"] is None
    assert row["fit"]["midpoint_M"] > 0 and len(saw["rows"]) == 16
    assert saw["read"]["sha256"] == decided["read_sha256"]
    # The same action_id replays, and nothing new is written.
    replay = server.step("decide", action_id="decide-2", read=first)
    assert replay["replayed"] is True and replay["file_sha256"] == decided["file_sha256"]
    assert decided["recorded_by"] is None
    assert replay["recorded_by"]["session"] == server.module.RUNLOG.session
    # The reply, and so the record, holds every midpoint to report.
    usable = {r["row"]: r["reported_midpoint_M"] for r in saw["rows"] if r["reported_midpoint_M"]}
    assert decided["midpoints_nM"] == {k: float(f"{v * 1e9:.4g}") for k, v in usable.items()}
    dropped = [r["row"] for r in saw["rows"] if r["label"] == curves.NO_RESPONSE]
    assert decided["no_response"] == dropped and len(usable) + len(dropped) == 15
    assert {"I", "J"} <= set(dropped)  # still rising, but the fit levels off below half
    server.refused("was already decided by action_id 'decide-2'", "decide", read=first)  # fmt: skip
    other = server.save(plate=2)
    server.refused("has not been checked yet", "decide", read=other)

    check = dict(read=first, decision_id="decide-2")
    server.refused("none of the worklist's 90 moves has run", "check", **check)
    server.send(saw["worklist"])
    lines = server.lines()
    decided_at = decided["record_seqs"][-1]
    moves = match(saw["worklist"], ran_after(lines, decided_at))
    doses = doses_made(saw["worklist"], moves, CARD)["G"]
    second = server.save(plate=38, doses=moved_plate("G", doses))
    check["read"] = second

    server.refused("this read is ip1 plate 8", "check", **{**check, "read": first})
    wrong_assay = server.save(assay="camp", plate=38)
    server.refused("this read is camp plate 38", "check", **{**check, "read": wrong_assay})  # fmt: skip
    evidence = tmp_path / decided["file"]
    original = evidence.read_bytes()
    evidence.write_bytes(original.replace(b'"G"', b'"H"', 1))
    server.refused("is missing or was changed", "check", **check)
    evidence.unlink()
    server.refused("is missing or was changed", "check", **check)
    evidence.write_bytes(original)
    edited = tmp_path / "edited.json"
    edited.write_bytes(
        second_plate.CARD.read_bytes().replace(b'"shift_fold": 64', b'"shift_fold": 4')
    )
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    gone = tmp_path / "gone.json"
    for changes, why in (
        ({"CARD": edited}, "the card changed after this run opened it"),
        ({"CARD": broken}, "the card changed after this run opened it"),
        ({"CARD": gone}, "the card cannot be read"),
        ({"CODE_SHA256": "0" * 64}, "the code that applies the card changed after this run"),
    ):
        with monkeypatch.context() as patch:
            for name, value in changes.items():
                patch.setattr(second_plate, name, value)
            for step, args in (("check", check), ("decide", {"read": other}), ("open", {})):
                server.refused(why, step, **args)

    checked = server.step("check", **check)
    assert checked["outcome"] == "settled" and checked["unsettled"] == []
    assert checked["midpoints_nM"] == {"G": 54.66} and checked["moves"] == 90
    result = server.evidence(checked)
    assert result["doses_made_M"] == {"G": doses} and result["decision_id"] == "decide-2"
    assert [r["row"] for r in result["rows"]] == ["G"]  # only the flagged row is judged
    server.refused("was already checked by action_id 'check-1'", "check", **check)
    server.refused("not a first-pass plate", "decide", read=second)
    # The tips and wells of this run directory are used, so it cannot make another series.
    server.refused("already has liquid-handling calls .from record line", "decide", read=other)
    done = server.step("decide", action_id="decide-7", read=server.save(plate=7))
    assert done["decision"] == "no_second_plate"  # a plate that needs no series is still judged

    # Nothing a step returned was too long for the record, and the order is kept.
    done = [ln for ln in server.lines() if ln["phase"] == "outcome" and ln["status"] == "completed"]
    for ln in done:
        assert "(omitted" not in json.dumps(ln["result"])
    seqs = {ln["action_id"]: ln["seq"] for ln in done}
    assert seqs["open-2"] < seqs["decide-2"] < seqs["decide-2.001"]
    assert seqs["decide-2.090"] < seqs["check-1"]


def test_an_extra_move_after_the_worklist_stops_the_check(server):
    server.step("open")
    decided = server.step("decide", read=server.save(plate=8))
    work = server.evidence(decided)["worklist"]
    server.send(work)
    server.call("plr_pick_up_tips", wells="H12", action_id="extra-1")
    second = server.save(plate=38, doses=moved_plate("G", curves.series_doses(HIGH_TOP, DOSES)))
    server.refused("ran after the worklist ended.*A person must check the plate", "check",
                   read=second, decision_id="decide-1")  # fmt: skip


def test_a_second_plate_that_fails_its_controls_settles_nothing(server, monkeypatch):
    """The second plate of ip1 plate 3 fails its controls: no midpoint, and no third plate."""
    server.step("open")
    decided = server.step("decide", read=server.save(plate=3))
    assert decided["move_up"] == ["N"]
    server.send(server.evidence(decided)["worklist"])
    doses = moved_plate("N", curves.series_doses(HIGH_TOP, DOSES))
    second = server.save(plate=33, doses=doses)
    checked = server.step("check", read=second, decision_id="decide-1")
    assert checked["controls_pass"] is False and checked["outcome"] == "person_decides"
    assert (checked["midpoints_nM"], checked["unsettled"]) == ({}, ["N"])
    assert server.evidence(checked)["rows"] == []
    server.refused("not a first-pass plate", "decide", read=second)


def test_failed_controls_ask_for_1_repeat_at_the_same_doses(server):
    server.step("open")
    repeat = server.save(plate=51)
    server.refused("not a first-pass plate", "decide", read=repeat)  # nobody asked for it yet
    held = server.step("decide", read=server.save(plate=21))
    assert (held["decision"], held["next_plate"]) == ("repeat_plate", 51)
    assert held["controls_pass"] is False and held["moves"] == 0
    assert held["move_up"] == held["move_down"] == held["person_looks"] == []
    saw = server.evidence(held)
    assert saw["rows"] == [] and saw["worklist"] is None
    server.refused("nothing to check", "check", read=repeat, decision_id="decide-1")
    again = server.step("decide", action_id="decide-2", read=repeat)
    assert (again["decision"], again["controls_pass"]) == ("second_plate", True)


def test_a_repeat_that_fails_too_is_a_persons_decision(server):
    server.step("open")
    held = server.step("decide", read=server.save("arr", 29))
    assert (held["decision"], held["next_plate"]) == ("repeat_plate", 59)
    # The repeat belongs to its own assay: ip1 plate 59 is still refused.
    server.refused("not a first-pass plate", "decide", read=server.save("ip1", 59))  # fmt: skip
    again = server.step("decide", action_id="decide-3", read=server.save("arr", 59))
    assert (again["decision"], again["next_plate"]) == ("person_decides", None)


def test_a_plate_with_nothing_flagged_needs_no_second_plate(server):
    server.step("open")
    done = server.step("decide", read=server.save(plate=7))
    assert (done["decision"], done["next_plate"], done["moves"]) == ("no_second_plate", None, 0)
    server.refused("nothing to check", "check", read="ip1-7.json", decision_id="decide-1")


def signals(**changes):
    values = [1000.0] * curves.N_WELLS
    for at, value in changes.items():
        values[int(at[1:])] = value
    return values


BAD_READS = {
    "not marked simulated": {"simulated": False},
    "marked simulated with a word": {"simulated": "true"},
    "no assay": {"assay": None},
    "an odd assay name": {"assay": "../ip1"},
    "an assay that is not on the card": {"assay": "elisa"},
    "plate 0": {"plate": 0},
    "plate true": {"plate": True},
    "plate as text": {"plate": "8"},
    "383 signals": {"signal": signals()[:-1]},
    "385 signals": {"signal": signals() + [1000.0]},
    "signals as an object": {"signal": {"A1": 1000.0}},
    "text signal": {"signal": signals(w5="1000")},
    "true as a signal": {"signal": signals(w5=True)},
    "missing signal": {"signal": signals(w5=None)},
    "zero": {"signal": signals(w5=0)},
    "negative": {"signal": signals(w5=-5.0)},
    "huge whole number": {"signal": signals(w5=10**400)},
    "huge": {"signal": signals(w5=1e300)},
    "just above the highest signal": {"signal": signals(w5=1.001e12)},
    "tiny": {"signal": signals(w5=1e-300)},
}


@pytest.mark.parametrize("name", BAD_READS)
def test_bad_reads_are_refused(server, name):
    server.step("open")
    server.refused("simulated|assay|plate number|384 signals|which way the elisa", "decide",
                   read=server.save(changes=BAD_READS[name]))  # fmt: skip


@pytest.mark.parametrize(
    "text",
    [
        "", "not json", "[]", "3", '{"simulated": NaN}', "[" * 100_000, "\udcff",
        '{"simulated": true, "assay": "ip1", "plate": 8, "signal": [1e999]}',
        '{"simulated": false, "simulated": true}',
        '{"simulated": true, "simulated": false}',
        '{"simulated": true, "plate": {"a": 1, "a": 2}}',
        " " * (second_plate.MAX_READ_BYTES + 1),
    ],
)  # fmt: skip
def test_files_that_are_not_a_read_are_refused(server, text):
    server.step("open")
    (server.folder / "reads").mkdir()
    (server.folder / "reads" / "x.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    server.refused("x.json", "decide", read="x.json")


def test_a_good_read_that_gives_a_field_twice_is_refused(server):
    """Python keeps the last one, so a read marked not simulated could pass as simulated."""
    server.step("open")
    path = server.folder / "reads" / server.save(plate=8)
    good = path.read_text()
    path.write_text(good.replace("{", '{"simulated": false, ', 1))
    assert json.loads(path.read_text())["simulated"] is True
    server.refused("a field is there twice", "decide", read=path.name)
    path.write_text(good)
    assert server.step("decide", read=path.name)["decision"] == "second_plate"


def test_the_size_and_signal_limits_are_exact(server):
    server.step("open")
    name = server.save(plate=7, changes={"signal": signals(w5=1e12)})
    second_plate.load_read(str(server.folder), name)  # the highest signal is still a signal
    path = server.folder / "reads" / server.save(plate=7)
    text = path.read_text()
    path.write_text(text + " " * (second_plate.MAX_READ_BYTES + 1 - len(text)))
    server.refused("too large", "decide", read=path.name)  # a good read, with 1 byte too many
    path.write_text(text + " " * (second_plate.MAX_READ_BYTES - len(text)))
    assert server.step("decide", read=path.name)["decision"] == "no_second_plate"


def test_a_read_must_be_a_plain_file_in_the_reads_folder(server, tmp_path):
    server.step("open")
    outside = tmp_path / "outside.json"
    outside.write_text((tmp_path / "reads" / server.save(plate=8)).read_text())
    (tmp_path / "reads" / "link.json").symlink_to(outside)
    (tmp_path / "reads" / "folder.json").mkdir()
    for name in ("link.json", "folder.json", "missing.json"):
        server.refused("there is no read called", "decide", read=name, action_id=f"x-{name}")
    server.refused("must be the name of a .json file", "decide", action_id="no-read")
    # These never reach the step: the tool's own pattern refuses them.
    for name in ("../outside.json", "/etc/hosts", ".hidden.json", "a/b.json", "ip1-8.csv"):
        before = len(server.lines())
        with pytest.raises(ToolError):
            server.step("decide", read=name, action_id="y-1")
        assert len(server.lines()) == before
    # The step does not rely on that pattern.
    log = server.module.RUNLOG
    for name in ("../outside.json", "ip1-8.json\n", "", None):
        with pytest.raises(second_plate.CallRefused, match="must be the name"):
            second_plate.load_read(log.run_dir, name)


def test_evidence_is_never_overwritten(server, tmp_path):
    calls = tmp_path / "calls"
    calls.mkdir()
    (calls / "second_plate.json").write_text("{}")
    server.refused("already exists with something else in it", "open")
    # A server that stops after it copies the card leaves the same file: open can go on.
    (calls / "second_plate.json").write_bytes(second_plate.CARD.read_bytes())
    assert server.step("open")["ok"] is True
    (calls / "decide-1.json").write_text("someone else's file")
    server.refused("never overwritten", "decide", read=server.save(plate=8), action_id="decide-1")
    assert (calls / "decide-1.json").read_text() == "someone else's file"


def test_a_failed_write_leaves_no_file_and_the_same_id_can_run_again(server, tmp_path, monkeypatch):
    def full(fd):
        raise OSError(28, "No space left on device")

    for step, name, args in (
        ("open", "second_plate.json", {}),
        ("decide", "decide-1.json", {"read": server.save(plate=8)}),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(second_plate.os, "fsync", full)
            server.refused("No space left", step, action_id=f"{step}-1", **args)
        assert not (tmp_path / "calls" / name).exists()
        assert server.step(step, **args)["replayed"] is False
        assert (tmp_path / "calls" / name).exists()


def test_the_code_sha256_covers_the_fit_the_replay_and_the_steps():
    names = ("curves.py", "series.py", "second_plate.py")
    raw = b"".join((REPO / "plr_mcp/expert" / name).read_bytes() for name in names)
    assert second_plate.CODE_SHA256 == second_plate._sha256(raw)
    quoted((REPO / "docs/expert-calls.md").read_text(),
           ["(`curves.py`, `series.py` and `second_plate.py`,"])  # fmt: skip


def test_any_failed_step_is_recorded_as_not_run(server, monkeypatch):
    """This tool moves nothing, so even a bug in it can never say that liquid may have moved."""
    server.step("open")
    read = server.save(plate=7)
    with monkeypatch.context() as patch:
        patch.setattr(second_plate, "judge", lambda *args: 1 / 0)
        server.refused("division by zero", "decide", read=read, action_id="decide-1")

    def unreadable(*args):
        raise PermissionError("no permission to read it")

    with monkeypatch.context() as patch:
        patch.setattr(second_plate, "open", unreadable, raising=False)
        server.refused("no permission to read it", "decide", read=read, action_id="decide-1")
    status = server.call("plr_action_status", action_id="decide-1")
    assert (status["executed"], status["hold"], status["may_run"]) == ("no", False, True)
    assert server.step("decide", read=read)["decision"] == "no_second_plate"


def test_an_unfinished_step_blocks_only_its_own_id(server):
    server.step("open")
    read = server.save(plate=7)
    arguments = {"call": "second_plate", "step": "decide", "read": read, "decision_id": None}
    other = RunLog(str(server.folder), run_id="another-server")
    other.begin("plr_expert_call", arguments, "lost-1", "chatterbox", True)
    status = server.call("plr_action_status", action_id="lost-1")
    assert (status["state"], status["hold"], status["may_run"]) == ("uncertain", False, False)
    assert "It moves nothing" in status["notes"][0] and "dispensed" not in status["notes"][0]
    assert server.call("plr_run_log", last=1)["hold"] is False
    with pytest.raises(ToolError, match="This step moves nothing.*use a new action_id"):
        server.step("decide", action_id="lost-1", read=read)
    assert server.step("decide", read=read)["decision"] == "no_second_plate"


@pytest.mark.skipif(sys.platform == "win32", reason="the lock is POSIX only")
def test_each_step_keeps_the_run_directory_locked_until_its_outcome_is_written(server, monkeypatch):
    """Otherwise 2 servers could decide the same plate, or check it twice, at once."""
    import fcntl

    def locked():
        fd = os.open(server.folder / runlog.STEP_LOCK_FILE, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    seen = []
    for name in ("begin", "finish"):
        real = getattr(RunLog, name)

        def watched(self, *args, real=real, name=name, **kwargs):
            result = real(self, *args, **kwargs)
            seen.append((name, locked()))
            return result

        monkeypatch.setattr(RunLog, name, watched)
    server.step("open")
    server.refused("there is no read called", "decide", read="none.json")
    assert seen == [("begin", True), ("finish", True)] * 2 and not locked()
    seen.clear()
    server.call("plr_setup_deck")  # every other call still locks only the record
    assert seen == [("begin", False), ("finish", False)]


@pytest.mark.parametrize("assay, plate", [("ip1", 8), ("camp", 28), ("arr", 1)])
def test_a_plate_the_wrong_way_round_is_refused_and_can_be_read_again(server, assay, plate):
    server.step("open")
    turned = sim_assay.simulate_read(assay, plate, FIRST)[::-1]
    name = server.save(assay, plate, signal=turned, name="turned.json")
    server.refused("may be turned around", "decide", read=name)
    assert server.step("decide", read=server.save(assay, plate))["controls_pass"] is True


def test_a_plate_with_no_signal_gets_its_repeat_whichever_way_it_goes(server):
    server.step("open")
    for n, name in enumerate(("dead.json", "dead-too.json")):
        # Noise, and a difference of 1 between the plate's halves that goes either way.
        dead = [
            1000.0 + 50 * (-1) ** (w // 24) + (w % 24 < 12) * (1 - 2 * n)
            for w in range(curves.N_WELLS)
        ]
        controls = curves.read_controls(dead)
        assert controls.signal == ("falls", "rises")[n] and not controls.passes(LIMITS)
        read = server.save("ip1", 8 + n, signal=dead, name=name)
        held = server.step("decide", action_id=f"decide-{n}", read=read)
        assert held["decision"] == "repeat_plate"


def test_an_earlier_deck_setup_alone_uses_no_tips(server):
    server.call("plr_setup_deck")
    server.step("open")
    assert server.step("decide", read=server.save(plate=8))["decision"] == "second_plate"


def test_used_tips_and_wells_stop_a_new_series_but_not_the_judging(server):
    server.call("plr_setup_deck")
    server.step("open")
    server.call("plr_pick_up_tips", wells="H12")
    server.refused("needs unused tips and an empty plate.*Start a new run directory", "decide",
                   read=server.save(plate=8))  # fmt: skip
    assert server.step("decide", read=server.save(plate=7))["decision"] == "no_second_plate"


def test_a_call_that_lands_while_decide_runs_is_not_missed(server, tmp_path, monkeypatch):
    """decide has already read the record, so only check can see this call."""
    server.step("open")
    real = second_plate.worklist

    def slow(*args):
        other = RunLog(str(tmp_path), run_id="another-server")
        begun = other.begin("plr_pick_up_tips", {"wells": "A1"}, "other-1", "chatterbox", True)
        other.finish(begun.intent, "completed", "yes", {"ok": True}, "chatterbox", True)
        return real(*args)

    monkeypatch.setattr(second_plate, "worklist", slow)
    decided = server.step("decide", read=server.save(plate=8))
    assert decided["decision"] == "second_plate"
    during = [ln["seq"] for ln in server.lines() if ln["action_id"] == "other-1"]
    assert decided["record_seqs"][0] < min(during) and max(during) < decided["record_seqs"][1]
    server.refused("action_id other-1. ran before the worklist's deck setup", "check",
                   read="ip1-8.json", decision_id="decide-1")  # fmt: skip


def test_2_servers_that_start_together_have_different_session_names(tmp_path, monkeypatch):
    """2 containers can share a start second and a process ID, but never a deck."""
    monkeypatch.setattr(runlog, "_stamp", lambda: "20261201T000000Z")
    sessions = {RunLog(str(tmp_path)).session for _ in range(3)}
    assert len(sessions) == 3


def test_a_refused_slip_does_not_use_up_its_action_id(server):
    """A worklist needs its exact IDs, so a call that never ran must not block the right one."""
    server.step("open")
    read = server.save(plate=8)
    server.refused("there is no read called", "decide", read="typo.json", action_id="decide-1")
    decided = server.step("decide", read=read)
    work = server.evidence(decided)["worklist"]
    server.call(work["deck"]["tool"], **work["deck"]["arguments"])
    first = work["moves"][0]
    with pytest.raises(ToolError, match="A13"):  # a typo that PyLabRobot refuses
        server.call(first["tool"], wells="A13", action_id=first["action_id"])
    status = server.call("plr_action_status", action_id=first["action_id"])
    assert (status["executed"], status["may_run"]) == ("no", True)
    with pytest.raises(ToolError):  # a neighbour's call under this ID: there is no tip yet
        server.call("plr_aspirate", wells="G1", volume=8, action_id=first["action_id"])
    for move in work["moves"]:
        server.call(move["tool"], **move["arguments"], action_id=move["action_id"])
    status = server.call("plr_action_status", action_id=first["action_id"])
    assert (status["tool"], status["arguments"]) == (first["tool"], first["arguments"])
    assert (status["state"], status["possible_executions"]) == ("completed", 1)
    with pytest.raises(ToolError, match="already used for a different call"):
        server.call(first["tool"], wells="A13", action_id=first["action_id"])
    doses = moved_plate("G", curves.series_doses(HIGH_TOP, DOSES))
    server.refused("there is no read called", "check", read="typo.json", decision_id="decide-1",
                   action_id="check-1")  # fmt: skip
    checked = server.step("check", read=server.save(plate=38, doses=doses), decision_id="decide-1")
    assert (checked["outcome"], checked["midpoints_nM"]) == ("settled", {"G": 54.66})


@pytest.mark.parametrize("outcome", [None, ("failed", "maybe"), ("failed", "yes")])
def test_an_id_whose_call_may_have_run_never_takes_another_call(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(runlog, "_durable", lambda fd: None)
    log = RunLog(str(tmp_path))
    begun = log.begin("plr_aspirate", {"wells": "A1"}, "a-1", "chatterbox", True)
    if outcome:
        log.finish(begun.intent, *outcome, {}, "chatterbox", True)
    other = RunLog(str(tmp_path))
    again = other.begin("plr_aspirate", {"wells": "B1"}, "a-1", "chatterbox", True)
    assert again.decision == "refuse" and "used for a different call" in again.message


def test_the_status_never_mixes_a_refused_call_with_a_lost_one(server):
    """1 ID can hold a refused call and then the corrected one, and that one can be lost."""
    first = RunLog(str(server.folder), run_id="run-a")
    begun = first.begin("plr_pick_up_tips", {"wells": "A13"}, "w.001", "chatterbox", True)
    first.finish(begun.intent, "failed", "no", {"error": "no such tip"}, "chatterbox", True)
    status = server.call("plr_action_status", action_id="w.001")
    assert status["result"] == {"error": "no such tip"}
    assert status["recorded_by"]["run_id"] == "run-a" and status["may_run"] is True
    second = RunLog(str(server.folder), run_id="run-b")
    second.begin("plr_pick_up_tips", {"wells": "A1"}, "w.001", "chatterbox", True)  # no outcome
    status = server.call("plr_action_status", action_id="w.001")
    assert (status["state"], status["hold"], status["may_run"]) == ("uncertain", True, False)
    assert status["arguments"] == {"wells": "A1"} and status["result"] is None
    assert status["recorded_by"]["run_id"] == "run-b"
    with pytest.raises(ToolError, match="no outcome line"):
        server.call("plr_pick_up_tips", wells="A1", action_id="w.001")


def test_a_script_that_was_loaded_may_have_run_something(server, monkeypatch):
    """Importing the operator's script can do anything, so only a missing one is a sure no."""
    folder = server.folder / "scripts"
    folder.mkdir()
    (folder / PCR_ENRICHMENT_ROUND1_SCRIPT).write_text("VOL_PCR1_MASTER_MIX = 5\n")
    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(folder))
    with pytest.raises(ToolError, match="must define a callable"):
        server.call(PCR_TOOL, mode="pcr1-mm")
    assert (server.lines()[-1]["status"], server.lines()[-1]["executed"]) == ("failed", "maybe")


def test_a_pcr_call_that_cannot_start_moves_nothing_and_blocks_nothing(server, monkeypatch):
    server.step("open")
    monkeypatch.setenv("PLR_MCP_STARLAB_DIR", str(server.folder / "no-scripts-here"))
    with pytest.raises(ToolError, match="validated script not found"):
        server.call(PCR_TOOL, mode="pcr1-mm")
    assert (server.lines()[-1]["status"], server.lines()[-1]["executed"]) == ("failed", "no")
    assert server.step("decide", read=server.save(plate=8))["decision"] == "second_plate"


def test_a_repeat_says_how_to_go_on_in_a_new_run_directory(server, tmp_path):
    """After another series, this directory cannot make the repeat's, and a new one must
    first be told why the repeat exists."""
    server.step("open")
    server.call("plr_setup_deck")
    server.call("plr_pick_up_tips", wells="A1:H1")
    assert server.step("decide", read=server.save(plate=21))["decision"] == "repeat_plate"
    server.refused("Start a new run directory, with a new rack of tips and a new plate. For a "
                   "repeat, decide its failed first plate there first, then the repeat",
                   "decide", read=server.save(plate=51))  # fmt: skip
    new = Record(tmp_path / "new")
    new.folder.mkdir()
    new.step("open")
    with pytest.raises(CallRefused) as why:
        new.step("decide", read=new.save(plate=51))
    assert "If another run directory asked for this repeat, decide its failed first plate " in (
        str(why.value)
    )
    new.step("decide", "decide-2", read=new.save(plate=21))
    again = new.step("decide", "decide-3", read=new.save(plate=51))
    assert (again["decision"], again["move_up"]) == ("second_plate", ["B", "F"])
    with pytest.raises(CallRefused, match="will not be run, judge this one in a new run dir"):
        new.step("decide", "decide-4", read=new.save(plate=7))


def test_the_record_keeps_the_whole_reason_for_every_long_refusal(server):
    """The record cuts an error off after 300 characters."""
    server.step("open")
    long_id = "x" * 60
    server.call("plr_setup_deck")
    server.refused("not a first-pass plate", "decide", read=server.save(plate=999_999))
    decided = server.step("decide", action_id=long_id, read=server.save(plate=8))
    assert decided["decision"] == "second_plate"
    server.refused("has not been checked yet", "decide", read=server.save(plate=2))
    server.call("plr_pick_up_tips", wells="A1")
    errors = [ln["result"]["error"] for ln in server.lines() if ln["status"] == "failed"]
    assert len(errors) == 2 and all(len(error) < 300 for error in errors)
    # The longest one: liquid-handling calls from a 6-digit record line on.
    fresh = RunLog(str(server.folder))
    lines = [{**ln, "seq": ln["seq"] + 999_000} for ln in fresh.check().lines]
    with pytest.raises(CallRefused, match="then the repeat$") as why:
        second_plate._worklist(lines, {"G": HIGH_TOP}, CARD, "d1")
    assert len(f"CallRefused: {why.value}") <= 300


def test_a_worklist_never_needs_an_action_id_that_is_already_used(server):
    server.step("open")
    server.step("open", action_id="decide-1.005")
    read = server.save(plate=8)
    server.refused("already has action_id 'decide-1.005'", "decide", read=read,
                   action_id="decide-1")  # fmt: skip
    assert server.step("decide", action_id="decide-2", read=read)["moves"] == 90


def test_a_series_that_cannot_be_numbered_is_refused_before_anything_moves(server):
    server.step("open")
    server.refused("too long", "decide", read=server.save(plate=8), action_id="x" * 61)


def test_the_call_is_refused_on_a_hardware_backend(server, monkeypatch):
    monkeypatch.setattr(server.module.LAB, "simulate", False)
    with pytest.raises(ToolError, match="simulation only"):
        server.step("open")
    outcome = server.lines()[-1]
    assert (outcome["status"], outcome["executed"]) == ("failed", "no")


def test_without_a_run_record_the_call_says_so_and_does_nothing():
    from plr_mcp import server as module

    assert module.RUNLOG is None
    reply = run(module.mcp.call_tool("plr_expert_call", {"step": "open"}))[1]
    assert reply["ok"] is False and "PLR_MCP_RUN_DIR" in reply["notes"][0]


def test_while_a_move_is_uncertain_no_step_runs(server):
    server.step("open")
    name = server.save(plate=8)
    log = server.module.RUNLOG
    other = RunLog(log.run_dir, run_id="another-server")
    other.begin("plr_aspirate", {"wells": "J1", "volume": 10.0}, "lost-1", "chatterbox", True)
    before = len(server.lines())
    for step, args in (("open", {}), ("decide", {"read": name})):
        with pytest.raises(ToolError, match="on hold"):
            server.step(step, action_id=f"held-{step}", **args)
    assert len(server.lines()) == before


def test_the_tool_moves_nothing_and_its_text_matches_the_card():
    from plr_mcp.server import mcp

    tool = {t.name: t for t in run(mcp.list_tools())}["plr_expert_call"]
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is False
    quoted(tool.description, [
        "levels off below half the reference response, even if the row is still rising",
        "above a third of the top dose",
        f"move {DOSES['shift_fold']}-fold higher",
        f"Below {LIMITS['edge_fold']} times the lowest dose",
        f"({SERIES['tips_in_rack'] // 9} up or {SERIES['tips_in_rack'] // 15} down)",
        "do not fill wells with these tools",
        "(plr_run_pcr_enrichment_round1 counts as one)",
        "correct it and send it again under the same action_id",
        "Ask a person to copy both reads there. Decide the failed first plate, then the repeat "
        "you already have. Do not have it made again",
        "or how the assay plate was made from the new doses",
        "Midpoints that a completed step returned still stand if a move puts the run on hold "
        "later. If chain_ok is false, report nothing from the record until a person has checked",
        "if it says the deck is not set up after any move has run, this is not the server that "
        "set up the deck (it may have restarted). Do not set up the deck or send any move",
        "in 1 server session",
        "send its read to decide",
        "it may be turned around, so ask for it to be checked and read again into a new file. "
        "Then send the step again. Do not abandon the run",
        "Never write a read yourself unless a person asks you to simulate one",
        "never a number from a file alone",
    ])  # fmt: skip
    help_ = tool.inputSchema["properties"]["action_id"]["description"]
    assert "at most 60 for decide" in help_ and "does not hold the run" in help_
    assert "also with a corrected read or decision_id" in help_
    runlog.check_id("x" * 60 + ".001")
    assert "recorded_by" in tool.outputSchema["properties"]
    assert "code_sha256" in tool.outputSchema["properties"]


def test_the_card_is_plain_and_says_what_its_numbers_do():
    raw = second_plate.CARD.read_text()
    assert raw.isascii()
    for part in ("saw", "rule", "action", "check"):  # the record keeps at most 300 characters
        assert runlog.short_result({part: CARD[part]}) == {part: CARD[part]}
    # The rule, in the order that label() applies it.
    order = ("levels off below half the reference response, drop it", "above a third of the top",
             "below 3 times the lowest")  # fmt: skip
    places = [CARD["rule"].index(words) for words in order]
    assert places == sorted(places) and LIMITS["response_min"] == 0.5
    assert "levels off at half the reference response or more" in CARD["check"]
    assert any("even if it is still rising" in why for why in CARD["stop"])
    assert f"{DOSES['shift_fold']}-fold higher" in CARD["rule"]
    assert f"{DOSES['points']} doses" in CARD["rule"] and "above a third" in CARD["rule"]
    assert f"below {LIMITS['edge_fold']} times" in CARD["rule"] and LIMITS["edge_fold"] == 3
    assert f"{DOSES['fold']}-fold series" in CARD["action"]
    assert DOSES["fold"] ** 3 == DOSES["shift_fold"]
    fold = (SERIES["transfer_uL"] + SERIES["diluent_uL"]) / SERIES["transfer_uL"]
    assert fold == DOSES["fold"] and near(SERIES["stock_M"], FIRST_TOP * DOSES["shift_fold"])
    assert "Not checked on a real plate" in CARD["status"]


# ------------------------------------------- F the steps, on a record in memory


class Record:
    """A run record in memory, for tests that need hundreds of calls.

    Its lines have the fields that the steps read. 1 test below compares them
    with the lines of a real record.
    """

    def __init__(self, folder):
        self.run_dir, self.folder = str(folder), folder
        self.session, self.lines = "server-1", []

    def check(self):
        return SimpleNamespace(lines=self.lines)

    def _line(self, base, **fields):
        self.lines.append({"seq": len(self.lines) + 1, **base, **fields})

    def add(self, tool, arguments=None, action_id=None, finish=True, status="completed",
            executed="yes", session=None, simulated=True):  # fmt: skip
        """1 call: its intent line and, unless `finish` is False, its outcome line."""
        base = {"tool": tool, "arguments": arguments or {}, "simulated": simulated}
        base["action_id"] = action_id or f"auto-{len(self.lines)}"
        base["session"] = session or self.session
        self._line(base, phase="intent", status="started", executed="no", result=None)
        if finish:
            self._line(base, phase="outcome", status=status, executed=executed, result={})

    def step(self, step, action_id=None, read=None, decision_id=None):
        arguments = dict(call="second_plate", step=step, read=read, decision_id=decision_id)
        base = {"tool": second_plate.TOOL, "arguments": arguments, "simulated": True}
        base.update(action_id=action_id or f"{step}-1", session=self.session)
        self._line(base, phase="intent", status="started", executed="no", result=None)
        try:
            result = second_plate.run_step(self, step, read, decision_id, base["action_id"])
        except CallRefused:
            self._line(base, phase="outcome", status="failed", executed="no", result={})
            raise
        self._line(base, phase="outcome", status="completed", executed="yes", result=result)
        return result

    def save(self, *args, **kwargs):
        return save_read(self.folder, *args, **kwargs)

    def evidence(self, reply):
        return json.loads((self.folder / reply["file"]).read_text())


@pytest.fixture
def record(tmp_path):
    out = Record(tmp_path)
    out.step("open")
    return out


def test_the_lines_in_memory_look_like_real_ones(server, tmp_path):
    made_up = Record(tmp_path / "memory")
    made_up.folder.mkdir()
    made_up.add(SETUP_TOOL)
    made_up.add("plr_aspirate", status="failed", executed="no")
    made_up.step("open")
    server.call("plr_setup_deck")
    with pytest.raises(ToolError):  # no tip on the channel, so it never reached the backend
        server.call("plr_aspirate", wells="A1", volume=10, action_id="a-1")
    server.step("open")
    assert len(server.lines()) == len(made_up.lines) == 6
    for real, fake in zip(server.lines(), made_up.lines):
        assert set(fake) <= set(real)
        for key in ("seq", "tool", "phase", "status", "executed", "simulated"):
            assert fake[key] == real[key], key
    assert made_up.lines[-1]["arguments"] == server.lines()[-1]["arguments"]
    assert server.lines()[0]["session"] == server.module.RUNLOG.session


def calls_of(work):
    """The worklist's calls, as arguments for Record.add."""
    deck = {"tool": work["deck"]["tool"], "arguments": dict(work["deck"]["arguments"])}
    moves = [{k: copy.deepcopy(m[k]) for k in ("tool", "arguments", "action_id")}
             for m in work["moves"]]  # fmt: skip
    return [deck, *moves]


def mark(calls, **changes):
    for call in calls:
        call.update(changes)


PICK_UP = {"tool": "plr_pick_up_tips", "arguments": {"wells": "H12"}}
LOST_SETUP = {"tool": SETUP_TOOL, "finish": False}
FAILED_SETUP = {"tool": SETUP_TOOL, "status": "failed", "executed": "maybe"}
# How the calls of 1 series (the deck setup, then 90 moves) went wrong, and why check refuses.
WRONG_RUNS = {
    "every move on another server's deck": (
        lambda c: mark(c[1:], session="server-2"),
        "ran in another server session, on its own deck",
    ),
    "half of the moves on another server's deck": (
        lambda c: mark(c[51:], session="server-2"),
        "ran in another server session, on its own deck",
    ),
    "everything on real hardware": (
        lambda c: mark(c, simulated=False),
        "is not marked simulated",
    ),
    "1 move on real hardware": (lambda c: mark(c[40:41], simulated=False), "not marked simulated"),
    "an earlier deck setup on real hardware": (
        lambda c: c.insert(0, {"tool": SETUP_TOOL, "simulated": False}),
        "is not marked simulated",
    ),
    "a call to the PCR tool halfway": (
        lambda c: c.insert(46, {"tool": PCR_TOOL}),
        "is not move 46 of the worklist",
    ),
    "a call to the PCR tool before the deck setup": (
        lambda c: c.insert(0, {"tool": PCR_TOOL}),
        "ran before the worklist's deck setup",
    ),
    "a call to the PCR tool that may have run": (
        lambda c: c.insert(46, {"tool": PCR_TOOL, "status": "failed", "executed": "maybe"}),
        "failed after it may have run",
    ),
    "an extra move before the deck setup": (
        lambda c: c.insert(0, dict(PICK_UP)),
        "ran before the worklist's deck setup",
    ),
    "an extra move at the end": (lambda c: c.append(dict(PICK_UP)), "ran after the worklist ended"),
    "a deck setup halfway": (
        lambda c: c.insert(46, copy.deepcopy(c[0])),
        "is not move 46 of the worklist",
    ),
    "a deck setup halfway, with no outcome": (
        lambda c: c.insert(46, dict(LOST_SETUP)),
        "has no outcome line, so it may have run",
    ),
    "a deck setup halfway that may have run": (
        lambda c: c.insert(46, dict(FAILED_SETUP)),
        "failed after it may have run",
    ),
    "a lost deck setup just before the first move": (
        lambda c: c.insert(1, dict(LOST_SETUP)),
        "has no outcome line, so it may have run",
    ),
    "a failed deck setup just before the first move": (
        lambda c: c.insert(1, dict(FAILED_SETUP)),
        "failed after it may have run",
    ),
    "another plate set up just before the first move": (
        lambda c: c.insert(1, {"tool": SETUP_TOOL, "arguments": {"plate": None}}),
        "is not the worklist's deck setup",
    ),
    "a move with no outcome": (
        lambda c: mark(c[45:46], finish=False),
        "has no outcome line, so it may have run",
    ),
}
# What went differently, but cannot have changed the series.
HARMLESS_RUNS = {
    "nothing": lambda c: None,
    "a deck setup with a typo first": lambda c: c.insert(0, dict(FAILED_SETUP)),
    "a deck setup that was lost, then made again": lambda c: c.insert(0, dict(LOST_SETUP)),
    "the deck set up twice": lambda c: c.insert(0, copy.deepcopy(c[0])),
    "another server's deck set up first": lambda c: c.insert(
        0, {"tool": SETUP_TOOL, "session": "server-2"}
    ),
    "a move that PyLabRobot refused": lambda c: c.insert(
        46, {"tool": "plr_aspirate", "status": "failed", "executed": "no"}
    ),
    "a plate read halfway": lambda c: c.insert(46, {"tool": "plr_read_plate"}),
}


def decided_series(record):
    """Decide ip1 plate 8, whose row G moves; save its second plate; return the calls."""
    decided = record.step("decide", read=record.save(plate=8))
    doses = moved_plate("G", curves.series_doses(HIGH_TOP, DOSES))
    check = {"read": record.save(plate=38, doses=doses), "decision_id": "decide-1"}
    return calls_of(record.evidence(decided)["worklist"]), check


@pytest.mark.parametrize("name", WRONG_RUNS)
def test_check_refuses_a_series_it_cannot_vouch_for(record, name):
    calls, check = decided_series(record)
    edit, why = WRONG_RUNS[name]
    edit(calls)
    for call in calls:
        record.add(**call)
    with pytest.raises(CallRefused, match=f"is not known: .*{why}.*A person must check"):
        record.step("check", **check)


@pytest.mark.parametrize("name", HARMLESS_RUNS)
def test_check_accepts_what_cannot_have_changed_the_series(record, name):
    calls, check = decided_series(record)
    HARMLESS_RUNS[name](calls)
    for call in calls:
        record.add(**call)
    record.session = "server-3"  # a restart after the last move is fine too
    checked = record.step("check", **check)
    assert (checked["outcome"], checked["midpoints_nM"]) == ("settled", {"G": 54.66})


def test_only_the_server_that_set_up_the_deck_can_finish_a_series(record):
    calls, check = decided_series(record)
    with pytest.raises(CallRefused, match="none of the worklist's 90 moves has run. Finish it"):
        record.step("check", **check)
    for call in calls[:51]:
        record.add(**call)
    with pytest.raises(CallRefused, match="only 50 of the worklist's 90 moves have run. Finish"):
        record.step("check", "check-2", **check)
    record.session = "server-2"  # the server restarts
    with pytest.raises(CallRefused, match="only 50 of .* a person must check the plate") as why:
        record.step("check", "check-3", **check)
    assert "Only the server session that set up its deck can finish it" in str(why.value)
    assert "Finish it, then check" not in str(why.value)
    assert len(f"CallRefused: {why.value}") <= 300  # the record keeps the whole reason
    for call in calls[:1] + calls[51:]:  # the dead end: the deck again, then the other moves
        record.add(**call)
    with pytest.raises(CallRefused, match="is not move 51 of the worklist"):
        record.step("check", "check-4", **check)


def test_a_second_plate_the_wrong_way_round_is_refused_and_can_be_read_again(record):
    for n, (assay, plate) in enumerate((("ip1", 8), ("camp", 30), ("arr", 24))):
        record.lines, record.folder = [], record.folder / f"{assay}"
        record.run_dir = str(record.folder)
        record.folder.mkdir()
        record.step("open")
        decided = record.step("decide", read=record.save(assay, plate))
        assert decided["decision"] == "second_plate", (assay, plate)
        for call in calls_of(record.evidence(decided)["worklist"]):
            record.add(**call)
        doses = list(FIRST)
        for row in decided["move_up"]:
            doses[ROWS.index(row)] = curves.series_doses(HIGH_TOP, DOSES)
        signal = sim_assay.simulate_read(assay, plate + 30, doses)
        read = record.save(assay, plate + 30, signal=signal[::-1], name="turned.json")
        with pytest.raises(CallRefused, match="may be turned around"):
            record.step("check", read=read, decision_id="decide-1")
        read = record.save(assay, plate + 30, signal=signal)
        checked = record.step("check", "check-2", read=read, decision_id="decide-1")
        assert checked["controls_pass"] is True and checked["ok"] is True


def test_a_second_plate_settles_only_the_rows_it_can(record):
    """6 rows that end 6 ways, with 1 of them moved lower."""
    first = {row: (1e-7, 1.0) for row in "ABCDE"}
    first.update(F=(5.3e-13, 1.0), G=(1e-8, 0.9))
    read = record.save("camp", 4, signal=clean_read(first))
    decided = record.step("decide", read=read)
    assert (decided["decision"], decided["next_plate"]) == ("second_plate", 34)
    assert (decided["move_up"], decided["move_down"]) == (list("ABCDE"), ["F"])
    assert decided["moves"] == 5 * 90 + 150
    assert list(decided["midpoints_nM"]) == ["G"]
    assert decided["no_response"] == list("HIJKLMNOP")
    saw = record.evidence(decided)
    assert near(saw["next_top_M"]["A"], HIGH_TOP) and near(saw["next_top_M"]["F"], FIRST_TOP / 64)
    reported = {r["row"] for r in saw["rows"] if r["reported_midpoint_M"] is not None}
    assert reported == {"G"}
    for call in calls_of(saw["worklist"]):
        record.add(**call)

    tops = {**dict.fromkeys("ABCDE", HIGH_TOP), "F": FIRST_TOP / 64}
    second = {
        "A": (1e-7, 1.0),  # usable
        "B": (1e-7, 0.1),  # no response
        "C": (5e-6, 1.0),  # still above the top edge
        "D": (5e-11, 1.0),  # below the low edge
        "E": (1e-7, 1.0),  # its duplicates disagree, see below
        "F": (5.3e-13, 1.0),  # usable, at the lower doses
        "G": (5e-6, 1.0),  # not a moved row, so it is not judged
    }
    signal = clean_read(second, tops)
    signal[ROWS.index("E") * curves.N_COLS + 20] *= 0.4
    read = record.save("camp", 34, signal=signal)
    checked = record.step("check", read=read, decision_id="decide-1")
    assert checked["outcome"] == "person_decides" and checked["controls_pass"] is True
    assert checked["midpoints_nM"] == {"A": 97.19, "F": 0.0005312}
    assert checked["no_response"] == ["B"]
    assert (checked["unsettled"], checked["person_looks"]) == (["C", "D", "E"], ["E"])
    found = {r["row"]: r for r in record.evidence(checked)["rows"]}
    assert [r["label"] for r in found.values()] == [
        curves.USABLE, curves.NO_RESPONSE, curves.NEEDS_HIGHER, curves.NEEDS_LOWER,
        curves.REVIEW, curves.USABLE,
    ]  # fmt: skip
    reported = {row for row, r in found.items() if r["reported_midpoint_M"] is not None}
    assert reported == {"A", "F"}
    assert near(found["F"]["doses_M"][-1], FIRST_TOP / 64)


def test_decide_sends_a_curve_too_tall_for_the_fit_to_a_person(record):
    signal = clean_read({"A": (55e-9, 2.4), "B": (1e-8, 0.9)})
    decided = record.step("decide", read=record.save("camp", 4, signal=signal))
    assert decided["decision"] == "no_second_plate" and decided["person_looks"] == ["A"]
    assert decided["midpoints_nM"] == {"B": 9.582}
    tall, usable = record.evidence(decided)["rows"][:2]
    assert (tall["label"], tall["bracketed"], tall["too_tall"]) == (curves.REVIEW, True, True)
    assert (usable["label"], usable["too_tall"]) == (curves.USABLE, False)
    assert any("taller curve than the fit allows" in why for why in CARD["stop"])


def test_more_rows_than_1_rack_can_serve_go_to_a_person_and_the_rest_still_stand(record):
    rows = {row: (1e-7, 1.0) for row in ROWS[:11]}
    rows.update({row: (1e-8, 1.0) for row in ROWS[11:]})
    decided = record.step("decide", read=record.save("camp", 4, signal=clean_read(rows)))
    assert (decided["decision"], decided["next_plate"]) == ("person_decides", None)
    assert decided["move_up"] == list(ROWS[:11]) and decided["moves"] == 0
    assert "11 rows need more than the 96 tips in 1 rack" in decided["notes"][0]
    assert list(decided["midpoints_nM"]) == list(ROWS[11:])
    saw = record.evidence(decided)
    assert saw["worklist"] is None and len(saw["rows"]) == 16 and saw["notes"] == decided["notes"]
    read = record.save("camp", 34, signal=clean_read(rows))
    with pytest.raises(CallRefused, match="was person_decides: nothing to check"):
        record.step("check", read=read, decision_id="decide-1")
    # Nothing waits for a check, so the next plate can be judged, here with the most rows that fit.
    del rows["K"]
    decided = record.step("decide", "decide-2", record.save("camp", 5, signal=clean_read(rows)))
    assert (decided["decision"], decided["moves"]) == ("second_plate", 900)
    assert decided["notes"] == []


# ---------------------------------------------------- G the demo, over stdio


def test_the_demo_end_to_end(tmp_path):
    base = tmp_path / "second-plate-test"
    base.mkdir()
    text = io.StringIO()
    code, verdicts = asyncio.run(demo.run_demo(demo.DEFAULT_PLATES, base, Printer(text, 100)))
    out = text.getvalue()
    assert code == 0, out
    rising, held = verdicts
    assert (rising["decision"], rising["outcome"]) == ("second_plate", "settled")
    assert rising["midpoints_nM"] == {"J": 54.66} and rising["moves"] == 180
    assert (held["decision"], held["repeat"]) == ("repeat_plate", "second_plate")
    assert (rising["lines"], held["lines"]) == (368, 6)
    assert out.isascii() and max(len(ln) for ln in out.splitlines()) <= 100
    for said in (
        "row J needs higher doses: response 0.10, 0.25, 0.49 at 6.25 nM, 25 nM, 100 nM.",
        "The fit says 48 nM, above a third of the top dose (33.3 nM), so it is not reported",
        "The fit says 381 nM (the highest it tries), above a third of the top dose",
        "row J top dose 100 nM -> 6.4 uM: its 10 doses start 3 wells earlier",
        "a person first loads new tips, a new plate, the stocks and the diluent",
        "doses, from those moves and the planned starting wells: 24.4 pM to 6.4 uM; hash chain "
        "verifies",
        "Midpoint 54.7 nM: report it",
        "The fitted curve levels off below half the reference response: drop it",
        "row P no response",
        "hidden midpoint 46.5 nM, 1.17-fold from the report",
        "REPEAT THE PLATE. No midpoint is reported, no doses move, and no liquid is sent.",
        "midpoints to report: 6",
        "flagged: B and F.",
    ):
        assert said in flat(out), said

    # The record alone tells the story: the rule, the decision, the moves, the check.
    folder = base / "ip1-plate-001"
    check = check_record((folder / RECORD_FILE).read_bytes())
    assert check.chain_ok and len(check.lines) == 368
    done = [ln for ln in check.lines if ln["phase"] == "outcome"]
    tools = [ln["tool"] for ln in done]
    assert tools[:3] == ["plr_expert_call", "plr_expert_call", SETUP_TOOL]
    assert tools[-1] == "plr_expert_call" and "plr_expert_call" not in tools[2:-1]
    steps = {ln["arguments"]["step"]: ln for ln in done if ln["tool"] == "plr_expert_call"}
    for step, line_ in steps.items():
        raw = (folder / line_["result"]["file"]).read_bytes()
        assert second_plate._sha256(raw) == line_["result"]["file_sha256"], step
    for step, name in (("decide", "ip1-plate-001.json"), ("check", "ip1-plate-031.json")):
        raw = (folder / "reads" / name).read_bytes()
        assert second_plate._sha256(raw) == steps[step]["result"]["read_sha256"]
    assert all(ln["simulated"] is True and ln["executed"] == "yes" for ln in done)
    # On the plate whose controls failed, no liquid-handling tool was called at all.
    record = check_record((base / "ip1-plate-021" / RECORD_FILE).read_bytes())
    assert {ln["tool"] for ln in record.lines} == {"plr_expert_call"}


def test_a_lost_reply_holds_the_run_and_no_second_plate_midpoint_is_reported(tmp_path):
    base = tmp_path / "second-plate-lost"
    base.mkdir()
    text = io.StringIO()
    code, verdicts = asyncio.run(demo.run_demo([("ip1", 1)], base, Printer(text, 80), demo.FAULT))
    out = text.getvalue()
    assert code == 0, out
    assert verdicts[0]["hold"] is True and verdicts[0]["check_refused"] is True
    assert "midpoints_nM" not in verdicts[0] and "REFUSED" in out
    assert "No second plate was read, and no second-plate midpoint is reported." in flat(out)
    assert max(len(ln) for ln in out.splitlines()) <= 80
    folder = base / "ip1-plate-001"
    assert [p.name for p in (folder / "reads").iterdir()] == ["ip1-plate-001.json"]
    lines = check_record((folder / RECORD_FILE).read_bytes()).lines
    assert (lines[-1]["phase"], lines[-1]["action_id"]) == ("intent", "ip1-p001.decide.001")
    # What decide returned before the hold still stands, as the README says.
    still = len(lines[3]["result"]["midpoints_nM"])
    quoted((REPO / "README.md").read_text(),
           [f"The {still} midpoints that `decide` returned for plate 1 still stand"])  # fmt: skip


def test_losing_a_reply_on_a_plate_that_sends_no_moves_is_not_a_failure(tmp_path):
    base = tmp_path / "second-plate-quiet"
    base.mkdir()
    text = io.StringIO()
    code, verdicts = asyncio.run(demo.run_demo([("ip1", 7)], base, Printer(text, 100), demo.FAULT))
    assert code == 0 and verdicts[0]["decision"] == "no_second_plate"
    assert "there was no reply to lose" in flat(text.getvalue())
    # A run that should have lost its reply and did not is still a failure.
    assert not demo.as_designed({**verdicts[0], "decision": "second_plate"}, demo.FAULT)


def test_the_comparison_prints_the_same_numbers(flagged):
    text = io.StringIO()
    demo.print_comparison(Printer(text, 100))
    out = flat(text.getvalue())
    assert "37 flagged IP-1 rows on 22 plates" in out
    assert "second plate, doses moved 64-fold (the rule) 22 18 18 0" in out
    assert "second plate, same doses, judged by the rule 22 10 10 0" in out
    assert "second plate, same doses, fits inside them 22 13 12 1" in out
    assert "no second plate, first fits inside the doses 0 17 12 5" in out
    assert "no second plate, every first fit 0 37 13 24" in out
    assert "12 no response (12 of them right) and 7 on second plates whose controls failed" in out
    assert (
        "moved 67 and 0; same doses, judged by the rule 18 and 0; same doses, fits inside them "
        "48 and 5; first fits inside the doses 53 and 9; every first fit 64 and 31."
    ) in out
    assert f"the totals of {len(published_draws()) - 1} other random draws" in out
    assert text.getvalue().isascii()
    assert max(len(ln) for ln in text.getvalue().splitlines()) <= 100


def test_the_command_line_refuses_plates_that_are_not_first_pass(tmp_path, capsys):
    for args in (["--assay", "camp"], ["--plate", "0"], ["--plate", "31"]):
        with pytest.raises(SystemExit) as stopped:
            demo.main(args)
        assert stopped.value.code == 2
    assert "--assay needs --plate" in capsys.readouterr().err
