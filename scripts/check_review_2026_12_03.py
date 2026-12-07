"""Angus Gray's 15 comments of 3 December 2026, measured on one run's report.pdf.

    python scripts/check_review_2026_12_03.py <run_id>
    python scripts/check_review_2026_12_03.py <run_id> --pdf runs/<run>/report-rerender.pdf

Angus returned the run 6 report (r-20261123-oct29-run6) with 15 sticky-note
comments on report pages 2 to 4. docs/PLAN_2026-12-03.md lists the change made
for each. Each check below is one comment, and prints PASS, FAIL or LOOK (only a
person can settle it, and the line says what to look at). The checks read
report.pdf's text, which is what Angus reads; extraction.json is not read.

The printed labels are literals on purpose, as in the earlier review scripts:
rule 4 forbids keying pipeline behaviour to a field name, and nothing here feeds
the pipeline. Several name variables these changes delete, so they cannot be
read from today's config/fields.yaml. Only check 5 reads config/fields.yaml, to
find every yes-or-no variable (decision A of the plan).

Comments 13 and 14 reverse checks T7 and T2 of scripts/check_review_2026_10_29.py,
and comment 10 reverses its separate Run-in line: that script now fails those
three on a report made after 3 December 2026, as it should.

Reads only. Writes nothing, and makes no model calls.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIELDS_PATH = PROJECT_ROOT / "config" / "fields.yaml"
APPENDIX_A = "Appendix A — Evidence"


@dataclass
class Result:
    comment: int
    title: str
    verdict: str  # PASS | FAIL | LOOK
    reason: str
    notes: list[str] = field(default_factory=list)


def _pdf_text(path: Path) -> str:
    import pymupdf

    with pymupdf.open(path) as doc:  # type: ignore[no-untyped-call]
        return " ".join(" ".join(page.get_text().split()) for page in doc)


@dataclass
class Report:
    text: str

    @property
    def main(self) -> str:
        """The report before Appendix A: the tables Angus commented on."""
        i = self.text.find(APPENDIX_A)
        return self.text if i < 0 else self.text[:i]

    @property
    def table(self) -> str:
        """The main table only: the report before its Flagged for review list,
        which names each flagged row again."""
        i = self.main.rfind("Flagged for review")
        return self.main if i < 0 else self.main[:i]

    @property
    def appendix(self) -> str:
        i = self.text.find(APPENDIX_A)
        return "" if i < 0 else self.text[i:]

    def after(self, label: str, width: int = 400) -> str | None:
        """The main text from `label` on, `width` characters."""
        i = self.main.find(label)
        return None if i < 0 else self.main[i:i + width]


def _status_after(text: str) -> str | None:
    m = re.search(r"\b(Confirmed|Review)\b", text)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- #
# The comments
# --------------------------------------------------------------------------- #


def check_1(r: Report) -> Result:
    title = "Arms are printed inside the Cohorts row, not as rows with their own status"
    at = r.after("Cohorts / arms / dose levels / parts", 1500)
    if at is None:
        return Result(1, title, "FAIL", "no Cohorts / arms / dose levels / parts row")
    arms = re.findall(r"Arm \d+ — [^:]+?(?= Dose| Subjects| RFP calls| Arm \d| Confirmed| Review)",
                      at)
    if not arms:
        return Result(1, title, "LOOK", "no arm named in the row", [at[:300]])
    # An arm printed as a row of its own carries a status straight after its name.
    own_status = [a for a in arms if re.search(re.escape(a) + r" (Confirmed|Review)\b", at)]
    if own_status:
        return Result(1, title, "FAIL", f"{len(own_status)} arm(s) with a status of their own",
                      own_status)
    return Result(1, title, "PASS", f"{len(arms)} arm(s) in the row's cell", arms)


def check_2(r: Report) -> Result:
    title = "No provisional value picked by the model's own confidence"
    wording = yaml.safe_load(FIELDS_PATH.read_text())["report_wording"]
    why = str((wording.get("precedence_why") or {}).get("specificity") or "")
    # The wording names the document ("{doc}"): match the words around it.
    pieces = [" ".join(p.split()) for p in re.split(r"\{[a-z_]+\}", why) if len(p.strip()) > 8]
    if pieces and any(all(p in r.text[i:i + 400] for p in pieces)
                      for i in [m.start() for m in re.finditer(re.escape(pieces[0]), r.text)]):
        return Result(2, title, "FAIL", "a value is shown as picked by clearer wording", [why])
    at = r.after("Number of interim analyses", 600)
    if at is None:
        return Result(2, title, "LOOK", "no Number of interim analyses row")
    if "Provisional" in at or "provisional" in at:
        return Result(2, title, "LOOK", "a provisional value is shown; check the rule that "
                      "picked it is recency or domain authority", [at[:300]])
    if "Documents disagree" in at:
        return Result(2, title, "PASS", "the count reads as a disagreement with no value chosen")
    return Result(2, title, "LOOK", "read the interim count row", [at[:300]])


def check_3(r: Report) -> Result:
    title = "Interim timing: each document's side on its own line"
    if "Only the RFP gives a timing" in r.text or "If the protocol is right" in r.text:
        return Result(3, title, "FAIL", "the two-sentence wording is still printed")
    at = r.after("Timing of each interim analysis", 700)
    if at is None:
        return Result(3, title, "FAIL", "no Timing of each interim analysis row")
    if not at.startswith("Timing of each interim analysis Documents disagree — see Disagreement"):
        return Result(3, title, "LOOK", "the row does not lead with the disagreement", [at[:300]])
    sides = re.findall(r"\b(Amendment|Protocol|RFP): ", at[:500])
    if len(set(sides)) < 2:
        return Result(3, title, "FAIL", "fewer than two documents' lines", [at[:300]])
    return Result(3, title, "PASS", f"lines for {', '.join(dict.fromkeys(sides))}", [at[:300]])


def check_4(r: Report) -> Result:
    title = 'Renamed "Patient dosing timeframe"'
    if "How long patients are dosed" in r.text:
        return Result(4, title, "FAIL", "the old label is printed")
    return _present(4, title, r, "Patient dosing timeframe")


def check_5(r: Report) -> Result:
    """Decision A: every yes-or-no variable is phrased as a question."""
    title = "Every yes-or-no variable is a question"
    fields = yaml.safe_load(FIELDS_PATH.read_text())["fields"]
    # YAML reads an unquoted yes/no/true/false as a boolean.
    def word(v: object) -> str:
        return str(v).lower()

    yes_no = [f["label"] for f in fields if not f.get("derived") and (
        f["type"] == "bool"
        or (f["type"] == "enum" and {word(v) for v in f.get("values") or []} >= {"true", "false"})
    )]
    not_questions = [label for label in yes_no if not label.endswith("?")]
    missing = [label for label in yes_no if label not in r.main]
    if not_questions:
        return Result(5, title, "FAIL", "not a question", not_questions)
    if "Does dosing differ by cohort/arm/part?" not in r.main:
        return Result(5, title, "FAIL", "Does dosing differ by cohort/arm/part? is not printed")
    if missing:
        return Result(5, title, "LOOK", "not printed in the main table", missing)
    return Result(5, title, "PASS", f"{len(yes_no)} questions printed")


def check_6(r: Report) -> Result:
    title = "Visit totals give the total only; the sums are in Appendix A"
    sums = re.findall(r"\b\d+ \(\d+(?: \+ \d+)+\)", r.main)
    if sums:
        return Result(6, title, "FAIL", f"{len(sums)} sum(s) in the main table", sums[:4])
    if not re.search(r"\d+ \+ \d+", r.appendix):
        return Result(6, title, "LOOK", "no sum found in Appendix A either")
    return Result(6, title, "PASS", "sums only in Appendix A")


def check_7(r: Report) -> Result:
    title = "Is there a schedule of activities? answers Yes or No only"
    at = r.after("Is there a schedule of activities?", 200)
    if at is None:
        return Result(7, title, "FAIL", "the row is not printed")
    m = re.match(r"Is there a schedule of activities\? (?:BUDGET )?(\S+(?: \S+){0,4})", at)
    value = m.group(1) if m else ""
    if re.match(r"(Yes|No) (Confirmed|Review)\b", value):
        return Result(7, title, "PASS", value)
    return Result(7, title, "FAIL", f"reads: {value}")


def check_8(r: Report) -> Result:
    title = 'No "Also read in" line that gives the row\'s own answer'
    if "Also read in the Amendment: Yes, in an appendix" in r.main:
        return Result(8, title, "FAIL", "the Appendix 3 line is still in the main table")
    lines = re.findall(r"Also read in the [A-Za-z ]+?: [^—]{1,60}", r.main)
    if lines:
        return Result(8, title, "LOOK", "check each gives a different answer from its row", lines)
    return Result(8, title, "PASS", "no Also read in line in the main table")


def _timeline(r: Report) -> str | None:
    return r.after("Patient timeline", 2500)


def check_9(r: Report) -> Result:
    title = 'Timeline lines read "{duration} ({start} to {end})"'
    at = _timeline(r)
    if at is None:
        return Result(9, title, "FAIL", "no Patient timeline row")
    old = re.findall(r"\b\d+ (?:days?|weeks?|months?), (?:Day|Month) ?-?\d", at)
    if old:
        return Result(9, title, "FAIL", "a line still reads duration, start to end", old)
    new = re.findall(r"\b\d+ (?:days?|weeks?|months?) \((?:Day|Month)[^)]*\bto\b[^)]*\)", at)
    if new:
        return Result(9, title, "PASS", f"{len(new)} line(s) in the new order", new)
    return Result(9, title, "LOOK", "no line gives a start and an end; read the timeline")


def check_10(r: Report) -> Result:
    title = "Screening and run-in on one line; no run-in said confidently"
    at = _timeline(r)
    if at is None:
        return Result(10, title, "FAIL", "no Patient timeline row")
    if re.search(r"\bRun-in (Not found|Confirmed|Review)\b", at):
        return Result(10, title, "FAIL", "a separate Run-in line is printed")
    m = re.search(r"Screening / run-in (.+?) (Confirmed|Review)\b", at)
    if m is None:
        return Result(10, title, "FAIL", "no Screening / run-in line")
    value, status = m.group(1), m.group(2)
    if "no run-in" in value and status == "Confirmed":
        return Result(10, title, "PASS", f"{value} | {status}")
    return Result(10, title, "LOOK", f"{value} | {status}: no counted schedule shows the "
                  "run-in is not there, or a document describes one")


def check_11(r: Report) -> Result:
    title = "The open-label extension line answers Yes or No"
    at = _timeline(r)
    m = re.search(r"Open-label extension (.{0,160})", at or "")
    if m is None:
        return Result(11, title, "LOOK", "no open-label extension line; no document states one?")
    if re.match(r"(Yes|No) — ", m.group(1)):
        return Result(11, title, "PASS", m.group(1)[:120])
    return Result(11, title, "FAIL", m.group(1)[:120])


def check_12(r: Report) -> Result:
    title = 'Overall participation leads "Varies with when the patient enrols:" where it does'
    at = _timeline(r)
    m = re.search(r"Overall patient participation (.{0,200})", at or "")
    if m is None:
        return Result(12, title, "FAIL", "no Overall patient participation line")
    value = re.split(r" (?:Confirmed|Review)\b", m.group(1))[0]
    if value.startswith("Varies with when the patient enrols:"):
        return Result(12, title, "PASS", value[:140])
    if re.search(r"enrol", value, re.I):
        return Result(12, title, "FAIL", "depends on enrolment without the lead", [value[:140]])
    return Result(12, title, "LOOK", "read the line (recommendation 2 waits on Angus)",
                  [value[:140]])


def check_13(r: Report) -> Result:
    return _absent(13, "No time window to budget for", r, "Time window to budget for")


def check_14(r: Report) -> Result:
    title = "No whole-study duration, and no disagreement about it"
    for words in ("Whole study", "Whole study duration", "Overall study duration"):
        if words in r.text:
            return Result(14, title, "FAIL", f"{words!r} is printed")
    return Result(14, title, "PASS", "not printed anywhere")


def check_15(r: Report) -> Result:
    title = "One unblinded row, a question; worked out from the placebo reads Review"
    label = "Are unblinded staff and monitoring required?"
    for old in ("Unblinded monitoring likely required", "Unblinded staff stated as required"):
        if old in r.text:
            return Result(15, title, "FAIL", f"{old!r} is still printed")
    # Once as a row of the table; the Flagged for review list may name it again.
    rows = r.table.count(f"{label} BUDGET")
    if rows != 1:
        return Result(15, title, "FAIL", f"{label} printed as a row {rows} times")
    at = r.after(label, 400) or ""
    status = _status_after(at)
    rest = at[len(label):].removeprefix(" BUDGET").strip()
    if rest.startswith(("Very likely", "Unlikely")):
        verdict = "PASS" if status == "Review" else "FAIL"
        return Result(15, title, verdict, f"worked out from the placebo, {status}", [at[:250]])
    if rest.startswith(("Yes", "No", "N/A")):
        return Result(15, title, "PASS", f"stated or N/A, {status}", [at[:250]])
    return Result(15, title, "LOOK", "read the row", [at[:250]])


def _present(n: int, title: str, r: Report, label: str) -> Result:
    if label in r.main:
        return Result(n, title, "PASS", f"{label!r} printed")
    return Result(n, title, "FAIL", f"{label!r} not printed")


def _absent(n: int, title: str, r: Report, label: str) -> Result:
    if label in r.text:
        return Result(n, title, "FAIL", f"{label!r} is printed")
    return Result(n, title, "PASS", "not printed anywhere")


CHECKS = (check_1, check_2, check_3, check_4, check_5, check_6, check_7, check_8,
          check_9, check_10, check_11, check_12, check_13, check_14, check_15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_id")
    parser.add_argument("--pdf", type=Path, default=None)
    args = parser.parse_args()
    path = args.pdf or PROJECT_ROOT / "runs" / args.run_id / "report.pdf"
    if not path.exists():
        print(f"no report at {path}", file=sys.stderr)
        return 2
    report = Report(_pdf_text(path))
    print(f"Run {args.run_id} — {path}")
    counts = {"PASS": 0, "FAIL": 0, "LOOK": 0}
    for check in CHECKS:
        res = check(report)
        counts[res.verdict] += 1
        print(f"{res.verdict:<4} {res.comment:>2}. {res.title} — {res.reason}")
        for note in res.notes:
            print(f"           {note}")
    print()
    print(f"{counts['PASS']} pass, {counts['FAIL']} fail, {counts['LOOK']} look")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
