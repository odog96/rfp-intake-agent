"""What report.pdf says, decided before anything is laid out.

The analyst reading report.pdf is checking the pipeline's work instead of
reading the RFP and protocol themselves, so the report has two jobs that pull
against each other: be short enough to scan, and leave out nothing a reviewer
would otherwise have found in the documents. This module does the shortening,
and does it in plain data so that "nothing left out" can be tested directly
(tests/render/test_report_model.py) rather than by scraping a PDF.

Shortening is only ever merging, never dropping:
- Entries for one variable and one part of the study become one row.
- Inside a row, entries whose values read the same become one value line
  carrying all their sources. Values that read differently stay separate lines,
  so a disagreement is never hidden by the merge.
- Machine spellings become words (`phase_1_2` -> "Phase 1/2", `false` -> "No").
- Documents are named, and a row lists each document's pages once.
Quotes and the adjudicator's full reasoning are not dropped either; they move
to the appendix (`evidence`, `Decision.explanation`).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import PurePath
from typing import Any

from rfp_intake.domain.registry import (
    Block,
    BlockLine,
    BreakdownDisplay,
    EntriesDisplay,
    EntryKey,
    FieldDef,
    GroupDef,
    NotFoundNote,
    PeriodsDisplay,
    Registry,
    ReportWording,
    ScheduleTable,
    ScopesDisplay,
    placeholders,
    scope_has_phrase,
)
from rfp_intake.domain.schemas import (
    Contradiction,
    FieldRecord,
    Provenance,
    ResolvedField,
    RunState,
)
from rfp_intake.domain.schemas import Schedule as ScheduleRead
from rfp_intake.extract.validate import comparable_text
from rfp_intake.gate import (
    CONFIDENCE_CONFIRMED,
    DISMISSED_VERDICTS,
    documents_state_it,
    entry_listings,
    rival_values,
)
from rfp_intake.normalize.duration import amount_count, normalize_duration
from rfp_intake.normalize.scope import normalize_scope
from rfp_intake.reconcile.entries import (
    MergedEntry,
    merge_entry,
    period_groups,
    quote_states,
    record_rank,
    same_key,
)

# A variable with more rows than this is a schedule, not a fact: in run
# r-20260901-172918 visit frequency had 22 rows and timeline components 20,
# which as paragraphs filled three of fifteen pages. They get their own tables
# after the main one, and the main table points to them.
SCHEDULE_THRESHOLD = 8

# Confidence is printed on every row. It used to be printed only below 0.7, but
# the example of the report a customer praised was
# "Healthy volunteers included: No (Confirmed, 100% confidence)" — the number was
# part of what worked, and a column that appears only sometimes reads as an
# afterthought. The threshold that matters is CONFIDENCE_CONFIRMED, imported from
# rfp_intake.gate: at or above it GATE confirms a value, below it GATE sends the
# value for review, and the renderer colours the figure to match. Importing the
# number rather than restating it is what stops the report disagreeing with GATE.

# Longest a value may be in the disagreement and flagged tables before it is cut
# short. The full text is in the main table and the appendix.
DECISION_VALUE_CHARS = 110

# Most attention first. A row takes the status of its most-attention entry, so
# merging can only ever make a row look less certain, never more.
_STATUS_RANK = {
    "needs_review": 0, "not_found": 1, "not_specified": 2, "not_applicable": 3, "confirmed": 4,
}
# A value that answers "the document does not say", as reconcile/__init__.py's
# _SAYS_NOTHING reads it.
_NOT_SPECIFIED = frozenset({"not_specified", "not specified"})

# Verdicts that put a variable in the Disagreements table and mark its row
# "Disagreement" — the ones where the reviewer found something a person still has
# to settle. The counterpart is gate.DISMISSED_VERDICTS, imported above: a
# verdict in that tuple is the reviewer saying the documents agree, and those go
# to Appendix B instead (_dismissed). A verdict of None is in neither tuple —
# ADJUDICATE did not reach it, so the report cannot claim either way, and
# _review_reasons says the documents disagree without a number.
#
# "reconcilable" was in this tuple until 2026-10-07. Removing it is the change
# agreed after the review of run r-20261007-140411: see gate.DISMISSED_VERDICTS
# for why, and docs/JOURNAL.md.
NEEDS_DECISION = ("conflict",)

_KIND_CODES = {
    "rfp": "RFP",
    "protocol": "Protocol",
    "amendment": "Amendment",
    "soa": "SoA",
    "other": "Other document",
}


# --------------------------------------------------------------------------- #
# Data the PDF is drawn from
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DocRef:
    doc_id: str
    code: str  # What a table cell calls it: "RFP", "Amendment", "Protocol 2"
    filename: str | None
    pages: int | None


@dataclass
class ValueLine:
    """One distinct value within a row, with every place it was found."""

    items: list[str]  # Display text; more than one item is a list value
    status: str
    confidence: float
    sources: str  # "Amendment p.12, 42; RFP p.2"
    entries: list[ResolvedField] = field(default_factory=list)
    # True when every entry was chosen from the row's own numbered disagreement,
    # whose sides (Row.sides) then say this value and where. The renderer prints
    # the sides instead of this line; the line stays, so the entries keep a home.
    on_sides: bool = False

    @property
    def text(self) -> str:
        return "; ".join(self.items)


@dataclass
class Side:
    """One document's side of a disagreement, printed on the variable's own row.

    Fix 2 of the 2026-10-12 brief: a row marked Disagreement used to show only
    the provisional value, so a reader saw "0" interim analyses and had to turn
    to the Disagreements table to learn the RFP says 1.
    """

    sources: str  # "Amendment p.15, 24"
    text: str
    # The passage, whole where it is short (SIDE_QUOTE_WHOLE), else its first
    # sentence. Where a document states its side in several passages, the
    # passage of the side's own value (`_sides`); each is in Appendix A.
    quote: str | None
    quote_cut: bool = False  # the sentence was longer, and is cut short
    # How many different passages the side rests on; a block line quotes only a
    # side resting on one, since it prints every page beside the quote.
    passages: int = 1
    # The side's document as the report names it ("Amendment"): the side's row
    # starts with it, and its pages are in the Where cell (29 October 2026).
    doc: str = ""
    # The document, page and words of the passage `quote` is from.
    passage: tuple[str, int, str] | None = None
    # The page `quote` is on ("p.15 (printed p.13)"), where the side cites
    # several pages and so the Where cell does not say which one.
    quote_from: str | None = None
    # In place of the quote, where the passage is another row's own: 'read from
    # the same passage as "Pharmacy monitoring visits"' (`_point_to_rows`).
    pointer: str | None = None
    # Another value the tool read in the passages of a row in review, not one
    # side of a disagreement: printed "Also read in the RFP: …"
    # (`report_wording.side_also`).
    also: bool = False


@dataclass
class TableRow:
    """One printed row of the All variables table, in the layout Angus Gray
    asked for on 29 October 2026: Variable | Value | Status | Where.

    `kind` says what the Variable cell holds: "label", the variable's own row
    (its label in bold, the BUDGET tag, and any scope that is not the whole
    study in grey); "part", a continuation row named by a part, a period or a
    variable shown under this one (`sub-label` in bold, indented); "more", a
    further value of the same variable (the scope in grey, or nothing); "side",
    one document's side of a disagreement (nothing). The Value cell holds
    values only: `values` and `lines` (indented lines kept in one cell), then
    `alert` in red and `grey` in grey. No page reference is ever in it: every
    page is in `where`, with `notes` in grey under them. `status` is one of
    the two words STATUS_CONFIRMED and STATUS_REVIEW, or empty.
    """

    variable: str = ""
    kind: str = "label"
    budget: bool = False
    scope: str | None = None
    values: list[str] = field(default_factory=list)
    lines: list[BlockText] = field(default_factory=list)
    alert: str | None = None
    grey: list[str] = field(default_factory=list)
    status: str = ""
    where: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class Row:
    field_id: str
    label: str
    scope: str | None
    budget_driver: bool
    status: str
    values: list[ValueLine]
    verdict: str | None = None  # The adjudicated verdict on this row, if any
    decision_no: int | None = None  # Its number in the Disagreements section
    # Why this row is flagged, in plain words, one entry per rule that fired.
    # Empty unless status is "needs_review". See _review_reasons.
    reasons: list[str] = field(default_factory=list)
    # True on the stand-in row that points at a schedule table instead of
    # carrying a value. Its one value line is a sentence counting the schedule's
    # entries, so there is no confidence figure to print for it.
    is_pointer: bool = False
    # Rewordings moved to Appendix B rather than printed in the table. See
    # _fold_rewordings for exactly when that happens.
    folded: list[ValueLine] = field(default_factory=list)
    # Notes printed in grey under the Where cell's page references, each one
    # report_wording sentence from config/fields.yaml (Prompt B item 3, Angus
    # Gray, 2026-10-13): what one document alone states, that other wordings
    # are in Appendix A, and that a "not_a_conflict" cluster written as one row
    # (adjudicate/_handle_not_a_conflict, Prompt B item 2) has its other
    # passages there.
    where_notes: list[str] = field(default_factory=list)
    # Set only when this row's disagreement number belongs to ANOTHER variable,
    # through that variable's `follows_conflict_of` in config/fields.yaml: the
    # label of the variable the documents actually disagree about. The report
    # then names that variable instead of saying "Sources disagree", which on
    # run r-20261008-review2-run2 sent a reader to a disagreement about the
    # number of interim analyses looking for one about their timing.
    follows_label: str | None = None
    # The two sides of this row's own numbered disagreement, one per document,
    # and the line under them: the value precedence chose, or that none was
    # chosen. Fix 2 of the 2026-10-12 brief. See _sides.
    sides: list[Side] = field(default_factory=list)
    # Under a budget driver in review because ADJUDICATE dismissed a difference:
    # each other value the on-topic passages give, as a side with its quote and
    # its own pages (`_also_sides`), so the Where cell holds one page list.
    others: list[Side] = field(default_factory=list)
    # The phrase that proves the row's value, printed after it, where the
    # field's `show_quote` asks for it ("No — "…(AL) Amyloidosis""), and
    # whether it was cut short, which prints "…" after it as a side's quote does.
    proof: str | None = None
    proof_cut: bool = False
    # The document, page and quote of each passage this row's value rests on,
    # where the row is one line of a variable (a period, an arm) and its values
    # carry the whole variable (`_own_passages`).
    passages: list[tuple[str, int, str]] | None = None
    decision_line: str | None = None
    # The disagreement `sides` were drawn from, so a line pointing at this row
    # (a `periods` display's see_also) names the same one.
    disagreement: Contradiction | None = None
    # A row following another variable's disagreement (follows_label): its
    # status, report_wording.depends_on, and the sentences of the field's
    # `follow_wording` when only some documents in that disagreement give this
    # row a value. The value lines stay in `values`; these sentences say them.
    depends_on: str | None = None
    follow_lines: list[str] = field(default_factory=list)
    # A `scopes` display (Display in domain/registry.py): one row whose parts
    # are the variable's rows, one per scope, each under its heading. `parts` is
    # set on that one row and `heading` on each part. Fix 6 of the 2026-10-12
    # brief.
    parts: list[Row] = field(default_factory=list)
    heading: str | None = None
    # A derived row (`derived: true` in config/fields.yaml), fix 8 of the
    # 2026-10-12 brief: its status in `report_wording.derived_status`, and under
    # its value the rubric's reasons in plain words and the pages they rest on,
    # each already in that wording. See DERIVE's ResolvedField.why.
    derived_status: str | None = None
    why: str | None = None
    evidence_pages: str | None = None
    # A group's `block` (Block in domain/registry.py), fix 9 of the same brief:
    # one row for the variables the block replaces, each kept in `members` so
    # the review list still sees it, and the lines printed under its value,
    # each already in report_wording's words.
    members: list[Row] = field(default_factory=list)
    block_lines: list[BlockText] = field(default_factory=list)
    # Prompt C: the counted Schedule of Events printed under the visit-frequency
    # row, across the table's width, and the lines printed under it.
    visit_tables: list[VisitTable] = field(default_factory=list)
    visit_lines: list[str] = field(default_factory=list)
    # A row whose figure would rate the tool's own count or sum has none: there
    # is no extraction model's rating to print (Prompt C).
    no_figure: bool = False
    # A row Flagged for review lists as itself, not as its members, with
    # `review_text` as its value there: the counted visit table and the stage
    # totals, one row each (follow-up 3 of Prompt C, Oliver, 2026-10-19).
    review_as_one: bool = False
    review_text: str | None = None
    # The 29 October 2026 layout (Angus Gray). `below`: rows printed under this
    # row's own line, each with its own heading, value, status and pages: a
    # `periods` display's lines, an `entries` display's parts, a `breakdown`'s
    # rows the documents disagree on, a total a document states beside the
    # counted ones. Only printed: the review list and the counts read
    # `members`, as before. `under`: the rows of the variables shown under this
    # one (`shown_under` in config/fields.yaml), which the review list and the
    # counts do read (ReportModel._rows). `table`: the rows report.pdf prints
    # for this row, worked out by _table_rows once the model is built.
    below: list[Row] = field(default_factory=list)
    under: list[Row] = field(default_factory=list)
    table: list[TableRow] = field(default_factory=list)
    # The pages beside a row whose value lines carry none: a row following
    # another variable's disagreement, whose `follow_lines` say its value.
    follow_pages: str = ""
    # The grey line under a disagreement's red one where precedence chose a
    # value: `report_wording.row_provisional`.
    provisional: str | None = None
    # The row's `heading` names its part, so its scope is not printed again.
    scope_in_heading: bool = False
    # A `periods` line saying a stretch is not there, from the Schedule of
    # Events (`PeriodsDisplay.absent`), not from a passage.
    absent: bool = False
    # The pages a `periods` line cites, kept so that two lines printed as one
    # (`PeriodsDisplay.join`) cite them as one reference ("Amendment p.13, 26").
    cited: list[Provenance] = field(default_factory=list)
    # A row the tool counted from a Schedule of Events: its grey note,
    # `report_wording.counted_note`, says so, so the Flagged for review reason
    # saying the same is not repeated under it.
    counted: bool = False


@dataclass
class BlockText:
    """One line of a block, and how far it is indented under the line above.

    `keep`: the line is a list of short items, and the PDF breaks it only
    between items (after ", " or around " — "), never inside one where the
    item fits the column (Prompt B item 3: an arm's lines).
    """

    text: str
    indent: int = 0
    keep: bool = False
    # A part's title inside its variable's cell (an arm's name), in bold.
    bold: bool = False


@dataclass
class Schedule:
    """A variable with too many rows to sit in the main table."""

    field_id: str
    label: str
    budget_driver: bool
    rows: list[Row]


@dataclass
class VisitTable:
    """One Schedule of Events READ_SCHEDULE counted, as report.pdf and
    report.xlsx print it (Prompt C): a row per visit column, every cell already
    in `schedule_table.wording`'s words, and the marks it could not place."""

    heading: str
    sources: str  # "Amendment p.26 (printed p.24), 27 (printed p.25)"
    head: list[str]
    rows: list[list[str]]
    lines: list[str] = field(default_factory=list)
    # Printed in grey straight under the table: what the Assessments count
    # leaves out (follow-up 4 of Prompt C). None when every mark is counted.
    note: str | None = None


@dataclass
class VisitSchedule:
    """Everything READ_SCHEDULE found, ready to print (Prompt C).

    `missing` is said first, before the extracted text, when no table was
    counted: that none was found, or that one could not be read. `lines` go
    under the tables, or under that text: a schedule that is not counted, and a
    table that could not be read beside one that could. `totals` are the stage
    totals DERIVE wrote, one line each, then the columns no stage takes.
    """

    tables: list[VisitTable]
    lines: list[str]
    missing: str | None
    pages: list[Provenance] = field(default_factory=list)
    totals: list[str] = field(default_factory=list)
    # The stage totals as Flagged for review prints them, one short line each.
    flagged: list[str] = field(default_factory=list)


@dataclass
class GroupSection:
    group: GroupDef
    rows: list[Row]
    schedules: list[Schedule]


@dataclass
class Position:
    """One side of a disagreement: a value and where the documents say it."""

    text: str
    sources: str


@dataclass
class Decision:
    no: int
    field_id: str
    label: str
    scope: str | None
    verdict: str
    severity: str | None
    positions: list[Position]
    provisional: str | None  # The value precedence would use, if it picked one
    explanation: str | None
    signature: tuple[object, ...] = ()


@dataclass
class Dismissed:
    field_id: str
    label: str
    scope: str | None
    values: list[Position]
    # Why the reviewer decided the documents do not disagree, in ADJUDICATE's own
    # words — the same text a Decision carries. Printed since 2026-10-08: change 1
    # of the 2026-10-07 review moved nine variables out of the Disagreements
    # table, and they arrived here as bare values, so the report stopped saying
    # why 260 rather than 236 is the number to budget from.
    explanation: str = ""


@dataclass
class Evidence:
    field_id: str
    label: str
    scope: str | None
    value: str
    sources: str
    confidence: float
    quote: str | None
    derived_from: list[str]
    notes: str | None
    # Which side of a numbered Disagreement this passage is on, in the wording of
    # `report_wording` in config/fields.yaml. None for a passage that is not
    # behind one. CLAUDE.md open item 3, 2026-10-12.
    marker: str | None = None
    # The page the quote is on, where the line cites several pages and one of
    # them holds the quote whole: "Study Phase Phase 3" is RFP p.2's, not
    # Amendment p.11's (report-usability-reviewer, 23 November 2026). None for a
    # line citing one page, and where no cited page holds the quote whole.
    quote_from: str | None = None


@dataclass
class RemovedText:
    """One passage MARK_OTHER_STUDY took out, for Appendix C.

    Stage 4 of docs/PLAN_2026-10-02.md. This is in the report, unlike the sections
    SET_ASIDE_SECTIONS skips, and the difference is who would want to argue with
    it: skipping the references is housekeeping, while deciding that a passage
    describes a different study is a judgement a reviewer may want to overturn.
    They cannot overturn what they cannot see.

    `extract` is the removed text's opening, not all of it — the full text is in
    `extraction.json` under `removed_passages`. A reviewer needs enough to
    recognise the passage and find it on the page; reprinting several pages of
    another study's results would make the report longer than the thing it saved.
    """

    doc_code: str
    heading: str
    pages: str
    verdict: str
    reason: str
    extract: str


@dataclass(frozen=True)
class Term:
    """One line of the report's "Words used in this report" list.

    The wording comes from `plain` in config/fields.yaml, so a clinical reviewer
    corrects it by editing YAML rather than Python. A field with no `plain` is
    absent from this list: the report explains the terms someone chose to explain
    and says nothing about the rest.
    """

    label: str
    plain: str


@dataclass
class ReportModel:
    run_id: str
    registry_version: str
    documents: list[DocRef]
    groups: list[GroupSection]
    decisions: list[Decision]
    dismissed: list[Dismissed]
    evidence: list[Evidence]
    glossary: list[Term]
    variables_total: int
    variables_found: int
    # Appendix C. Defaulted, because every other field here is positional and a
    # report rebuilt by older code — scripts/rerender_report.py against an
    # extraction.json written before 2026-10-02 — has nothing to put in it.
    removed: list[RemovedText] = field(default_factory=list)
    # The entries kept in extraction.json only (`report_entries`).
    kept_out: list[ResolvedField] = field(default_factory=list)
    # How a line of another value read under a row in review starts, as page 1
    # names it: `report_wording.side_also` up to its first placeholder, so
    # page 1 follows the config (pipeline-rules-reviewer, final reading).
    also_read: str = "Also read in the"

    def all_rows(self) -> list[Row]:
        """Every row with a value, a row of a `scopes` display as its parts and
        a block as the rows it replaced."""
        return self._rows(as_one=False)

    def review_rows(self) -> list[Row]:
        """Rows needing a look that are not already a page-1 decision. A row
        marked `review_as_one` is one of them, not its members."""
        return [
            r for r in self._rows(as_one=True)
            if r.status == "needs_review" and r.decision_no is None
        ]

    def _rows(self, as_one: bool) -> list[Row]:
        rows: list[Row] = []
        for g in self.groups:
            for r in g.rows:
                rows += [r] if as_one and r.review_as_one else (r.parts or r.members or [r])
                # A variable shown under this one (`shown_under`) is still its own
                # variable for the review list and the counts.
                for u in r.under:
                    rows += [u] if as_one and u.review_as_one else (u.parts or u.members or [u])
            for s in g.schedules:
                rows += s.rows
        return rows


# --------------------------------------------------------------------------- #
# Values into words
# --------------------------------------------------------------------------- #

_ENUM_WORDS = {
    "true": "Yes",
    "false": "No",
    "likely": "Likely",
    "not_specified": "Not specified",
    "none_found": "None found",
    "other": "Other",
    "open_label": "Open-label",
    "single_blind": "Single-blind",
    "double_blind": "Double-blind",
    "triple_blind": "Triple-blind",
    "infusion_iv": "IV infusion",
    "injection_sc": "Subcutaneous injection",
    "injection_im": "Intramuscular injection",
    "pk_pd_sampling": "PK/PD sampling",
    "ecgs": "ECGs",
}
_ACRONYMS = {"ip", "iv", "sc", "im", "pk", "pd", "ecg", "crf", "sdv", "sdr", "soa", "rfp", "soc"}
_ENUM_TOKEN = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
_PHASE = re.compile(r"^phase_(\d)(?:_(\d))?$")


def humanize_enum(token: str) -> str:
    """`phase_1_2` -> "Phase 1/2", `time_based` -> "Time-based"."""
    if token in _ENUM_WORDS:
        return _ENUM_WORDS[token]
    m = _PHASE.match(token)
    if m:
        return f"Phase {m.group(1)}/{m.group(2)}" if m.group(2) else f"Phase {m.group(1)}"
    words = [w.upper() if w in _ACRONYMS else w for w in token.split("_")]
    text = " ".join(words).replace(" based", "-based")
    return text[:1].upper() + text[1:]


def _is_enum(field_def: FieldDef | None) -> bool:
    return field_def is not None and "enum" in field_def.type


def format_value(value: Any, field_def: FieldDef | None) -> list[str]:
    """A stored value as the items an analyst reads. Never returns []."""
    if value is None:
        return ["—"]
    if isinstance(value, bool):
        return ["Yes" if value else "No"]
    if isinstance(value, int):
        return [f"{value:,}"]
    if isinstance(value, float):
        return [f"{value:,.10g}"]
    if isinstance(value, str):
        text = value.strip()
        if field_def is not None and text in field_def.value_words:
            return [field_def.value_words[text]]
        # Yes/no answers are spelled true/false whatever the field's type.
        if text in ("true", "false", "not_specified") or (
            _is_enum(field_def) and _ENUM_TOKEN.match(text)
        ):
            return [humanize_enum(text)]
        return [text or "—"]
    if isinstance(value, dict):
        if set(value) == {"n", "unit"}:
            n = format_value(value["n"], None)[0]
            said = f"{n} {value['unit']}"
            # The variable's own `amount_wording` in config/fields.yaml.
            return [field_def.amount_wording.format(amount=said) if field_def else said]
        # A key's value that is a code word ("follow_up") reads as words, as it
        # does for an enum field: Appendix A printed "Component: follow_up".
        parts = [
            f"{humanize_enum(str(k))}: "
            + (humanize_enum(v.strip()) if isinstance(v, str) and "_" in v
               and _ENUM_TOKEN.match(v.strip()) else format_value(v, None)[0])
            for k, v in value.items()
        ]
        return ["; ".join(parts)]
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for v in value:
            items += format_value(v, field_def)
        return items or ["—"]
    return [str(value)]


def _same_key(items: list[str]) -> str:
    """Two values read the same if they differ only in case and spacing."""
    return re.sub(r"\s+", " ", " | ".join(items)).strip().casefold()


# A word that hedges the number after it. "approximately 42 months" and "42
# months" give one amount, so a disagreement's sides, its positions, the pages
# printed beside its value and its Appendix A markers treat them as one value:
# Disagreement 2 of run r-20261123-oct29-run4 listed the amendment twice, for
# "approximately 42 months" (p.15) and "a total study duration of 42 months"
# (p.24, read as 42 months), and marked p.24 "Not used" though it states the
# value shown. Only the hedge is dropped, so "42 months (24 months accrual + 18
# months follow-up)" is still a value of its own.
_HEDGE = re.compile(
    r"(?:\b(?:approximately|approx\.|approx|about|around|roughly|circa)\s+|~\s*)(?=\d)",
    re.IGNORECASE,
)


def _value_key(items: list[str]) -> str:
    """`_same_key`, reading a hedged number as the number."""
    return _same_key([_HEDGE.sub("", item) for item in items])


# --------------------------------------------------------------------------- #
# Page references
# --------------------------------------------------------------------------- #
#
# Change 7 of the 2026-10-07 review. A page reference names the page's position
# in the PDF file, because that is what gets a reader to the page in a viewer.
# The protocol amendment's own printed numbers are two lower, so "Amendment
# p.11" sent Oliver Zarate to the wrong page when he looked for the printed 11.
# Where the two numbers differ the reference now shows both; where they agree,
# or no printed number was read, it shows the file position alone as before.
# This changes how a reference is written, not where one appears.


def format_page_ref(page: int, printed: str | None) -> str:
    """One page: "11" on its own, or "11 (printed p.9)" when the two differ."""
    if printed is None or printed == str(page):
        return str(page)
    return f"{page} (printed p.{printed})"


def format_page_range(
    page_start: int,
    page_end: int,
    printed_start: str | None,
    printed_end: str | None,
) -> str:
    """A span of pages: "11 (printed p.9)", or "39-41 (printed p.37-39)".

    A span whose two ends are the same page is written as one page. Where only
    one end has a printed number, the printed span is filled in from what is
    known rather than guessed: a missing start falls back to its file position,
    and a missing end leaves the printed start standing alone. Nothing is
    inferred from the offset between the two numbers — a document can restart
    its numbering anywhere.
    """
    if page_start == page_end:
        return format_page_ref(page_start, printed_start or printed_end)

    span = f"{page_start}-{page_end}"
    if printed_end is not None and printed_end != str(page_end):
        return f"{span} (printed p.{printed_start or page_start}-{printed_end})"
    if printed_start is not None and printed_start != str(page_start):
        return f"{span} (printed p.{printed_start})"
    return span


# --------------------------------------------------------------------------- #
# Documents
# --------------------------------------------------------------------------- #


class _Docs:
    """Names each document once, and formats page references with those names."""

    def __init__(self, state: RunState) -> None:
        self._refs: dict[str, DocRef] = {}
        # The documents listing any part of the study in a field GATE reads as
        # one answer where they agree (gate/__init__.py:entry_listings), set by
        # build_report_model, so a review reason replays GATE's own inputs.
        self.listing: dict[str, set[str]] = {}
        # The counted Schedules of Events, the evidence a `periods` display's
        # `absent` reads (3 December 2026).
        self.schedules: list[ScheduleRead] = [
            sc for sc in state.schedules if sc.counted and sc.columns
        ]
        kinds: dict[str, str] = {}
        for d in state.documents:
            kinds[d.id] = d.kind or "other"
        # Provenance carries a kind even when state.documents is empty, which
        # is the case when a report is rebuilt from extraction.json.
        for p in _all_provenance(state):
            kinds.setdefault(p.doc_id, p.doc_kind)

        by_kind: dict[str, list[str]] = defaultdict(list)
        for doc_id, kind in kinds.items():
            by_kind[kind].append(doc_id)

        docs = {d.id: d for d in state.documents}
        # Each page's text as the quote check compares it, so that Appendix A can
        # say which of several cited pages a quote is from. Empty when a report
        # is rebuilt from extraction.json without the documents.
        self._texts: dict[tuple[str, int], str] = {
            (d.id, page): comparable_text(text)
            for d in state.documents for page, text in d.page_texts.items()
        }
        for kind, ids in by_kind.items():
            base = _KIND_CODES.get(kind, kind.title())
            for i, doc_id in enumerate(ids, 1):
                code = base if len(ids) == 1 else f"{base} {i}"
                found = docs.get(doc_id)
                self._refs[doc_id] = DocRef(
                    doc_id=doc_id,
                    code=code,
                    filename=PurePath(found.path).name if found else None,
                    pages=(found.pages or None) if found else None,
                )

    @property
    def refs(self) -> list[DocRef]:
        return list(self._refs.values())

    def code(self, doc_id: str) -> str:
        ref = self._refs.get(doc_id)
        return ref.code if ref else doc_id

    def quote_page(self, quote: str | None, provs: list[Provenance]) -> str | None:
        """The first of `provs` whose page holds `quote` whole, as a reference,
        where `provs` name more than one page. None where they name one, and
        where no page among them holds the quote whole: a quote running over a
        page break, or one read from a table rather than the page's text."""
        pages = list(dict.fromkeys((p.doc_id, p.page) for p in provs))
        wanted = comparable_text(quote or "")
        if len(pages) < 2 or not wanted:
            return None
        for p in provs:
            if wanted in self._texts.get((p.doc_id, p.page), ""):
                return self.pages([p])
        return None

    def holds(self, doc_id: str, page: int, quote: str) -> bool:
        """Whether the page's text holds `quote` whole."""
        wanted = comparable_text(quote).casefold()
        return bool(wanted) and wanted in self._texts.get((doc_id, page), "").casefold()

    def same_passage(
        self, a: tuple[str, int, str], b: tuple[str, int, str],
    ) -> bool:
        """Whether two quotes, each with its document and page, are one passage:
        the same page of the same document, one quote holding the other as
        whole words, the shorter at least SAME_PASSAGE_WORDS words long, and
        that page's text holding the longer as whole words and the shorter
        exactly once. Without the whole words and the count, "75" sites was the
        passage "10 visits per site for a total of 750 visits", and "1-2
        subjects enrolled", in two rows of RFP p.4's table, was each row's
        passage (pipeline-rules-reviewer, 23 November 2026)."""
        if (a[0], a[1]) != (b[0], b[1]):
            return False
        one, two = (comparable_text(q).casefold() for q in (a[2], b[2]))
        short, long = sorted((one, two), key=len)
        if len(short.split()) < SAME_PASSAGE_WORDS:
            return False
        bounded = re.compile(rf"(?<!\w){re.escape(short)}(?!\w)")
        if not bounded.search(long):
            return False
        # The page must hold the longer quote, and the shorter exactly once, so
        # the shorter can only have been read from the longer's passage. Not
        # where the page lacks its text (a report rebuilt without its input
        # PDFs matched "1-2 subjects enrolled" with each RFP p.4 row again), nor
        # where it lacks the quotes: a record citing the wrong page, or quoting
        # a table block (pipeline-rules-reviewer, final readings).
        # The longer as whole words too: "0 visits per site" is in "10 visits
        # per site" as letters only (pipeline-rules-reviewer, last reading).
        page = self._texts.get((a[0], a[1]), "").casefold()
        whole = re.compile(rf"(?<!\w){re.escape(long)}(?!\w)")
        return bool(whole.search(page)) and len(bounded.findall(page)) == 1

    def name_ids(self, text: str) -> str:
        """Swap document ids in model-written text for the names the report uses.
        Only the ids change; the adjudicator's words are otherwise left as written.
        An id written just after the document's own name is dropped, so "the
        amendment doc-8488122a", "the RFP (doc-ab170554, page 3)" and "the RFP
        (doc-ab170554)" read "the amendment", "the RFP (page 3)" and "the RFP",
        not "the amendment Amendment" (run r-20261123-oct29-run4, Appendix B) or
        "the RFP (RFP)" (run r-20261123-oct29-run5)."""
        for doc_id, ref in self._refs.items():
            name, id_ = re.escape(ref.code), re.escape(doc_id)
            text = re.sub(rf"\b({name})\s+{id_}\b", r"\1", text, flags=re.IGNORECASE)
            text = re.sub(rf"\b({name})\s+\({id_},\s*", r"\1 (", text, flags=re.IGNORECASE)
            text = re.sub(rf"\b({name})\s+\({id_}\)", r"\1", text, flags=re.IGNORECASE)
            text = re.sub(rf"\b{id_}\b", ref.code, text, flags=re.IGNORECASE)
        return text

    def pages(self, provenance: list[Provenance]) -> str:
        """Each document once with its pages in order: "Amendment p.12, 42; RFP p.2".

        A page whose printed number differs from its position in the file shows
        both — "Amendment p.11 (printed p.9), 18 (printed p.16)". See
        `format_page_ref`.
        """
        pages: dict[str, dict[int, str | None]] = {}
        for p in provenance:
            printed = pages.setdefault(p.doc_id, {})
            # Several records can cite one page. They come from the same
            # document, so any printed number among them is that page's number;
            # the first one found stands.
            if printed.get(p.page) is None:
                printed[p.page] = p.printed_page
        return "; ".join(
            f"{self.code(doc_id)} p."
            + ", ".join(format_page_ref(n, ns[n]) for n in sorted(ns))
            for doc_id, ns in pages.items()
        )


def _all_provenance(state: RunState) -> list[Provenance]:
    out: list[Provenance] = []
    for rf in state.resolved:
        out += rf.sources
    for c in state.contradictions:
        out += [r.provenance for r in c.records]
    return out


# --------------------------------------------------------------------------- #
# Building the model
# --------------------------------------------------------------------------- #


def report_entries(
    state: RunState, registry: Registry,
) -> tuple[list[ResolvedField], list[ResolvedField]]:
    """The entries report.pdf and report.xlsx print, and the entries kept in
    extraction.json only (follow-ups 1 and 2 of Prompt C, Oliver, 2026-10-19).

    Only when a Schedule of Events was counted, and only by a variable's
    `from_schedule` in config/fields.yaml, never by its id:
    - every entry of the `table` variable: the model's own reading of the
      schedule, which the counted table printed in its row replaces;
    - an entry of the `stage_totals` variable that is not found, once DERIVE
      has written the stage totals, whatever its quote, page or confidence:
      the stage totals answer the variable (Oliver, 2026-10-19, after run
      r-20261019-prompt-c3 printed a quoted "why no total" entry beside them).
      A total a document states is still printed.
    Nothing is worked out here; entries are only left out of the reports.
    """
    kept: list[ResolvedField] = []
    if registry.schedule_table is not None and any(
        s.counted and s.columns for s in state.schedules
    ):
        table = {f.id for f in registry.fields if f.from_schedule == "table"}
        totals = {f.id for f in registry.fields if f.from_schedule == "stage_totals"}
        summed = {rf.field_id for rf in state.resolved if rf.field_id in totals and rf.derived_from}
        kept = [
            rf for rf in state.resolved
            if rf.field_id in table or (
                rf.field_id in summed and rf.status == "not_found" and not rf.derived_from
            )
        ]
    printed = [rf for rf in state.resolved if not any(rf is k for k in kept)]
    return printed, kept


def build_report_model(state: RunState, registry: Registry) -> ReportModel:
    docs = _Docs(state)
    field_by_id = {f.id: f for f in registry.fields}
    # A run made before the registry last changed can hold rows for variables
    # config/fields.yaml no longer defines (on 29 October 2026 the visit
    # intensity, the placebo assumption and four monitoring variables went).
    # They are left out of every part of the report; extraction.json keeps them.
    # The document names above are still read from the whole run.
    state = state.model_copy(update={
        "resolved": [rf for rf in state.resolved if rf.field_id in field_by_id],
        "contradictions": [c for c in state.contradictions if c.field_id in field_by_id],
    })
    docs.listing = entry_listings(state.resolved, {
        f.id: f for f in registry.fields if f.one_answer_when_documents_agree
    })

    # The main table, the review list, the disagreements and Appendices A and B
    # read only the entries the report prints, and only the disagreements of a
    # variable with an entry printed: a variable whose every entry is kept in
    # extraction.json (the model's visit frequencies once the Schedule of Events
    # is counted) gets no numbered disagreement either (Oliver, 2026-10-19).
    # The document names and Appendix C read the run.
    printed, kept_out = report_entries(state, registry)
    hidden = {rf.field_id for rf in kept_out} - {rf.field_id for rf in printed}
    shown = state.model_copy(update={
        "resolved": printed,
        "contradictions": [c for c in state.contradictions if c.field_id not in hidden],
    })

    decisions = _decisions(shown, field_by_id, docs, registry.report_wording)
    decision_no = {d.signature: d.no for d in decisions}

    by_field: dict[str, list[ResolvedField]] = defaultdict(list)
    for rf in shown.resolved:
        by_field[rf.field_id].append(rf)

    # Every variable's rows first: a block can quote a variable of another group.
    rows_by_field: dict[str, list[Row]] = {}
    for fd in registry.fields:
        leader = field_by_id.get(fd.follows_conflict_of or "")
        rows_by_field[fd.id] = _rows_for(
            fd, by_field.get(fd.id, []), docs, decision_no, registry.report_wording,
            leader.label if leader else None,
        )

    # A variable with an `entries` or `periods` display is one row, built from
    # its entries' keys (fixes 1, 3 and 7 of the 2026-10-12 brief). A run made
    # before RECONCILE kept those keys (ResolvedField.statements) has none, and
    # keeps the default rows. A variable printed in an entries row's headline
    # has no row of its own, but only when that row was built.
    shown_as: dict[str, Row] = {}
    in_headline: set[str] = set()
    for fd in registry.fields:
        # A `breakdown` display reads the rows themselves, so it needs no keys.
        if isinstance(fd.display, BreakdownDisplay):
            if any(r.status != "not_found" for r in rows_by_field[fd.id]):
                shown_as[fd.id] = _breakdown_row(
                    fd, fd.display, rows_by_field, by_field, field_by_id, docs,
                    registry.report_wording,
                )
            continue
        entries = by_field.get(fd.id, [])
        # A periods display that always prints some periods prints them, each
        # reading "Not found in the documents", when no document gives any.
        always = (
            isinstance(fd.display, PeriodsDisplay) and bool(fd.display.always)
            and all(rf.status == "not_found" for rf in entries)
        )
        if not any(rf.statements for rf in entries) and not always:
            continue
        if isinstance(fd.display, EntriesDisplay):
            shown_as[fd.id] = _entries_row(
                fd, fd.display, entries, rows_by_field, field_by_id, docs,
                registry.report_wording,
            )
            in_headline |= {h.field for h in fd.display.headline_fields}
        elif isinstance(fd.display, PeriodsDisplay):
            shown_as[fd.id] = _periods_row(
                fd, fd.display, entries, rows_by_field, field_by_id, docs,
                registry.report_wording,
            )

    # The Schedule of Events READ_SCHEDULE counted (Prompt C), in the rows of
    # the variables `from_schedule` names; before the `when_not_found` rows, as
    # the stage totals are a value.
    schedule = _visit_schedule(shown, registry, docs)
    if schedule is not None:
        _show_schedule(
            schedule, registry, shown_as, rows_by_field, by_field, docs, state.resolved,
        )

    # A variable no document gives, with what its `when_not_found` says about
    # why (fix 4 of the 2026-10-12 brief).
    for fd in registry.fields:
        note = fd.when_not_found
        if note is None or fd.id in shown_as:
            continue
        entries = by_field.get(fd.id, [])
        # A record scoped "why no total" that nonetheless gives a value is a
        # value, so the variable is printed as usual.
        if all(rf.status == "not_found"
               or (rf.value is None and scope_has_phrase(rf.scope, note.because_scopes))
               for rf in entries):
            shown_as[fd.id] = _not_found_row(fd, note, entries, rows_by_field, field_by_id, docs)

    sections: list[GroupSection] = []
    found = 0
    # The rows of each variable printed under another (`shown_under`), by the
    # variable they are printed under, in registry order.
    under: dict[str, list[Row]] = defaultdict(list)
    for group in registry.groups:
        rows: list[Row] = []
        schedules: list[Schedule] = []
        taken = set(group.block.replaces) if group.block is not None else set()
        for fd in (f for f in registry.fields if f.group == group.id):
            field_rows = rows_by_field[fd.id]
            noted = fd.id in shown_as and shown_as[fd.id].status == "not_found"
            # A row standing for the variable with a value is found, though the
            # entries behind it are kept out of the report (report_entries).
            if not noted and (
                fd.id in shown_as or any(r.status != "not_found" for r in field_rows)
            ):
                found += 1
            if fd.id in in_headline:
                continue
            if fd.shown_under is not None:
                under[fd.shown_under] += _under_rows(fd, shown_as, field_rows)
                continue
            if fd.id in shown_as and fd.id not in taken:
                rows.append(shown_as[fd.id])
                continue
            if fd.id in taken:
                # The block's row stands where the first variable it replaces stood.
                if group.block is not None and not any(r.members for r in rows):
                    rows.append(_block_row(
                        group.block, rows_by_field, by_field, field_by_id, docs,
                        registry.report_wording,
                    ))
                continue
            if len(field_rows) > SCHEDULE_THRESHOLD:
                schedules.append(Schedule(fd.id, fd.label, fd.budget_driver, field_rows))
                rows.append(_pointer_row(fd, field_rows))
            else:
                rows += field_rows
        sections.append(GroupSection(group, rows, schedules))

    # Each `shown_under` variable's rows go at the end of the last row of the
    # variable they are printed under. Where that variable has no row of its
    # own (it is printed in another row's headline), they keep rows of their own.
    for target, rows_under in under.items():
        home = next((
            r for section in reversed(sections) for r in reversed(section.rows)
            if r.field_id == target
        ), None)
        if home is not None:
            home.under += rows_under
            continue
        section = next(
            s for s in sections if s.group.id == field_by_id[rows_under[0].field_id].group
        )
        for r in rows_under:
            r.heading = None
        section.rows += rows_under

    wording = registry.report_wording
    numbered = [c for c in state.contradictions if _signature(c) in decision_no]
    # The notes that say something of their own line, printed under every line
    # that has it (`_once_each`): a note naming the disagreement that quotes a
    # line's own passage is one, as an arm or a period line sharing a passage
    # with another lost it under every line but the first
    # (pipeline-rules-reviewer, final reading, 23 November 2026).
    per_line = {wording.other_wordings, wording.period_not_found}
    for section in sections:
        for r in section.rows:
            per_line |= _note_shared_passages(
                r, numbered, decision_no, docs, wording, field_by_id,
            )
    _point_to_rows(
        [r for section in sections for r in section.rows], docs, wording, field_by_id,
    )

    # A variable's further rows (another scope, a value kept apart) follow its
    # first with an empty Variable cell, its scope in grey where it has one.
    for section in sections:
        prev = None
        for r in section.rows:
            r.table = _once_each(
                _table_rows(r, wording, None if r.field_id != prev else ""), per_line,
            )
            prev = r.field_id
        for sch in section.schedules:
            for r in sch.rows:
                r.table = _table_rows(r, wording, scope_only=True)

    return ReportModel(
        run_id=state.run_id,
        registry_version=registry.registry_version,
        documents=docs.refs,
        groups=sections,
        decisions=decisions,
        dismissed=_dismissed(shown, field_by_id, docs, registry.report_wording),
        evidence=_evidence(shown, field_by_id, docs, decision_no, registry.report_wording),
        glossary=_glossary(registry, schedule),
        variables_total=len(registry.fields),
        variables_found=found,
        removed=_removed(state, docs),
        kept_out=kept_out,
        also_read=registry.report_wording.side_also.split("{", 1)[0].strip(),
    )


def _glossary(registry: Registry, schedule: VisitSchedule | None) -> list[Term]:
    """Each field's `plain`, and with a visit table printed, what its Key
    considerations column means, after the table variable's own term
    (follow-up 4 of Prompt C); then the abbreviations in
    `report_wording.terms`."""
    terms = []
    config = registry.schedule_table
    for f in registry.fields:
        if f.plain:
            terms.append(Term(f.label, f.plain))
        if (f.from_schedule == "table" and config is not None and schedule is not None
                and schedule.tables):
            w = config.wording
            terms.append(Term(w.considerations, w.considerations_plain))
    terms += [Term(term, plain) for term, plain in registry.report_wording.terms.items()]
    return terms


# How much of a removed passage Appendix C prints. One or two sentences is enough
# to recognise which passage went and to find it on the page named beside it; the
# whole text is in extraction.json.
REMOVED_EXTRACT_CHARS = 300


def _removed(state: RunState, docs: _Docs) -> list[RemovedText]:
    """Appendix C: what MARK_OTHER_STUDY took out, in document and page order."""
    ordered = sorted(state.removed_passages, key=lambda p: (p.doc_id, p.page_start, p.heading))
    return [
        RemovedText(
            doc_code=docs.code(p.doc_id),
            heading=p.heading,
            pages="p." + format_page_range(
                p.page_start, p.page_end, p.printed_page_start, p.printed_page_end
            ),
            verdict="whole section" if p.verdict == "other_study" else "part of the section",
            reason=p.reason,
            extract=_shorten(p.text, REMOVED_EXTRACT_CHARS),
        )
        for p in ordered
    ]


def _shorten(text: str, limit: int) -> str:
    """One line of `text`, cut to `limit` characters.

    Line breaks are collapsed because a removed passage comes straight out of a
    PDF's page text, where a sentence is broken wherever the line ended.
    """
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _items(rf: ResolvedField, fd: FieldDef | None, wording: ReportWording) -> list[str]:
    """A resolved entry's value as the items an analyst reads. A question a
    rule in config/fields.yaml says does not arise has no value, and reads as
    `report_wording.not_applicable` ("N/A", Prompt B item 4)."""
    if rf.status == "not_found":
        return ["—"]
    if rf.status == "not_applicable":
        return [wording.not_applicable]
    return format_value(rf.value, fd)


def _rows_for(
    fd: FieldDef,
    entries: list[ResolvedField],
    docs: _Docs,
    decision_no: dict[tuple[object, ...], int],
    wording: ReportWording,
    follows_label: str | None = None,
) -> list[Row]:
    if not entries:
        return [Row(
            field_id=fd.id, label=fd.label, scope=None, budget_driver=fd.budget_driver,
            status="not_found",
            values=[ValueLine(items=["—"], status="not_found", confidence=0.0, sources="")],
        )]

    # One row per part of the study, using the same scope rule RECONCILE uses,
    # so the report never merges two rows the pipeline kept apart.
    by_scope: dict[str | None, list[ResolvedField]] = {}
    for rf in entries:
        by_scope.setdefault(normalize_scope(rf.scope), []).append(rf)

    rows = []
    # The row with no scope first, so that it is the one drawn beside the
    # variable's label and needs no label of its own (fix 11 of the 2026-10-12
    # brief: it used to come later, labelled "Part not stated").
    for scope_key, group in sorted(by_scope.items(), key=lambda kv: kv[0] is not None):
        values: dict[str, ValueLine] = {}
        for rf in group:
            items = _items(rf, fd, wording)
            key = _same_key(items)
            line = values.get(key)
            if line is None:
                values[key] = ValueLine(
                    items=items, status=rf.status, confidence=rf.confidence,
                    sources="", entries=[rf],
                )
            else:
                line.entries.append(rf)
                line.confidence = min(line.confidence, rf.confidence)
                if _STATUS_RANK.get(rf.status, 0) < _STATUS_RANK.get(line.status, 0):
                    line.status = rf.status
        for line in values.values():
            line.sources = docs.pages([p for rf in line.entries for p in _stating(rf, fd)])

        lines = list(values.values())
        verdicts = [rf.contradiction.verdict for rf in group if rf.contradiction]
        verdict = next((v for v in verdicts if v in NEEDS_DECISION), None) or (
            verdicts[0] if verdicts else None
        )
        no = next(
            (decision_no[_signature(rf.contradiction)] for rf in group
             if rf.contradiction and _signature(rf.contradiction) in decision_no),
            None,
        )
        # GATE hands a `follows_conflict_of` field the LEADER's contradiction, so
        # the contradiction on this row can carry another variable's field_id.
        # Where it does, the report names that variable.
        borrowed = follows_label if any(
            rf.contradiction is not None and rf.contradiction.field_id != fd.id
            for rf in group
        ) else None
        row = _fold_rewordings(fd, Row(
            field_id=fd.id,
            label=fd.label,
            # name_ids: an entry RECONCILE kept out of the arm match carries its
            # document's id in its scope (reconcile/__init__.py:_scope_checks).
            scope=_capital(_scope_words(docs.name_ids(group[0].scope), wording), wording)
            if scope_key is not None and group[0].scope else None,
            budget_driver=fd.budget_driver,
            status=min((ln.status for ln in lines), key=lambda s: _STATUS_RANK.get(s, 0)),
            values=lines,
            verdict=verdict,
            decision_no=no,
            reasons=_review_reasons(
                fd, group, no, borrowed, docs.name_ids, docs.listing.get(fd.id, set()),
            ),
            follows_label=borrowed,
            where_notes=[wording.others_checked] if any(
                rf.contradiction is not None and rf.contradiction.verdict == "not_a_conflict"
                and _own_disagreement(rf) is not None
                for rf in group
            ) else [],
        ))
        _add_sides(row, fd, docs, decision_no, wording)
        _add_proof(row, fd, group, docs, wording)
        if REASON_DISMISSED_DISAGREEMENT in row.reasons:
            for rf in group:
                row.others += [
                    s for s in _also_sides(rf, fd, docs, entries, wording)
                    if (s.doc, s.text) not in {(o.doc, o.text) for o in row.others}
                ]
        if row.status == "needs_review" and all(rf.derived_from for rf in group):
            _add_derived(row, group, docs, wording)
        if borrowed is not None and no is not None:
            _add_follow_lines(row, fd, group, docs, wording, no)
        rows.append(row)
    if isinstance(fd.display, ScopesDisplay):
        return [_scope_parts(fd, fd.display, rows)]
    return rows


def _note_shared_passages(
    row: Row,
    numbered: list[Contradiction],
    decision_no: dict[tuple[object, ...], int],
    docs: _Docs,
    wording: ReportWording,
    fields: Mapping[str, FieldDef],
) -> set[str]:
    """Under a row whose passage — the same document, page and words — is also
    one side of another variable's numbered Disagreement, a grey note naming
    it, so a value is never read as settled one line above the same words in
    dispute. Run r-20261123-oct29-run6 printed the RFP's "40 month study
    duration" as the time window to budget for, Confirmed, and the same
    passage as the RFP's side of Disagreement 2, the whole study's duration
    (report-usability-reviewer, 23 November 2026). The status is GATE's and
    is left as it is: whether that window is the budget's is asked of Angus
    Gray (angus-asks question 4). A row with its own disagreement, or one that
    already depends on one, says it already. Rows printed under the row too.
    Returns the notes written, each its own line's (`_once_each`)."""
    written: set[str] = set()
    for r in (*row.below, *row.under, *row.parts):
        written |= _note_shared_passages(r, numbered, decision_no, docs, wording, fields)
    if row.depends_on is not None or (row.sides and row.decision_no is not None):
        return written

    # The same passage: the same page of the same document, one quote holding
    # the other (`_Docs.same_passage`). Run6's window quoted "Study Duration 40
    # month study duration; enrollment over", the disagreement "40 month study
    # duration".
    stated = _own_passages(row, docs, fields)

    def shares(r: FieldRecord) -> bool:
        return any(
            docs.same_passage(own, (r.provenance.doc_id, r.provenance.page, r.quote))
            for own in stated
        )

    for c in numbered:
        if c.field_id == row.field_id:
            continue
        shared = next((r for r in c.records if shares(r)), None)
        if shared is None:
            continue
        note = ReportWording.fill(
            wording.same_passage, decision_no[_signature(c)],
            doc=docs.code(shared.provenance.doc_id),
        )
        if note not in row.where_notes:
            row.where_notes.append(note)
        written.add(note)
    return written


def _own_passages(
    row: Row, docs: _Docs, fields: Mapping[str, FieldDef],
) -> list[tuple[str, int, str]]:
    """The document, page and words of each passage a row's value rests on:
    the passages its line prints where the row is one line of a variable
    (`Row.passages`); each page's own quote where RECONCILE kept one per page
    (`ResolvedField.source_quotes`); the records of the row's own difference
    that state its value (`_stating_records`), where ADJUDICATE wrote the row;
    else the row's one quote on the page that holds it (pipeline-rules-reviewer,
    23 November 2026: a period line was compared with every period's passages,
    and one quote with every page its row cites). Not every record of the
    difference on a page the row cites: ADJUDICATE's one row cites every
    on-topic page, the other values' too, and a difference borrowed through
    `follows_conflict_of` is another variable's (pipeline-rules-reviewer, final
    reading: "Needed" was given RFP p.4's passage, read as "Likely needed")."""
    if row.passages is not None:
        return row.passages
    out: list[tuple[str, int, str]] = []
    for v in row.values:
        for rf in v.entries:
            stating = _stating_records(rf, fields.get(rf.field_id))
            if rf.source_quotes and len(rf.source_quotes) == len(rf.sources):
                out += [
                    (p.doc_id, p.page, q)
                    for p, q in zip(rf.sources, rf.source_quotes, strict=True) if q
                ]
            elif stating is not None:
                out += [
                    (r.provenance.doc_id, r.provenance.page, r.quote)
                    for r in stating if r.quote
                ]
            elif rf.quote:
                # Only a page that holds the quote: `_Docs.same_passage` finds
                # nothing on any other (plan-conformance-reviewer, last reading).
                holding = [p for p in rf.sources if docs.holds(p.doc_id, p.page, rf.quote)]
                out += [(p.doc_id, p.page, rf.quote) for p in holding[:1]]
    return out


def _point_to_rows(
    rows: list[Row], docs: _Docs, wording: ReportWording, fields: Mapping[str, FieldDef],
) -> None:
    """A side printed under a row (`Row.others`) whose passage is another
    variable's row's own (`_Docs.same_passage`) names that row in place of its
    quote (`report_wording.side_same_row`), so a passage is printed once. Run
    r-20261123-oct29-run6 printed the RFP's pharmacy monitoring request as the
    "Pharmacy monitoring visits" row at the top of its section and again as
    the RFP's side of "Unblinded monitoring likely required", the RFP's
    "Likely needed" having been read from it (plan-conformance-reviewer,
    second reading, 23 November 2026; angus-asks B8 asks for a pointer, not a
    repeat). A numbered disagreement's sides keep their quotes: they are what
    the reader decides between."""

    def walk(rs: list[Row]) -> list[Row]:
        return [x for r in rs for x in (r, *walk([*r.below, *r.under, *r.parts]))]

    every = walk(rows)
    owned = [(r, _own_passages(r, docs, fields)) for r in every if r.label]
    for row in every:
        for side in row.others:
            if side.passage is None:
                continue
            other = next((
                r for r, passages in owned
                if r.field_id != row.field_id
                and any(docs.same_passage(own, side.passage) for own in passages)
            ), None)
            if other is not None:
                side.pointer = ReportWording.fill(wording.side_same_row, label=other.label)


def _also_sides(
    rf: ResolvedField,
    fd: FieldDef,
    docs: _Docs,
    entries: list[ResolvedField],
    wording: ReportWording,
) -> list[Side]:
    """What the on-topic passages of the row's dismissed difference say other
    than the row's value, as sides printed under the row: "RFP: Likely needed —
    "Pharmacy Monitoring Visits …"", with its pages in the Where cell. The
    review reason alone, "the passages differ", did not say what to check
    (report-usability-reviewer, 23 November 2026, on run
    r-20261123-oct29-run4's "Schedule of activities present"). A side, not a
    note under the pages: a Where cell holds one page list, and the quote shows
    whether the passage states the value or the tool read it from other words
    (plan-conformance-reviewer and report-usability-reviewer, on run
    r-20261123-oct29-run6, where RFP p.4 gave "Likely needed" from the words
    "Pharmacy Monitoring Visits").

    A value another row of the same difference already shows is left out: where
    ADJUDICATE chose no value, each record is its own row, and the side would
    only repeat those rows."""
    c = rf.contradiction
    if c is None or c.field_id != rf.field_id:
        return []
    off = set(c.off_topic_record_indexes)
    own = _signature(c)
    shown = {
        _value_key(_items(e, fd, wording)) for e in entries
        if e.contradiction is not None and _signature(e.contradiction) == own
    } | {_value_key(format_value(rf.value, fd))}
    sides = _sides(
        c, fd, docs,
        skip=lambda i, r: i in off or _value_key(_record_items(r, fd)) in shown,
    )
    for side in sides:
        side.also = True
    return sides


def _not_found_row(
    fd: FieldDef,
    note: NotFoundNote,
    entries: list[ResolvedField],
    rows_by_field: dict[str, list[Row]],
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
) -> Row:
    """A variable no document gives, as its `when_not_found` explains it.

    The value reads "Not found in the documents" (`report_wording.not_found`),
    as every not-found value does (rule 3). The note's own lines, each passage
    saying why there is no value, quoted, and where to look instead are grey
    notes under the pages in the Where cell, as every other note is (layout
    rule 8 of 29 October 2026); the pages are the quoted passages'.

    Fix 4 of the 2026-10-12 brief. The reason is only ever a document's own
    sentence, from a record scoped as `because_scopes` names; with none, no
    reason is printed. Those records stay the row's `members`, so they are
    still counted, listed and quoted in Appendix A. Nothing here works out a
    value.
    """
    notes = list(note.lines)
    because: list[Provenance] = []
    for rf in entries:
        if rf.quote and scope_has_phrase(rf.scope, note.because_scopes):
            notes.append(_without_pages(ReportWording.fill(
                note.because_line, quote=" ".join(rf.quote.split()), pages="",
            )))
            because += rf.sources
    for other in note.see:
        notes.append(note.see_line.format(label=field_by_id[other].label))
    return Row(
        field_id=fd.id,
        label=fd.label,
        scope=None,
        budget_driver=fd.budget_driver,
        status="not_found",
        values=[ValueLine(
            items=["—"], status="not_found", confidence=0.0, sources=docs.pages(because),
        )],
        members=[r for r in rows_by_field.get(fd.id, []) if r.values[0].entries],
        where_notes=notes,
    )


_LEADING_WORD = re.compile(r"(\s*)([^\W\d_]+)")


def _capital(text: str, wording: ReportWording) -> str:
    """A label the documents worded, with its first letter capitalised:
    "accrual period" reads "Accrual period" and "cohort:NEOD001 arm" reads
    "Cohort:NEOD001 arm" (addition 3 to stage 6 of the 2026-10-12 plan). Only
    when the letters the label starts with are all lower case, so "mL", "eCRF"
    and "iPad" stay as written, and never when they are a word listed in
    `report_wording.never_capitalised`: capitalising a label must not change a
    value, and "mg per dose" stays "mg per dose" (Prompt B item 8)."""
    m = _LEADING_WORD.match(text)
    if m is None or not m.group(2).islower() or m.group(2) in wording.never_capitalised:
        return text
    at = m.start(2)
    return text[:at] + text[at].upper() + text[at + 1:]


def _scope_words(scope: str, wording: ReportWording) -> str:
    """A scope as the report prints it: its `<kind>:` prefix, as the design.parts
    hint defines the kinds, as a word from report_wording.scope_kinds, so that
    "cohort:NEOD001 arm" reads "Cohort: NEOD001 arm". A scope with no listed
    prefix is printed as stored; Appendix A prints every scope as stored,
    with only its first letter capitalised (_capital)."""
    kind, sep, name = scope.partition(":")
    word = wording.scope_kinds.get(re.sub(r"[\s-]+", "_", kind.strip().lower()))
    if not sep or word is None or not name.strip():
        return scope
    return ReportWording.fill(wording.scope_kind, kind=word, name=name.strip())


def _block_row(
    block: Block,
    rows_by_field: dict[str, list[Row]],
    by_field: dict[str, list[ResolvedField]],
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
    wording: ReportWording,
) -> Row:
    """A group's `block`: one row with the headline variable's value and a line
    for each of `block.lines`. The rows it replaces are its `members`, so the
    review list and the counts still see each one; Appendix A is built from the
    resolved values and never sees the block.

    Its status is its most-attention member's, as a `scopes` row's is its
    most-attention part's, and it carries a member's disagreement number, so a
    block holding a disagreement reads Disagreement.
    """
    members = [r for fid in block.replaces for r in rows_by_field.get(fid, [])]
    lines: list[BlockText] = []
    for line in block.lines:
        fd = field_by_id[line.field]
        label = line.label or fd.label
        for row in rows_by_field.get(line.field, []):
            named = f"{label} ({row.scope})" if row.scope else label
            lines += _block_lines(
                line, named, row, by_field.get(line.field, []), fd, docs, wording,
            )
    # A variable the block takes with no line of its own is in Appendix A when
    # it was found; when it was not, that is said here, as its row said it.
    # When it is in a numbered disagreement — the headline included — both sides
    # are said here too, as they are on every Disagreement row (fix 2), so the
    # block never names a disagreement it does not describe.
    on_lines = {line.field for line in block.lines}
    for fid in block.replaces:
        if fid in on_lines:
            continue
        own = rows_by_field.get(fid, [])
        for row in own:
            if row.sides and row.decision_no is not None:
                named = f"{field_by_id[fid].label} ({row.scope})" if row.scope else (
                    field_by_id[fid].label
                )
                lines += _block_lines(
                    BlockLine(field=fid), named, row, by_field.get(fid, []), field_by_id[fid],
                    docs, wording,
                )
        if fid != block.headline and all(r.status == "not_found" for r in own):
            lines.append(BlockText(ReportWording.fill(
                wording.block_not_found, label=field_by_id[fid].label,
            )))
    # The block's own scope is None, so a scoped headline value says its part,
    # or two parts' values would read "Needed; Not needed" with no way to tell
    # which is which.
    head = [
        replace(v, items=[f"{r.scope}: {v.items[0]}", *v.items[1:]]) if r.scope else v
        for r in rows_by_field.get(block.headline, []) for v in r.values
    ]
    return Row(
        field_id=block.headline,
        label=block.label,
        scope=None,
        budget_driver=any(field_by_id[f].budget_driver for f in block.replaces),
        status=min((m.status for m in members), key=lambda st: _STATUS_RANK.get(st, 0)),
        values=head,
        decision_no=next((m.decision_no for m in members if m.decision_no is not None), None),
        members=members,
        block_lines=lines,
    )


def _block_lines(
    line: BlockLine,
    label: str,
    row: Row,
    entries: list[ResolvedField],
    fd: FieldDef,
    docs: _Docs,
    wording: ReportWording,
) -> list[BlockText]:
    """One variable's lines in a block, in report_wording's sentences: what it
    was found to be and where, each document's side where the documents
    disagree, or a derived variable's reasons."""
    fill = ReportWording.fill
    if row.status == "not_found":
        return [BlockText(fill(wording.block_not_found, label=label))]
    if row.status == "not_specified":
        # Its value is None, printed "—"; the line says what the status says.
        pages = docs.pages([p for v in row.values for rf in v.entries for p in rf.sources])
        return [BlockText(fill(
            wording.block_value, label=label, value=_ENUM_WORDS["not_specified"], pages=pages,
        ))]
    # Only the pages that state the value (fix 2), not every record's page.
    stating = [p for v in row.values for rf in v.entries for p in _stating(rf, fd)]
    # A line's wording says a document asks for something, so it is used only
    # where a document states a value: not on a disagreement, which gives both
    # sides below, and not where the document says it does not specify one.
    states = not (row.sides and row.decision_no is not None) and bool(stating) and all(
        rf.status != "not_specified" and rf.value is not None
        and str(rf.value).strip().casefold() not in _NOT_SPECIFIED
        for v in row.values for rf in v.entries
    )
    if line.wording is not None and states:
        codes = list(dict.fromkeys(docs.code(p.doc_id) for p in stating))
        text = fill(
            line.wording, doc=_join_words(codes), value="; ".join(v.text for v in row.values),
            pages=docs.pages(stating),
        )
        # The wording names no variable, so a scoped row says its part first.
        return [BlockText(f"{row.scope}: {text}" if row.scope else text)]
    if row.sides and row.decision_no is not None:
        out = [BlockText(fill(wording.block_disagree, n=row.decision_no, label=label))]
        for side in row.sides:
            text = (
                fill(wording.block_side, pages=side.sources, quote=side.quote,
                     cut="…" if side.quote_cut else "")
                if side.quote and side.passages == 1
                else fill(wording.block_side_value, pages=side.sources, value=side.text)
            )
            out.append(BlockText(text, indent=1))
        return out
    why = next((rf.why for rf in entries if rf.why), None)
    if why is not None:
        return [BlockText(docs.name_ids(why))]
    out = []
    for v in row.values:
        quote = next((rf.quote for rf in v.entries if rf.quote), None)
        if quote is None:
            out.append(BlockText(fill(
                wording.block_value, label=label, value=v.text, pages=v.sources,
            )))
            continue
        first, cut = _first_sentence(quote)
        out.append(BlockText(fill(
            wording.block_stated, label=label, value=v.text,
            quote=first, cut="…" if cut else "", pages=v.sources,
        )))
    return out


def _add_derived(
    row: Row, group: list[ResolvedField], docs: _Docs, wording: ReportWording
) -> None:
    """A derived row says it was worked out, why, and from which pages."""
    row.derived_status = wording.derived_status
    why = next((rf.why for rf in group if rf.why), None)
    if why is None:
        return
    # name_ids: the reasons can carry an evidence row's scope, which the model
    # wrote and which may hold a document id, as every other scope may.
    row.why = ReportWording.fill(wording.derived_why, why=docs.name_ids(why))
    pages = docs.pages([p for rf in group for p in rf.sources])
    if pages:
        row.evidence_pages = pages


def _numbered_own(
    rf: ResolvedField, decision_no: dict[tuple[object, ...], int]
) -> Contradiction | None:
    """The entry's own disagreement, when it has a number in the Disagreements table."""
    c = _own_disagreement(rf)
    return c if c is not None and _signature(c) in decision_no else None


def _add_sides(
    row: Row,
    fd: FieldDef,
    docs: _Docs,
    decision_no: dict[tuple[object, ...], int],
    wording: ReportWording,
) -> None:
    """Both sides of the row's own numbered disagreement, and the line under them.

    Fix 2 of the 2026-10-12 brief. A borrowed disagreement (`follows_conflict_of`)
    has no sides here: its records are about another variable.
    """
    own = next(
        (c for line in row.values for rf in line.entries
         if (c := _numbered_own(rf, decision_no)) is not None),
        None,
    )
    if own is None:
        return
    for line in row.values:
        line.on_sides = all(_numbered_own(rf, decision_no) is not None for rf in line.entries)
    n = decision_no[_signature(own)]
    row.sides = _sides(own, fd, docs)
    row.disagreement = own
    if own.resolved_value is None:
        row.decision_line = ReportWording.fill(wording.row_no_value_chosen, n)
    else:
        # A run made before precedence recorded its winner has no document
        # to name, and one made before 2026-10-16 no rule.
        doc = (_doc_word(docs.code(own.winning_doc_id))
               if own.winning_doc_id else "first-ranked document")
        why = wording.precedence_why.get(own.precedence_rule or "",
                                         wording.precedence_why["default"])
        row.decision_line = ReportWording.fill(
            wording.row_shown_provisional, n,
            value="; ".join(format_value(own.resolved_value, fd)),
            why=ReportWording.fill(why, doc=doc),
        )
        row.provisional = ReportWording.fill(
            wording.row_provisional, n,
            value="; ".join(format_value(own.resolved_value, fd)),
            why=ReportWording.fill(why, doc=doc),
        )


def _sides(
    c: Contradiction,
    fd: FieldDef | None,
    docs: _Docs,
    skip: Callable[[int, FieldRecord], bool] | None = None,
) -> list[Side]:
    """One side per document and value, in the order the records came; a
    record `skip` names (its number, from 1, and the record) is left out.

    A side's pages are the pages of the records giving that value, and no
    other: a page beside a value must state it (fix 2 of 2026-10-09). So a
    document that gives two values is two sides, and neither value leaves the
    row (pipeline-rules-reviewer, 2026-10-12). The text is the chosen record's
    when it is among them, else the most confident, and so is the quote: a
    side resting on several passages quotes the one its text is from
    (layout 6 of the 29 October 2026 plan; run r-20261123-oct29-run6 printed
    the amendment's "approximately 42 months" with no quote). Each record, with
    its own value, page and quote, is also in Appendix A (_evidence).
    """
    groups: dict[tuple[str, str], list[tuple[int, FieldRecord]]] = {}
    for i, r in enumerate(c.records, 1):
        if skip is not None and skip(i, r):
            continue
        key = (r.provenance.doc_id, _value_key(_record_items(r, fd)))
        groups.setdefault(key, []).append((i, r))
    # A document giving several values prints them without quotes, which would
    # make the row the length of Appendix A; each quote is there with its page.
    sides_of = Counter(doc_id for doc_id, _ in groups)
    out = []
    for (doc_id, _), recs in groups.items():
        chosen = next((r for i, r in recs if i == c.winning_record_index), None)
        best = chosen or max((r for _, r in recs), key=lambda r: r.confidence)
        quote, cut = _side_quote(best.quote) if sides_of[doc_id] == 1 else (None, False)
        passages = len({" ".join(r.quote.split()) for _, r in recs})
        # A side on several pages quotes one passage, so it says whose page that
        # is: run6's whole-study amendment side quoted p.15's sentence beside
        # "Amendment p.15 (printed p.13), 24 (printed p.22)", and p.24 words it
        # otherwise (pipeline-rules-reviewer, 23 November 2026).
        # The page whose text holds the quote, not the page the record cites:
        # EXTRACT checks a record's page only against its task's pages, and
        # saved runs cite p.4 for a sentence on p.98 (pipeline-rules-reviewer,
        # final reading). None where no cited page holds it whole.
        several = len({r.provenance.page for _, r in recs}) > 1
        quote_from = (
            docs.quote_page(best.quote, [r.provenance for _, r in recs])
            if quote and several else None
        )
        out.append(Side(
            sources=docs.pages([r.provenance for _, r in recs]),
            text="; ".join(_record_items(best, fd)),
            quote=quote,
            quote_cut=cut,
            doc=docs.code(doc_id),
            passages=passages,
            passage=(best.provenance.doc_id, best.provenance.page, best.quote),
            quote_from=quote_from,
        ))
    return out


# Fewest words a quote may have to be called the same passage as another
# (`_Docs.same_passage`), so a bare "75" is never one; run6's shortest such
# quote is "40 month study duration".
SAME_PASSAGE_WORDS = 2

# Longest a side's quote may be before it is cut short. The whole passage is in
# Appendix A.
SIDE_QUOTE_CHARS = 160
# Longest a passage may be to print whole on a side. Angus Gray asked on 1
# October 2026 for "not matching as supplied" to be told apart from "looks
# identical once prepared" (angus-asks B5); in run r-20261123-oct29-run6 the
# amendment's side said only "A matching placebo will not be provided for this
# study.", and its next sentence, "…which will look identical to the NEOD001
# infusion bag.", was only in Appendix A (report-usability-reviewer).
SIDE_QUOTE_WHOLE = 240
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _side_quote(quote: str) -> tuple[str, bool]:
    """A side's quote: the whole passage, flattened onto one line, where it is
    at most SIDE_QUOTE_WHOLE characters; else its first sentence
    (`_first_sentence`)."""
    flat = " ".join(quote.split())
    return (flat, False) if len(flat) <= SIDE_QUOTE_WHOLE else _first_sentence(flat)


def _first_sentence(quote: str) -> tuple[str, bool]:
    """A quote's first sentence, flattened onto one line, and whether it was cut
    short at SIDE_QUOTE_CHARS. The brief allows a quote on a row to be
    shortened to one sentence; the full quote stays in Appendix A. A cut is
    marked outside the quotation marks, so what is inside them is the
    document's own words."""
    flat = " ".join(quote.split())
    first = _SENTENCE_END.split(flat, maxsplit=1)[0]
    if len(first) <= SIDE_QUOTE_CHARS:
        return first, False
    return first[:SIDE_QUOTE_CHARS].rsplit(" ", 1)[0].rstrip(), True


def _doc_word(code: str) -> str:
    """A document's name inside a sentence: "the amendment", but "the RFP"."""
    return code if sum(ch.isupper() for ch in code) > 1 else code.lower()


def _join_words(words: list[str]) -> str:
    return " and ".join(words)


def _add_follow_lines(
    row: Row,
    fd: FieldDef,
    entries: list[ResolvedField],
    docs: _Docs,
    wording: ReportWording,
    n: int,
) -> None:
    """A row following another variable's disagreement: its status, and where
    the field has `follow_wording`, one line per document in that disagreement,
    as the disagreement's own row prints its sides (Angus Gray, 3 December
    2026: "Could this be presented on clearer separate lines as per each RFP
    document like in the row above?").

    A document giving this row a value is a side with that value, its quote
    and its pages. One that gives none is `none_side` where every record it
    has in the leading disagreement gives a `when_others_say` value, quoting
    that record with its pages ("None planned, so no timing" — "No interim
    analyses are planned for this study."), and `silent_side` otherwise,
    with no quote or page: nothing it says is cited for what it does not say
    (rule 2). Fix 2 of the 2026-10-12 brief printed two sentences instead.
    """
    row.depends_on = ReportWording.fill(wording.depends_on, n)
    if fd.follow_wording is None:
        return
    leader = next((rf.contradiction for rf in entries if rf.contradiction is not None), None)
    if leader is None:
        return
    leading = list(dict.fromkeys(r.provenance.doc_id for r in leader.records))
    stating_by_doc: dict[str, list[tuple[ResolvedField, Provenance]]] = {}
    for line in row.values:
        if line.text == "—":
            continue
        for rf in line.entries:
            for p in _stating(rf, fd):
                stating_by_doc.setdefault(p.doc_id, []).append((rf, p))
    if not stating_by_doc:
        return
    value = "; ".join(line.text for line in row.values if line.text != "—")
    none_values = set(fd.follow_wording.when_others_say)
    sides: list[Side] = []
    for doc in [*leading, *(d for d in stating_by_doc if d not in leading)]:
        if doc in stating_by_doc:
            said = stating_by_doc[doc]
            # This document's own words: a statement of its own where the row
            # holds them, else the row's quote where every page it rests on is
            # this document's, so a side never quotes another document.
            text_of = next((
                r.quote for rf, _ in said for r in rf.statements
                if r.provenance.doc_id == doc and r.quote
            ), None) or next((
                rf.quote for rf, _ in said
                if rf.quote and all(p.doc_id == doc for p in rf.sources)
            ), None)
            quote, cut = _side_quote(text_of) if text_of else (None, False)
            # Only the values this document's own pages state (rule 2): a line
            # never shows another document's timing beside this one's page.
            mine = {id(rf) for rf, _ in said}
            own_value = "; ".join(dict.fromkeys(
                line.text for line in row.values
                if line.text != "—" and any(id(rf) in mine for rf in line.entries)
            )) or value
            sides.append(Side(
                sources=docs.pages([p for _, p in said]), text=own_value, quote=quote,
                quote_cut=cut, doc=docs.code(doc),
            ))
            continue
        own = [r for r in leader.records if r.provenance.doc_id == doc]
        if own and all(str(r.value).strip() in none_values for r in own):
            best = max(own, key=lambda r: r.confidence)
            quote, cut = _side_quote(best.quote) if best.quote else (None, False)
            sides.append(Side(
                sources=docs.pages([r.provenance for r in own]),
                text=fd.follow_wording.none_side, quote=quote, quote_cut=cut,
                doc=docs.code(doc),
                passage=(best.provenance.doc_id, best.provenance.page, best.quote),
            ))
        else:
            sides.append(Side(
                sources="", text=fd.follow_wording.silent_side, quote=None, doc=docs.code(doc),
            ))
    row.sides = sides
    row.decision_no = n
    for line in row.values:
        line.on_sides = True


def _scope_parts(fd: FieldDef, display: ScopesDisplay, rows: list[Row]) -> Row:
    """A `scopes` display: the variable's rows as the parts of one row, each under
    its heading, in the order config/fields.yaml lists the headings. A scope no
    heading names comes last, under its own words.

    The row's status is its most-attention part's, as a row's is its
    most-attention value's, and it carries a part's disagreement number so its
    status reads Disagreement.
    """
    headings = display.scopes

    def place(row: Row) -> int:
        return next(
            (i for i, h in enumerate(headings) if scope_has_phrase(row.scope, h.phrases)),
            len(headings),
        )

    parts = sorted(rows, key=place)
    for part in parts:
        i = place(part)
        part.heading = headings[i].label if i < len(headings) else part.scope
        part.scope_in_heading = True
    return Row(
        field_id=fd.id, label=fd.label, scope=None, budget_driver=fd.budget_driver,
        status=min((p.status for p in parts), key=lambda s: _STATUS_RANK.get(s, 0)),
        values=[],
        decision_no=next((p.decision_no for p in parts if p.decision_no is not None), None),
        parts=parts,
    )


# --------------------------------------------------------------------------- #
# `entries` and `periods` displays (fixes 1, 3 and 7 of the 2026-10-12 brief)
# --------------------------------------------------------------------------- #
#
# Each is one row whose `members` are the variable's own rows, so the review
# list, the counts and assert_nothing_lost see every value as before, and whose
# `block_lines` say the entries key by key, merged across the documents by
# reconcile/entries.py. Every word printed comes from config/fields.yaml: the
# display's wordings, `report_wording`, or the documents' own values.


def _key_text(key: EntryKey, value: Any, as_kind: bool, wording: ReportWording) -> str:
    """One key's value as the report prints it. An enum value is in words, and
    the kind of part (`as_kind`) in `scope_kinds`' word for it ("Arm")."""
    if key.type == "enum":
        token = str(value)
        return (wording.scope_kinds.get(token) if as_kind else None) or humanize_enum(token)
    return format_value(value, None)[0]


def _entry_words(
    entry: MergedEntry, kind_key: str | None, wording: ReportWording,
    leave_out: set[str] | None = None,
) -> dict[str, str]:
    """Each key's shown value as the report prints it, but the keys `leave_out`
    names."""
    out: dict[str, str] = {}
    for name, km in entry.keys.items():
        if name in (leave_out or set()):
            continue
        text = _key_text(km.key, km.value, name == kind_key, wording)
        if text and text != "—":
            out[name] = text
    return out


def _pick(alternatives: list[str], words: dict[str, str]) -> str | None:
    """The first wording whose every `{key}` has a value, filled in."""
    for alt in alternatives:
        if all(k in words for k in placeholders(alt)):
            for k in placeholders(alt):
                alt = alt.replace("{" + k + "}", words[k])
            return alt
    return None


def _differ_lines(
    entry: MergedEntry, names: list[str], records: list[FieldRecord],
    key_words: dict[str, str], docs: _Docs, wording: ReportWording, indent: int,
) -> list[BlockText]:
    """A line for each key in `names`, the keys the records give different
    values for (`MergedEntry.differing`), each value with the pages that state
    it. Such a key is left out of the entry's own lines, which would otherwise
    print one value as settled."""
    out = []
    for name in names:
        km = entry.keys[name]
        by_value: dict[str, tuple[Any, list[FieldRecord]]] = {}
        for r in records:
            if isinstance(r.value, dict) and name in r.value:
                said = r.value[name]
                by_value.setdefault(same_key(said), (said, []))[1].append(r)
        values = "; ".join(
            ReportWording.fill(
                wording.entries_differ_value,
                value=_key_text(km.key, said, False, wording),
                pages=docs.pages([r.provenance for r in rs]),
            )
            for said, rs in by_value.values()
        )
        # key_words are written for the middle of a sentence; this line starts with one.
        label = key_words.get(name) or humanize_enum(name)
        out.append(BlockText(ReportWording.fill(
            wording.entries_differ, label=label[:1].upper() + label[1:], values=values,
        ), indent))
    return out


def _reworded(entry: MergedEntry, leave_out: set[str]) -> bool:
    """A text key the documents word in more than one way."""
    return any(
        len({same_key(v) for vs in km.by_doc.values() for v, _ in vs}) > 1
        for name, km in entry.keys.items() if km.key.type == "text" and name not in leave_out
    )


def _join_list(items: list[str], wording: ReportWording) -> str:
    """"a", "a and b", "a, b and c", with `entries_and` before the last."""
    if len(items) < 2:
        return "".join(items)
    return ", ".join(items[:-1]) + wording.entries_and + items[-1]


def _leftovers(entries: list[ResolvedField], fd: FieldDef) -> list[BlockText]:
    """A value of the variable that is not an entry: a record NORMALIZE could
    not read as one keeps its text, and is printed as it is rather than lost."""
    return [
        BlockText(format_value(member, fd)[0])
        for rf in entries if isinstance(rf.value, list)
        for member in rf.value if not isinstance(member, dict)
    ]


def _display_row(
    fd: FieldDef, members: list[Row], head: str, sources: str, lines: list[BlockText],
    where_notes: list[str],
) -> Row:
    """The one row of an `entries` or `periods` display. Its status is its
    most-attention member's, and its figure the lowest member's, as a block's.
    `where_notes` are printed under the Where cell's pages."""
    scored = [
        v.confidence for m in members for v in m.values if v.status != "not_found"
    ]
    # No members: the counted visit table's row (_show_schedule), whose status
    # _counted_by_tool sets.
    status = min(
        (m.status for m in members), key=lambda st: _STATUS_RANK.get(st, 0), default="not_found",
    )
    return Row(
        field_id=fd.id,
        label=fd.label,
        scope=None,
        budget_driver=fd.budget_driver,
        status=status,
        values=[ValueLine(
            items=[head], status=status, confidence=min(scored, default=0.0), sources=sources,
        )],
        decision_no=next((m.decision_no for m in members if m.decision_no is not None), None),
        members=members,
        block_lines=lines,
        where_notes=where_notes,
    )


def _part_title(
    display: EntriesDisplay, words: dict[str, str], n: int, wording: ReportWording,
) -> str:
    """The title an `entries` display gives its `n`th part, from the part's
    keys as `_entry_words` prints them."""
    return _capital(_pick(display.title, {**words, "n": str(n)}) or str(n), wording)


def _titled_parts(
    fd: FieldDef, display: EntriesDisplay, entries: list[ResolvedField], wording: ReportWording,
) -> list[tuple[str | None, str]]:
    """Each part of an `entries` display, in its order, as its scope (as
    normalize_scope reads it) and its title, so another display naming the same
    parts names them as this one does."""
    may_differ = fd.may_word_differently if fd.one_answer_when_documents_agree else None
    out = []
    parts = [rf for rf in entries if rf.statements]
    for n, rf in enumerate(parts, 1):
        entry = merge_entry(fd, rf.statements)
        words = _entry_words(entry, display.kind_key, wording, set(entry.differing(may_differ)))
        out.append((normalize_scope(rf.scope), _part_title(display, words, n, wording)))
    return out


def _entries_row(
    fd: FieldDef,
    display: EntriesDisplay,
    entries: list[ResolvedField],
    rows_by_field: dict[str, list[Row]],
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
    wording: ReportWording,
) -> Row:
    """An `entries` display: a block of lines per part (fix 1 of the 2026-10-12
    brief), and under the Where cell's pages what only one document states and
    whether other wordings are in Appendix A (Prompt B item 3).

    A part's lines are its keys' shown values, in the display's wordings; a
    key the documents give different values for (`MergedEntry.differing`: a
    counted key, or a text key two documents state that is not in
    `may_word_differently`) is a line naming each value and its pages instead;
    each document's own name for the part
    (`label_key`) is printed where the title does not already say it; and
    RECONCILE's note on a part one document alone lists is printed under it.
    """
    fill = ReportWording.fill
    parts = [rf for rf in entries if rf.statements]
    merged = [merge_entry(fd, rf.statements) for rf in parts]
    label = {display.label_key} if display.label_key else set()
    lines: list[BlockText] = []
    # A key two documents state differently is a conflict, but the naming keys
    # this field's documents may word differently, as GATE reads it.
    may_differ = fd.may_word_differently if fd.one_answer_when_documents_agree else None
    differing = [e.differing(may_differ) for e in merged]
    # The titles a `breakdown` display naming these parts prints too.
    titles = [title for _, title in _titled_parts(fd, display, entries, wording)]
    # Each part is printed inside the variable's own Value cell (Angus Gray, 3
    # December 2026: "It would be great if this breakdown of arm information
    # could be combined into the 'cohorts/arms/dose levels/parts' section above
    # ... I would not consider these as separate variables"): its title in bold,
    # its lines under it. Until then each part was a row of its own with its own
    # status and pages (29 October 2026). Its pages are the variable's, and its
    # passages are in Appendix A. A key the documents give different values for
    # is still a row per value under the variable, named by the part, with that
    # value's pages; a note RECONCILE wrote on a part is under the variable's
    # pages.
    below: list[Row] = []
    in_cell: list[BlockText] = []
    part_notes: list[str] = []
    for rf, entry, unsettled, title in zip(parts, merged, differing, titles, strict=True):
        words = _entry_words(entry, display.kind_key, wording, set(unsettled))
        part_lines: list[BlockText] = []
        for alternatives in display.lines:
            line = _pick(alternatives, words)
            if line is not None:
                part_lines.append(BlockText(_capital(line, wording), keep=True))
        if display.label_key and display.label_key in entry.keys:
            for doc, said in entry.keys[display.label_key].by_doc.items():
                for value, _ in said:
                    if same_key(value) in same_key(title):
                        continue
                    part_lines.append(BlockText(fill(
                        display.label_line, doc=docs.code(doc), value=str(value).strip(),
                    ), keep=True))
        in_cell.append(BlockText(title, bold=True, keep=True))
        in_cell += [replace(line, indent=line.indent + 1) for line in part_lines]
        if rf.review_note and rf.status != "needs_review":
            part_notes.append(docs.name_ids(rf.review_note))
        # The part's name heads its first side only: the rows under it are read
        # as the same part's (Angus Gray, 3 December 2026, comment 1).
        for n, differ in enumerate(_differ_rows(
            fd, entry, unsettled, rf.statements, display.key_words, docs, wording,
        )):
            differ.heading = differ.heading or (title if n == 0 else "")
            below.append(differ)

    # How many parts, of which kind.
    # One kind only when every part states it and all agree.
    kind: str | None = None
    kind_key = display.kind_key
    if kind_key and all(kind_key in e.keys and e.keys[kind_key].agreed for e in merged):
        kinds = {str(e.keys[kind_key].value) for e in merged}
        kind = kinds.pop() if len(kinds) == 1 else None
    one_kind = (wording.scope_kinds.get(kind) or humanize_enum(kind)).lower() if kind else None
    if len(merged) == 1 and one_kind:
        kinds_word = one_kind
    else:
        kinds_word = display.count.get(kind or "", display.count.get("mixed", ""))
    count = fill(wording.entries_count, len(merged), kinds=kinds_word).strip()

    # The line saying what the documents agree on was taken out by Prompt B
    # item 3 (Angus Gray, 2026-10-13): the row's status, Confirmed at its
    # confidence, already says it.
    listing = list(dict.fromkeys(d for e in merged for d in e.docs))
    notes: list[str] = []

    # Keys one document alone states, wherever any document states them.
    if len(listing) > 1:
        alone: dict[str, list[str]] = {}
        for name, word in display.key_words.items():
            stating = {d for e in merged if name in e.keys for d in e.keys[name].stated_by}
            if len(stating) == 1:
                alone.setdefault(next(iter(stating)), []).append(word)
        for doc, words_of in alone.items():
            what = _join_list(words_of, wording)
            notes.append(fill(
                wording.entries_only_one if len(words_of) == 1 else wording.entries_only_many,
                what=what[:1].upper() + what[1:], doc=_doc_word(docs.code(doc)),
            ))
    if any(_reworded(e, label | set(d)) for e, d in zip(merged, differing, strict=True)):
        notes.append(wording.other_wordings)
    lines += _leftovers(entries, fd)

    # The headline: the count, then each headline variable's value.
    head = [count]
    members = list(rows_by_field.get(fd.id, []))
    for h in display.headline_fields:
        own = rows_by_field.get(h.field, [])
        members += own
        texts = list(dict.fromkeys(
            line.text for r in own for line in r.values
            if r.status != "not_found" and line.text != "—"
        ))
        if texts:
            head.append(fill(h.wording, value="; ".join(texts)))
    sources = docs.pages(
        [r.provenance for rf in parts for r in rf.statements]
        + [p for h in display.headline_fields for r in rows_by_field.get(h.field, [])
           for v in r.values for e in v.entries for p in _stating(e, field_by_id[h.field])]
    )
    row = _display_row(
        fd, members, ", ".join(head), sources, in_cell + lines,
        notes + list(dict.fromkeys(part_notes)),
    )
    # Each part's reason for review, as GATE flagged it, now that the parts are
    # in the row's own cell rather than rows with reasons of their own.
    part_reasons = _review_reasons(
        fd, parts, None, None, docs.name_ids, docs.listing.get(fd.id, set()),
    )
    row.reasons = list(dict.fromkeys([*row.reasons, *part_reasons]))
    row.below = below
    return row


def _breakdown_row(
    fd: FieldDef,
    display: BreakdownDisplay,
    rows_by_field: dict[str, list[Row]],
    by_field: dict[str, list[ResolvedField]],
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
    wording: ReportWording,
) -> Row:
    """A `breakdown` display (fix 10 and the CRF half of fix 11 of the
    2026-10-12 brief): the total and the figure for each part in the headline,
    and under it a line per part, named as the `parts_from` display names it,
    and the total.

    Every figure is a row of the variable as the documents state it; nothing
    is added up or divided. A row that is neither a part, the each figure nor
    the total keeps its own line, under its scope words, and a row whose
    documents disagree, or say they do not specify it, gives its lines as a
    block line does (`_block_lines`), so its sides are on the row. The rows
    are the display's `members`, so the review list still sees each one.
    """
    fill = ReportWording.fill
    rows = rows_by_field.get(fd.id, [])

    titles: dict[str | None, tuple[int, str]] = {}
    if display.parts_from is not None:
        pfd = field_by_id[display.parts_from]
        if isinstance(pfd.display, EntriesDisplay):
            for i, (key, title) in enumerate(_titled_parts(
                pfd, pfd.display, by_field.get(pfd.id, []), wording,
            )):
                titles.setdefault(key, (i, title))

    def scope_of(row: Row) -> str | None:
        return next((rf.scope for v in row.values for rf in v.entries), None)

    def plain(row: Row) -> bool:
        return row.status not in ("not_found", "not_specified", "not_applicable") and not (
            row.sides and row.decision_no is not None
        )

    def text(row: Row) -> str:
        return "; ".join(v.text for v in row.values)

    def figure(row: Row) -> str | None:
        return _same_key(row.values[0].items) if plain(row) and len(row.values) == 1 else None

    below: list[Row] = []

    def own_lines(name: str, row: Row) -> list[BlockText]:
        # A row of its own under the breakdown's, named as the line would have
        # been, so its sides or its "not specified" keep their own pages in the
        # Where cell (Angus Gray, 29 October 2026). Its value lines stay where
        # they were: the review list and the counts read `members`.
        sub = replace(row, heading=name, scope_in_heading=True)
        below.append(sub)
        return []

    def named(row: Row) -> str:
        return _capital(row.scope or fd.label, wording)

    parts: list[tuple[int, str, Row]] = []
    each: list[Row] = []
    total: list[Row] = []
    other: list[Row] = []
    for row in rows:
        if row.status == "not_found":
            continue
        scope = scope_of(row)
        key = normalize_scope(scope)
        if key is not None and key in titles:
            parts.append((*titles[key], row))
        elif scope_has_phrase(scope, display.each):
            each.append(row)
        # "total" is the whole-study scope as RECONCILE and GATE read it
        # (normalize_scope: "all arms", "overall"), whatever the words.
        elif key == "total" or scope_has_phrase(scope, display.total):
            total.append(row)
        else:
            other.append(row)
    parts.sort(key=lambda t: t[0])

    lines: list[BlockText] = []
    for _, title, row in parts:
        if plain(row):
            lines.append(BlockText(fill(display.part_line, part=title, value=text(row))))
        else:
            lines += own_lines(title, row)

    # The each figure is said once, in the headline, where every part's figure
    # reads the same as it; one that does not agree is printed as it is.
    each_figures = {figure(r) for r in each}
    folds = len(each_figures) == 1 and None not in each_figures and all(
        figure(r) in each_figures for _, _, r in parts
    )
    each_text = "; ".join(dict.fromkeys(text(r) for r in each)) if folds else None
    for row in each if not folds else []:
        if plain(row):
            lines.append(BlockText(fill(display.each_differs, value=text(row))))
        else:
            lines += own_lines(named(row), row)

    for row in other:
        if not plain(row):
            lines += own_lines(named(row), row)
        elif row.scope:
            lines.append(BlockText(fill(display.part_line, part=named(row), value=text(row))))
        else:
            lines.append(BlockText(text(row)))

    # The total closes the part lines; with no part lines the headline says it.
    stated = [r for r in total if plain(r)]
    for row in total:
        if not plain(row):
            lines += own_lines(named(row), row)
        elif parts:
            lines.append(BlockText(fill(display.total_line, value=text(row))))

    words: dict[str, str] = {}
    if stated:
        words["total"] = "; ".join(dict.fromkeys(text(r) for r in stated))
    if each_text is not None:
        words["each"] = each_text
    also = []
    for h in display.also:
        found = list(dict.fromkeys(
            v.text for r in rows_by_field.get(h.field, [])
            for v in r.values if r.status != "not_found" and v.text != "—"
        ))
        if found:
            also.append(fill(h.wording, value="; ".join(found)))
    if also:
        words["also"] = ", ".join(also)
    head = _pick(display.headline, words) or "—"
    chosen = next(
        (w for w in display.headline if all(k in words for k in placeholders(w))), "",
    )
    # A figure the chosen headline does not say, and no line says, gets a line,
    # so no wording in config/fields.yaml can take a stated figure out of view.
    if "each" in words and "each" not in placeholders(chosen):
        lines += [BlockText(fill(display.part_line, part=named(r), value=text(r))) for r in each]
    if "total" in words and "total" not in placeholders(chosen) and not parts:
        lines += [BlockText(fill(display.total_line, value=text(r))) for r in stated]

    # The pages of every figure printed in this row's own cell, and of the
    # `also` values where the headline says them; a row of its own (`below`)
    # prints its own pages.
    apart = {id(b.values[0]) for b in below if b.values}
    sources = docs.pages(
        [p for r in rows if not (r.values and id(r.values[0]) in apart)
         for v in r.values for rf in v.entries for p in _stating(rf, fd)]
        + [p for h in display.also if "also" in placeholders(chosen)
           for r in rows_by_field.get(h.field, [])
           for v in r.values for e in v.entries for p in _stating(e, field_by_id[h.field])]
    )
    row = _display_row(fd, rows, head, sources, lines, [])
    row.below = below
    return row


def _word_key(text: str) -> str:
    """Two headings read the same if they differ only in case, spacing and
    punctuation: a label "Follow-up" repeats the period "Follow up"."""
    return " ".join(re.sub(r"[\W_]+", " ", text).split()).casefold()


# The amount a wording starts with: "42 months" of "42 months (total study
# duration)". Not "approximately 42 months": that wording starts with a word.
_LEADING_AMOUNT = re.compile(r"\s*(\d+(?:\.\d+)?\s+[^\W\d_]+)\b")


def _leading_amount(r: FieldRecord) -> tuple[dict[str, Any], str] | None:
    """The amount a record's value is, or its wording starts with, and the words
    to print for it; else None. The words read as an amount only if NORMALIZE's
    duration reader reads them as one, so "1 visit per site" is no amount.

    A wording with a second amount is not shortened (Prompt B item 7): "42 months
    to 48 months" and "3 years 6 months" mean more than their first amount, so
    they print in full."""
    if isinstance(r.value, dict) and set(r.value) == {"n", "unit"}:
        return r.value, format_value(r.value, None)[0]
    m = _LEADING_AMOUNT.match(r.value) if isinstance(r.value, str) else None
    if m is None:
        return None
    amount = normalize_duration(m.group(1))
    if amount is None or set(amount) != {"n", "unit"}:
        return None
    if amount_count(m.string) > 1:
        return None
    return amount, m.group(1)


def _disputed_values(c: Contradiction, fd: FieldDef | None) -> str:
    """The disputed values for a line that only points at the disagreement, one
    per document: "42 vs 40 months".

    Item 4 of Oliver's 2026-10-13 prompt, with his change: a document with a
    record that is an amount, or whose wording starts with one ("42 months
    (total study duration)"), gives only its amounts; any other document gives
    each of its values as its side on the row words it (the chosen record's
    wording, else the most confident record's). When every
    document gives amounts and they are all in one unit, the unit is printed
    once. Run r-20261012-angus2 printed the amendment's three wordings and the
    RFP's 40 months here. The disagreement's own row and Appendix A keep every
    wording. Nothing is converted or added up.
    """
    by_doc: dict[str, list[tuple[int, FieldRecord]]] = {}
    for i, r in enumerate(c.records, 1):
        by_doc.setdefault(r.provenance.doc_id, []).append((i, r))
    amounts: list[tuple[dict[str, Any], str]] = []
    said: list[str] = []
    for recs in by_doc.values():
        mine = [a for _, r in recs if (a := _leading_amount(r)) is not None]
        if mine:
            amounts += mine
            said += [words for _, words in mine]
            continue
        # Each value the document gives, worded as its side on the row words it.
        groups: dict[str, list[tuple[int, FieldRecord]]] = {}
        for i, r in recs:
            groups.setdefault(_same_key(_record_items(r, fd)), []).append((i, r))
        for group in groups.values():
            chosen = next((r for i, r in group if i == c.winning_record_index), None)
            best = chosen or max((r for _, r in group), key=lambda r: r.confidence)
            said.append("; ".join(_record_items(best, fd)))
    units = {str(a["unit"]).casefold() for a, _ in amounts}
    if len(amounts) == len(said) and len(units) == 1:
        ns = dict.fromkeys(format_value(a["n"], None)[0] for a, _ in amounts)
        return " vs ".join(ns) + f" {amounts[0][0]['unit']}"
    return " vs ".join(dict.fromkeys(said))


def _periods_row(
    fd: FieldDef,
    display: PeriodsDisplay,
    entries: list[ResolvedField],
    rows_by_field: dict[str, list[Row]],
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
    wording: ReportWording,
) -> Row:
    """A `periods` display: a row of its own per stretch of the study, under the
    variable's label, in the order of `order_key`'s values, each merged across
    the documents (fixes 3 and 7 of the 2026-10-12 brief).

    Since 29 October 2026 (Angus Gray: "screening period in bold, this is how
    long it is, ... and then on the right-hand side, the references") each
    stretch is a row of `below`: its heading in bold in the Variable column,
    its line as the value, its own status and the pages its passages are on.
    A value `always` lists gets its row, under that heading, whether or not a
    document states it; one no document states reads "Not found in the
    documents". Entries whose scope names a part of the study (`scope_kinds`)
    are rows with that part in grey under their heading; every other entry is
    one of the study's own, whatever scope the model gave it. The variable's
    own row has no value, status or pages of its own."""
    fill = ReportWording.fill
    order_key = next(k for k in fd.entry_keys() if k.name == display.order_key)
    # The heading is printed in the Variable column, so a line naming it leaves it out.
    line_wordings = [_no_heading(w) for w in display.lines]

    def place(value: Any) -> int:
        return order_key.values.index(value) if value in order_key.values else len(
            order_key.values
        )

    by_part: dict[str | None, list[tuple[ResolvedField, FieldRecord]]] = {}
    for rf in entries:
        part = rf.scope if rf.scope and _scope_words(rf.scope, wording) != rf.scope else None
        by_part.setdefault(part, []).extend((rf, r) for r in rf.statements)
    if display.always:
        by_part.setdefault(None, [])
    below: list[Row] = []
    # Each line whose passages word it more than one way: "Other wordings are
    # quoted in Appendix A." goes under its own pages. Not under the variable's
    # own row, which has no value, status or pages (layout rule 4 of the 29
    # October 2026 plan; plan-conformance-reviewer, on run r-20261123-oct29-run6),
    # and not under the first such line alone, where it read as that line's
    # only (plan-conformance-reviewer, second reading: run 6's treatment and
    # follow-up are worded two ways too).
    reworded: list[Row] = []
    # A stretch some part of the study states is not "Not found" for the
    # study (pipeline-rules-reviewer, 23 November 2026: "Screening: Not found
    # … No passage in the documents describes this stage." printed above
    # "Screening (Part: A): 28 days").
    stated_anywhere = {
        str(merge_entry(fd, group).value(display.order_key))
        for said in by_part.values()
        for group in period_groups([r for _, r in said], display)
    }
    for part, said in sorted(by_part.items(), key=lambda kv: kv[0] is not None):
        scope = (
            _capital(_scope_words(docs.name_ids(part), wording), wording) if part else None
        )
        lines: list[tuple[int, Row]] = []
        stated: set[str] = set()
        by_value: dict[str, Row] = {}
        for group in period_groups([r for _, r in said], display):
            entry = merge_entry(fd, group)
            # A key read two ways, but the keys that only name a day, a visit or
            # the stretch, is printed with each of its values under the line, as
            # GATE keeps such a row in review (gate/__init__.py:periods_agree).
            # A variable the Schedule of Events replaces keeps GATE's older rule,
            # and so its older lines.
            unsettled = (
                entry.stated_two_ways(
                    display.may_word_differently,
                    display.names_of(entry.value(display.order_key)),
                    grouped_by=[display.order_key, *display.one_per],
                )
                if fd.from_schedule is None else entry.differing(None)
            )
            words = _entry_words(entry, None, wording, set(unsettled))
            value = entry.value(display.order_key)
            stated.add(str(value))
            template = next(
                (w for w in line_wordings if all(k in words for k in placeholders(w))), None,
            )
            # The line's words, from one passage where one passage gives them
            # all, so one passage's start is never joined to another's end
            # (plan-conformance-reviewer, 23 November 2026).
            shown = _one_passage(fd, entry, group, placeholders(template) if template else [])
            if shown is not None and isinstance(shown.value, dict):
                chosen = shown.value
                # The stretch's own name from that passage too, where it gives
                # one, so a line never prints one passage's name beside another
                # passage's words (pipeline-rules-reviewer, 23 November 2026).
                named_keys = [k for w in display.heading for k in placeholders(w)]
                words.update({
                    k: _key_text(entry.keys[k].key, chosen[k], False, wording)
                    for k in dict.fromkeys([*placeholders(template or ""), *named_keys])
                    if k in entry.keys and chosen.get(k) not in (None, "")
                })
            heading_wordings = [
                w for w in display.heading
                if len({_word_key(words.get(k, "")) for k in placeholders(w)})
                == len(placeholders(w))
            ]
            named = _pick(heading_wordings, words)
            fixed = display.named(str(value))
            heading = fixed or _capital(named or "—", wording)
            printed: list[str] = list(placeholders(template)) if template else []
            # No line wording applies: the document's own name for the stretch,
            # where the heading is not already that name.
            text = _pick([template], words) if template else None
            if text is None:
                text = named if named and _word_key(named) != _word_key(heading) else "—"
                printed += [k for w in heading_wordings[:1] for k in placeholders(w)]
            elif (
                str(value) in display.when_stated and named
                and _word_key(named) != _word_key(heading)
            ):
                # A period printed only where a document states one says what
                # the document calls it: "a separate open-label extension study
                # of NEOD001" is not a stretch of this study's own budget.
                rest = text if (template or "").startswith("{") else text[:1].lower() + text[1:]
                text = f"{named}, {rest}"
                printed += [k for w in heading_wordings[:1] for k in placeholders(w)]
            elif not fixed:
                printed += [k for w in heading_wordings[:1] for k in placeholders(w)]
            text = _capital(text, wording)
            note = display.notes.get(str(value))
            text = f"{text} {note}" if note else text
            text = _period_answer(display, str(value), entry.value(display.answer_key)
                                  if display.answer_key else None, text, wording)
            text = _period_lead(display, str(value), text)
            rfs = list({id(rf): rf for rf, r in said if any(r is g for g in group)}.values())
            status = min((rf.status for rf in rfs), key=lambda st: _STATUS_RANK.get(st, 0))
            stating = _period_stating(entry, group, printed, shown)
            line = _line_row(
                fd, heading, text, status, docs.pages([r.provenance for r in stating]),
                rfs, scope, docs.name_ids,
            )
            line.passages = [
                (r.provenance.doc_id, r.provenance.page, r.quote) for r in stating if r.quote
            ]
            line.cited = [r.provenance for r in stating]
            no_length = display.no_length.get(str(value))
            if no_length and entry.value(display.length_key) in (None, ""):
                line.where_notes.append(no_length)
            line.below = _differ_rows(fd, entry, unsettled, group, {}, docs, wording)
            lines.append((place(value), line))
            if part is None:
                by_value[str(value)] = line
            if _reworded(entry, set(display.one_per)):
                reworded.append(line)
        if part is None:
            for value, label in display.always.items():
                if value not in stated and value not in stated_anywhere:
                    # What the "not found" refers to (angus-asks L13): a line
                    # with no pages said nothing about where the tool looked
                    # (report-usability-reviewer, on run r-20261123-oct29-run6's
                    # "Run-in").
                    missing = _absent_row(fd, display, value, label, docs) or _line_row(
                        fd, label, wording.not_found, "not_found", "", [], None,
                    )
                    if not missing.where_notes:
                        missing.where_notes.append(wording.period_not_found)
                    lines.append((place(value), missing))
                    by_value[value] = missing
            lines = _join_periods(display, lines, by_value, wording.period_not_found, docs)
        lines.sort(key=lambda t: t[0])
        below += [row for _, row in lines]
    for see in display.see_also:
        other = field_by_id[see.field]
        rows = [p for r in rows_by_field.get(see.field, []) for p in (r.parts or [r])]
        disputed = next((r for r in rows if r.sides and r.decision_no is not None), None)
        if disputed is not None and disputed.decision_no is not None:
            own = disputed.disagreement
            values = _disputed_values(own, other) if own else " vs ".join(
                dict.fromkeys(s.text for s in disputed.sides)
            )
            below.append(_line_row(fd, None, fill(
                see.disagree, disputed.decision_no, label=other.label, values=values,
            ), "needs_review", "", []))
        else:
            below.append(_line_row(fd, None, fill(see.wording, label=other.label), "", "", []))
    for rf in entries:
        for leftover in _leftovers([rf], fd):
            below.append(_line_row(
                fd, None, leftover.text, rf.status, docs.pages(rf.sources), [rf],
            ))
    for line in reworded:
        line.where_notes.append(wording.other_wordings)
    row = _display_row(fd, list(rows_by_field.get(fd.id, [])), "", "", [], [])
    row.below = below
    # Flagged for review lists the variable as one row, in its lines' words, not
    # as its entries' raw keys (plan-conformance-reviewer, 23 November 2026):
    # the periods stated more than one way where there are any, else every
    # period a document gives.
    questioned = [b for b in below if b.heading and b.below]
    given = questioned or [b for b in below if b.heading and b.status != "not_found"]
    row.review_as_one = True
    # Listed as one row, it gives its members' reasons: since it was, the row
    # printed an empty reason (pipeline-rules-reviewer, final reading).
    row.reasons = list(dict.fromkeys(x for m in row.members for x in m.reasons))
    row.review_text = "; ".join(
        f"{b.heading}: " + (
            "; ".join(d.values[0].text for d in b.below) if b.below else b.values[0].text
        )
        for b in given
    ) or None
    return row


def _period_answer(
    display: PeriodsDisplay, value: str, answer: Any, text: str, wording: ReportWording,
) -> str:
    """A `when_stated` line in its `answers` wording for the entry's answer
    ("No — a separate open-label extension study … (budgeted separately)";
    Angus Gray, 3 December 2026). Any other line, or one whose entry gives no
    answer, as it is."""
    if value not in display.when_stated or answer in (None, ""):
        return text
    template = display.answers.get(str(answer).lower())
    if template is None:
        return text
    line = text if not text[:1].isupper() or text[:2].isupper() else text[:1].lower() + text[1:]
    return _capital(template.replace("{line}", line), wording)


def _period_lead(display: PeriodsDisplay, value: str, text: str) -> str:
    """The line with its `leads` words before it, where it says one of them."""
    lead = display.leads.get(value)
    if lead is None or not any(_says_word(text, w) for w in lead.says):
        return text
    first = text if text[:2].isupper() else text[:1].lower() + text[1:]
    return f"{lead.lead} {first}"


def _says_word(text: str, word: str) -> bool:
    """Whether `text` says `word` as a whole word, ignoring case."""
    pattern = rf"(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _absent_row(
    fd: FieldDef, display: PeriodsDisplay, value: str, label: str, docs: _Docs,
) -> Row | None:
    """The line of a stretch no document states that the counted Schedule of
    Events shows is not there (`display.absent`): its `says`, confirmed, citing
    the schedule's pages, with its note under them. None when the display has
    no `absent` for the value, no schedule was counted, or a column heading of
    one names the stretch, so the line keeps saying it was not found (rule 3)."""
    absent = display.absent.get(value)
    if absent is None or not docs.schedules:
        return None
    for sc in docs.schedules:
        for col in sc.columns:
            if scope_has_phrase(f"{col.period} {col.timing}", absent.words):
                return None
    cited = [p for sc in docs.schedules for p in _schedule_pages(sc)]
    row = _line_row(fd, label, absent.says, "confirmed", docs.pages(cited), [], None)
    row.where_notes.append(absent.note)
    row.absent = True
    row.cited = cited
    return row


def _join_periods(
    display: PeriodsDisplay, lines: list[tuple[int, Row]], by_value: dict[str, Row],
    not_found_note: str, docs: _Docs,
) -> list[tuple[int, Row]]:
    """Each line `display.join` names printed as part of the line it joins
    (Angus Gray, 3 December 2026: screening and run-in in one cell): its words
    after the other's, in `display.joined` ("28 days (…); run-in 14 days (…)"),
    or the absent line's own words ("; no run-in"); the worse of the two
    statuses; both lines' pages and notes; and the joined line taken out.

    Where neither line is found, the cell says so once. Where only the joined
    line is not found, its own words say so ("run-in not found in the
    documents"), so the note that "no passage describes this stage", which
    would read as being about the whole cell, is not carried over."""
    for value, into in display.join.items():
        own, host = by_value.get(value), by_value.get(into)
        if own is None or host is None:
            continue
        own_text = own.values[0].text
        host_text = host.values[0].text
        own_notes = own.where_notes
        if own.status == "not_found" and not own.absent:
            own_notes = [n for n in own_notes if n != not_found_note]
        if host.status == "not_found" and own.absent:
            # "No passage describes this stage" would read as being about the
            # run-in too, which the schedule shows is not there.
            host.where_notes = [n for n in host.where_notes if n != not_found_note]
            # The host's own name: the heading's words before " / " ("Screening").
            name = display.always[into].split(" / ")[0]
            host_text = f"{name} {host_text[:1].lower()}{host_text[1:]}"
        if own.status == "not_found" and host.status == "not_found" and not own.absent:
            text = host_text
        elif own.absent:
            text = f"{host_text}; {own_text}"
        else:
            heading = display.always[value]
            words = own_text if own.status != "not_found" else own_text[:1].lower() + own_text[1:]
            text = display.joined.replace("{line}", host_text).replace(
                "{heading}", heading[:1].lower() + heading[1:] if not heading[:2].isupper()
                else heading,
            ).replace("{text}", words[:1].lower() + words[1:] if not words[:2].isupper() else words)
        # A found screening beside a run-in not found is to be reviewed, not
        # "not found": the cell states a value (rules 3 and 2).
        statuses = [st if st != "not_found" or own.status == host.status else "needs_review"
                    for st in (host.status, own.status)]
        status = min(statuses, key=lambda st: _STATUS_RANK.get(st, 0))
        line = host.values[0]
        pages = docs.pages([*host.cited, *own.cited])
        host.values = [ValueLine(
            items=[text], status=status, confidence=line.confidence, sources=pages,
            entries=[*line.entries, *own.values[0].entries],
        )]
        host.status = status
        host.cited = [*host.cited, *own.cited]
        host.where_notes = list(dict.fromkeys([*host.where_notes, *own_notes]))
        host.reasons = list(dict.fromkeys([*host.reasons, *own.reasons]))
        host.below = [*host.below, *own.below]
        host.passages = [*(host.passages or []), *(own.passages or [])] or None
        lines = [(n, r) for n, r in lines if r is not own]
    return lines


def _period_stating(
    entry: MergedEntry, group: list[FieldRecord], printed: list[str],
    shown: FieldRecord | None,
) -> list[FieldRecord]:
    """The records of one stretch whose words are the ones its line prints:
    every key the line prints (`printed`) that a record states reads as the
    line shows it, from `shown` where the line's words come from one passage,
    else as the documents' merged value. A key the line does not print, such as
    the document's own name for a stretch printed under a fixed heading, is not
    compared, so a passage stating every printed word is never left uncited
    (plan-conformance-reviewer, 23 November 2026). A record wording the stretch
    otherwise (RFP p.3's "20 months" beside the amendment's "24 months") is
    quoted in Appendix A, not cited beside a value it does not state (rule 2).
    With none such, every record of the stretch."""

    def line_value(k: str) -> Any:
        if shown is not None and isinstance(shown.value, dict) and k in shown.value:
            return shown.value[k]
        return entry.value(k)

    stating = [
        r for r in group
        if isinstance(r.value, dict) and any(r.value.get(k) not in (None, "") for k in printed)
        and all(
            same_key(r.value[k]) == same_key(line_value(k))
            for k in printed if r.value.get(k) not in (None, "")
        )
    ]
    return stating or group


def _one_passage(
    fd: FieldDef, entry: MergedEntry, group: list[FieldRecord], keys: list[str],
) -> FieldRecord | None:
    """The record a period's line takes all its words from: of the records
    stating every key in `keys`, the best one (the schedule table first, then
    the one whose quote states more of the keys' values, `quote_states`, then
    the more confident, as `reconcile/entries.py` ranks one key's records) of
    the document the merged value of the first key comes from, or of any
    document where that one states none. None when no record states them all,
    or there are no keys."""
    if not keys:
        return None
    whole = [
        r for r in group
        if isinstance(r.value, dict) and all(r.value.get(k) not in (None, "") for k in keys)
    ]
    if not whole:
        return None
    first = entry.keys.get(keys[0])
    doc = first.shown.provenance.doc_id if first is not None else None
    own = [r for r in whole if r.provenance.doc_id == doc] or whole

    def rank(r: FieldRecord) -> tuple[bool, int, float]:
        preferred, confidence = record_rank(fd, r)
        said = r.value if isinstance(r.value, dict) else {}
        return preferred, sum(quote_states(r, said[k]) for k in keys), confidence

    return max(own, key=rank)


# A line wording's `{heading}`, and what separates it from the rest of the
# line: the heading is printed in the Variable column since 29 October 2026.
_HEADING_IN_LINE = re.compile(r"\{heading\}\s*[:—–-]?\s*")


def _no_heading(wording: str) -> str:
    """A `periods` line wording without its `{heading}`."""
    return _HEADING_IN_LINE.sub("", wording, count=1)


# What a wording filled with no pages leaves behind: "({pages})" emptied.
_EMPTY_BRACKETS = re.compile(r"\s*\(\s*\)")


def _without_pages(text: str) -> str:
    """A wording filled with `{pages}` empty, its empty brackets taken out: the
    pages are printed in the Where cell, never in the Value cell (Angus Gray,
    29 October 2026)."""
    return _EMPTY_BRACKETS.sub("", text).strip()


def _line_row(
    fd: FieldDef,
    heading: str | None,
    text: str,
    status: str,
    pages: str,
    entries: list[ResolvedField],
    scope: str | None = None,
    name_ids: Callable[[str], str] = lambda t: t,
    listing: set[str] | None = None,
) -> Row:
    """One row printed under another (`Row.below`): `heading` in bold in the
    Variable column (none: a further line of the row above), `text` its value,
    its own status and the pages it rests on. Its reasons for review are the
    entries' own, as Flagged for review words them; `listing` is the documents
    listing any part of the variable (`gate.entry_listings`), which an arm's
    row needs for GATE's rule to be replayed (pipeline-rules-reviewer, 23
    November 2026: without it an agreed arm GATE flagged for low confidence was
    printed as holding more than one value)."""
    return Row(
        field_id=fd.id,
        label=fd.label,
        scope=scope,
        budget_driver=False,
        status=status,
        values=[ValueLine(
            items=[text], status=status,
            confidence=min((rf.confidence for rf in entries), default=0.0),
            sources=pages, entries=list(entries),
        )],
        heading=heading,
        reasons=_review_reasons(fd, entries, None, None, name_ids, listing),
    )


def _differ_rows(
    fd: FieldDef, entry: MergedEntry, names: list[str], records: list[FieldRecord],
    key_words: dict[str, str], docs: _Docs, wording: ReportWording,
) -> list[Row]:
    """A row for each value of each key the records give different values for
    (`MergedEntry.differing`), the value in `entries_differ`'s words and its
    pages in the Where cell: each value with its own pages, as a disagreement's
    sides are printed (29 October 2026)."""
    out = []
    for name in names:
        km = entry.keys[name]
        by_value: dict[str, tuple[Any, list[FieldRecord]]] = {}
        for r in records:
            if isinstance(r.value, dict) and name in r.value:
                said = r.value[name]
                by_value.setdefault(same_key(said), (said, []))[1].append(r)
        label = key_words.get(name) or humanize_enum(name)
        for said, rs in by_value.values():
            out.append(_line_row(fd, None, ReportWording.fill(
                wording.entries_differ, label=label[:1].upper() + label[1:],
                values=_key_text(km.key, said, False, wording),
            ), "needs_review", docs.pages([r.provenance for r in rs]), []))
    return out


# --------------------------------------------------------------------------- #
# The Schedule of Events (Prompt C)
# --------------------------------------------------------------------------- #
#
# READ_SCHEDULE counted the table in code; here it is only put into words. The
# one sum is DERIVE's (derive/__init__.py:stage_totals), read back from its rows.
# Nothing here works out a value.


def visit_schedule(state: RunState, registry: Registry) -> VisitSchedule | None:
    """What report.pdf prints of the Schedule of Events, for report.xlsx.
    None when config/fields.yaml has no `schedule_table`."""
    return _visit_schedule(state, registry, _Docs(state))


def _visit_schedule(state: RunState, registry: Registry, docs: _Docs) -> VisitSchedule | None:
    config = registry.schedule_table
    if config is None:
        return None
    w = config.wording
    fill = ReportWording.fill
    tables: list[VisitTable] = []
    pages: list[Provenance] = []
    unreadable: list[str] = []
    not_counted: list[str] = []
    unstaged: list[str] = []
    for s in state.schedules:
        where = docs.pages(_schedule_pages(s))
        if not s.counted:
            # "Appendix 3: Schedule Of Events For Subjects Who ..." is named "Appendix 3".
            not_counted.append(fill(
                w.not_counted, name=s.heading.split(":")[0].strip(), pages=where,
            ))
        elif not s.columns:
            unreadable.append(fill(w.unreadable, pages=where))
        else:
            tables.append(_visit_table(s, config, docs, registry.report_wording))
            pages += _schedule_pages(s)
            unstaged += [
                " ".join(f"{c.period} {c.timing}".split()) for c in s.columns if c.stage is None
            ]
    missing = None
    if not tables:
        missing = unreadable.pop(0) if unreadable else w.none_found
    # Each stage's total only (Angus Gray, 3 December 2026: "Doesn't need to
    # show the maths here. Could the maths be maintained in the appendix, with
    # just the totals counted being tracked here?"). The parts DERIVE added are
    # in the stage total's Appendix A entry, from its `notes`.
    totals = _total_lines(state, registry, short=True)
    if totals and unstaged:
        totals.append(fill(w.no_stage, periods="; ".join(unstaged)))
    return VisitSchedule(
        tables, unreadable + not_counted, missing, pages, totals,
        _total_lines(state, registry, short=True),
    )


def _schedule_pages(s: ScheduleRead) -> list[Provenance]:
    """A schedule's pages as provenance, for _Docs.pages. The kind is not read
    there; the document id names the document."""
    printed = s.printed_pages or [None] * len(s.pages)
    return [
        Provenance(doc_id=s.doc_id, doc_kind="other", page=page, printed_page=label)
        for page, label in zip(s.pages, printed, strict=False)
    ]


def _lower_first(label: str) -> str:
    """A label inside a sentence: "Randomization" reads "randomization". A label
    whose first word is not one capital followed by lower-case letters, such as
    "IV infusion", stays as written."""
    first = label.split(" ", 1)[0]
    return label[:1].lower() + label[1:] if first[1:].islower() else label


def _visit_table(
    s: ScheduleRead, config: ScheduleTable, docs: _Docs, wording: ReportWording,
) -> VisitTable:
    """A row per visit column, in the header's own words. A column of more than
    one visit, or a repeating one, has its count per visit (`wording.each`).
    Under it, when only assessments are counted, the considerations whose marks
    the count leaves out (`assessment: false`), by their labels."""
    w = config.wording
    fill = ReportWording.fill
    # A consideration with `show: false` is not listed in Key considerations
    # (Angus Gray, 29 October 2026); it is still named in `left_out` below.
    labels = {c.id: c.label for c in config.considerations if c.show}
    printed = dict(zip(s.pages, s.printed_pages or [None] * len(s.pages), strict=False))

    def where(pages: list[int]) -> str:
        return docs.pages([
            Provenance(doc_id=s.doc_id, doc_kind="other", page=p, printed_page=printed.get(p))
            for p in pages
        ])

    # Every row gives its pages, those of the table's own included: a value
    # keeps its page in its Where cell (rule 2), though the heading gives the
    # table's pages too (plan-conformance-reviewer, second reading, 23 November
    # 2026, over report-usability-reviewer's ask to print them once).
    sources = docs.pages(_schedule_pages(s))
    rows: list[list[str]] = []
    for c in s.columns:
        timing = c.timing
        pages = list(c.pages or s.pages)
        if not timing and c.timing_footnote and c.timing_footnote_page is not None:
            # The footnote's page goes in the Where column with the table's
            # (plan-conformance-reviewer, 23 November 2026).
            timing = fill(w.footnote, text=c.timing_footnote)
            printed.setdefault(c.timing_footnote_page, c.timing_footnote_printed_page)
            if c.timing_footnote_page not in pages:
                pages.append(c.timing_footnote_page)
        n = c.marks_all if config.count_non_assessments else c.marks_assessments
        rows.append([
            c.period or "—",
            timing or "—",
            str(c.visits) if c.visits is not None else c.visits_says or "—",
            str(n) if c.visits == 1 else fill(w.each, n=n),
            ", ".join(labels[i] for i in c.considerations if i in labels) or "—",
            where(sorted(pages)),
        ])
    left = [] if config.count_non_assessments else [
        _lower_first(c.label) for c in config.considerations if not c.assessment
    ]
    return VisitTable(
        heading=s.heading,
        sources=sources,
        head=[
            w.period, w.timing, w.visits,
            w.every_mark if config.count_non_assessments else w.assessments,
            w.considerations, w.where,
        ],
        rows=rows,
        lines=[fill(w.unplaced, text=t) for t in s.unplaced],
        note=fill(w.left_out, column=w.assessments, items=_join_list(left, wording))
        if left else None,
    )


def _total_lines(state: RunState, registry: Registry, short: bool = False) -> list[str]:
    """A line per stage total DERIVE wrote: the sum beside its parts, or the
    stage's words where it repeats (exception A and decision C of Prompt C).
    DERIVE keeps the parts in `notes`. `short`: the sum without its parts, as
    Flagged for review prints it."""
    config = registry.schedule_table
    target = next((f for f in registry.fields if f.from_schedule == "stage_totals"), None)
    if config is None or target is None:
        return []
    w = config.wording
    fill = ReportWording.fill
    lines: list[str] = []
    for rf in state.resolved:
        if rf.field_id != target.id or not rf.derived_from:
            continue
        stage = rf.scope or ""
        if rf.value is None:
            lines.append(fill(w.says_line, stage=stage, says=rf.notes or "—"))
            continue
        total = format_value(rf.value, target)[0]
        if rf.notes and rf.notes != str(rf.value) and not short:
            lines.append(fill(w.total_line, stage=stage, total=total, parts=rf.notes))
        else:
            lines.append(fill(w.total_one, stage=stage, total=total))
    return lines


def _show_schedule(
    schedule: VisitSchedule,
    registry: Registry,
    shown_as: dict[str, Row],
    rows_by_field: dict[str, list[Row]],
    by_field: dict[str, list[ResolvedField]],
    docs: _Docs,
    resolved: list[ResolvedField] | None = None,
) -> None:
    """The counted table in the row of the variable marked `from_schedule:
    table`, and the stage totals in the row marked `from_schedule:
    stage_totals`. With no table counted, the first says so above its usual
    text and the second is left as it was."""
    config = registry.schedule_table
    assert config is not None  # _visit_schedule returns None without it
    w, wording = config.wording, registry.report_wording
    table_fd = next((f for f in registry.fields if f.from_schedule == "table"), None)
    totals_fd = next((f for f in registry.fields if f.from_schedule == "stage_totals"), None)
    headings = "; ".join(t.heading for t in schedule.tables)
    sources = docs.pages(schedule.pages)

    if table_fd is not None and schedule.tables:
        # No members: the variable's extracted entries are kept in
        # extraction.json only (report_entries), so this row stands alone.
        row = _display_row(
            table_fd, [], ReportWording.fill(w.shown_below, heading=headings), sources, [],
            [ReportWording.fill(wording.counted_note, heading=headings)],
        )
        _counted_by_tool(row, wording)
        row.visit_tables = schedule.tables
        row.visit_lines = schedule.lines
        row.review_text = ReportWording.fill(w.flagged_table, heading=headings)
        shown_as[table_fd.id] = row
    elif table_fd is not None:
        # A variable with no row at all is printed by the when_not_found loop or
        # not at all, and has no text for the line to go above.
        own = shown_as.get(table_fd.id) or next(iter(rows_by_field.get(table_fd.id, [])), None)
        if own is None:
            pass
        elif own.below:
            # A row whose stretches are rows of their own has no value of its
            # own to go above: the line is a grey note in its Where cell.
            own.where_notes[:0] = [schedule.missing or w.none_found]
            own.where_notes += schedule.lines
        else:
            own.block_lines[:0] = [BlockText(schedule.missing or w.none_found)]
            own.block_lines += [BlockText(t) for t in schedule.lines]

    if totals_fd is None or not schedule.tables or not schedule.totals:
        return
    members = [r for r in rows_by_field.get(totals_fd.id, []) if r.values[0].entries]
    for m in members:
        if all(rf.derived_from for v in m.values for rf in v.entries):
            m.no_figure = True
    lines = [BlockText(t) for t in schedule.totals]
    entries = by_field.get(totals_fd.id, [])
    note = totals_fd.when_not_found
    # What the documents say beside the count: why they give no total, as a
    # `when_not_found` row quotes it, and any total a document states itself.
    # Each is a row of its own under the counted one, with its own status and
    # its pages in the Where cell (Angus Gray, 29 October 2026).
    below: list[Row] = []
    for rf in entries:
        if rf.derived_from:
            continue
        if note is not None and rf.quote and scope_has_phrase(rf.scope, note.because_scopes):
            text = _without_pages(ReportWording.fill(
                note.because_line, quote=" ".join(rf.quote.split()), pages="",
            ))
            below.append(_line_row(totals_fd, None, text, rf.status, docs.pages(rf.sources),
                                   [rf]))
        elif rf.value is not None and rf.status not in ("not_found", "not_applicable"):
            value = "; ".join(_items(rf, totals_fd, wording))
            if rf.scope:
                value = f"{_capital(_scope_words(docs.name_ids(rf.scope), wording), wording)}: " + (
                    value
                )
            text = _without_pages(ReportWording.fill(w.stated, value=value, pages=""))
            below.append(_line_row(
                totals_fd, None, text, rf.status, docs.pages(_stating(rf, totals_fd)), [rf],
            ))
    notes = [ReportWording.fill(wording.counted_note, heading=headings)]
    if table_fd is not None:
        # The table's own variable is kept out of the printed entries once the
        # table is counted (report_entries), so its passages come from the run.
        notes += _off_site_notes(
            [rf for rf in (resolved or []) if rf.field_id == table_fd.id], config, docs,
        )
    row = _display_row(
        totals_fd, members, ReportWording.fill(w.totals_head, heading=headings), sources,
        lines, notes,
    )
    row.below = below
    _counted_by_tool(row, wording)
    row.review_text = "; ".join(schedule.flagged)
    shown_as[totals_fd.id] = row


def _off_site_notes(
    entries: list[ResolvedField], config: ScheduleTable, docs: _Docs,
) -> list[str]:
    """A note per passage of the schedule's own variable that says some visits
    need not be at the study site, quoted with its page, so a total of visits
    is never read as a count of site visits (audit of 4 December 2026). Only a
    passage's own words are matched, never a model's summary of them."""
    phrases = [" ".join(p.lower().split()) for p in config.off_site_phrases]
    if not phrases or not config.wording.off_site:
        return []
    notes: list[str] = []
    seen: set[str] = set()
    for rf in entries:
        # Each passage's own page: a statement carries the page its quote is on.
        for st in rf.statements:
            quote = " ".join((st.quote or "").split())
            if not quote or quote in seen or not any(p in quote.lower() for p in phrases):
                continue
            seen.add(quote)
            pages = docs.pages([st.provenance])
            notes.append(ReportWording.fill(config.wording.off_site, quote=quote, pages=pages))
    return notes


def _counted_by_tool(row: Row, wording: ReportWording) -> None:
    """A row the tool counted reads "Worked out by the tool — confirm" and is
    for review, whatever the extracted rows behind it say; it has no figure.
    Flagged for review lists it once, as itself, for that reason."""
    row.derived_status = wording.derived_status
    row.status = "needs_review"
    row.values[0].status = "needs_review"
    row.no_figure = True
    row.review_as_one = True
    row.counted = True
    # A member's own reason too: a total a document states, at low confidence.
    row.reasons = list(dict.fromkeys(
        [REASON_DERIVED, *(reason for m in row.members for reason in m.reasons)]
    ))


# The verdicts on which ADJUDICATE writes ONE row for a whole disagreement:
# adjudicate/_handle_reconcilable and _handle_conflict give that row the chosen
# value and quote, but `sources` naming every record's page, whichever value the
# record held. A "not_a_conflict" verdict mostly gets one row per record instead,
# each citing only its own page, so its rows need none of what follows. Since
# Prompt B item 2 a "not_a_conflict" on a one-choice field whose records share a
# scope is written as one row too, and says so by naming a record in
# `winning_record_index`; that row is treated as these are.
_ONE_ROW_VERDICTS = ("conflict", "reconcilable")


def _is_one_row(c: Contradiction) -> bool:
    return c.verdict in _ONE_ROW_VERDICTS or (
        c.verdict == "not_a_conflict" and c.winning_record_index is not None
    )


def _own_disagreement(rf: ResolvedField) -> Contradiction | None:
    """The disagreement this entry's value was chosen from, when ADJUDICATE wrote
    it as one row. Not a disagreement borrowed through `follows_conflict_of`
    (interim.timing carries interim.count's): those records are about another
    variable, so they say nothing about which pages state this one's value."""
    c = rf.contradiction
    if c is None or c.field_id != rf.field_id or not _is_one_row(c):
        return None
    return c


def _record_items(record: FieldRecord, fd: FieldDef | None) -> list[str]:
    return format_value(record.value if record.value is not None else record.raw_value, fd)


def _stating(rf: ResolvedField, fd: FieldDef | None) -> list[Provenance]:
    """The pages that state this entry's value — the only pages printed beside it.

    Fix 2 of the 2026-10-09 brief. Run r-20261009-225414 printed "0" for the
    number of interim analyses beside "Amendment p.98; RFP p.4", and RFP p.4
    says 1: the row cited every record of the disagreement, because that is
    what ADJUDICATE puts in `sources` (see _ONE_ROW_VERDICTS). Here only the
    pages of records whose value reads the same as the entry's (`_value_key`)
    are kept. A row where no value won (value None, printed "—") keeps none,
    since no page says "—". The other side's page is not lost: every record has its own line in
    Appendix A (_evidence), and a conflict's positions are in the Disagreements
    table.
    """
    records = _stating_records(rf, fd)
    if records is None:
        return list(rf.sources)
    pages = {(r.provenance.doc_id, r.provenance.page) for r in records}
    return [p for p in rf.sources if (p.doc_id, p.page) in pages]


def _stating_records(rf: ResolvedField, fd: FieldDef | None) -> list[FieldRecord] | None:
    """The records of the entry's own disagreement that state its value, on the
    pages it cites: on topic, and reading as the entry's value does
    (`_value_key`). None where the entry has no disagreement of its own
    (`_own_disagreement`); none where no value was chosen."""
    c = _own_disagreement(rf)
    if c is None:
        return None
    if rf.value is None:
        return []
    want = _value_key(format_value(rf.value, fd))
    off = set(c.off_topic_record_indexes)
    cited = {(p.doc_id, p.page) for p in rf.sources}
    return [
        r for i, r in enumerate(c.records, start=1)
        if i not in off and _value_key(_record_items(r, fd)) == want
        and (r.provenance.doc_id, r.provenance.page) in cited
    ]


def _fold_rewordings(fd: FieldDef, row: Row) -> Row:
    """Print one wording of a free-text answer; move the rest to Appendix B.

    Only when every one of these holds:
    - the adjudicator checked the wordings and said they do not disagree;
    - the field is free text, where rewordings are long (five paraphrases of
      the study population took most of a page in run r-20260901-172918);
    - the field is not a budget driver.
    The last is the guard against the adjudicator being wrong. A budget driver
    always shows every value, so a model's "not a conflict" can never hide a
    number the budget depends on. Enum and number fields are short enough that
    folding them would save nothing, so they always show every value too.
    """
    if (
        row.verdict != "not_a_conflict"
        or fd.type != "text"
        or fd.budget_driver
        or len(row.values) < 2
    ):
        return row
    # Every wording tied for the most entries is shown: picking one of a tie
    # would be the order the records came in deciding what the reader sees
    # (fix 5 of the 2026-10-12 brief).
    most = max(len(v.entries) for v in row.values)
    row.folded = [v for v in row.values if len(v.entries) < most]
    row.values = [v for v in row.values if len(v.entries) == most]
    return row


# Why a value is flagged for review, in the words the report prints. These are
# a replay of the five rules in rfp_intake/gate/__init__.py: GATE decides the
# status and stores only the word "needs_review", so the reason has to be worked
# out again here from the same inputs GATE used. The customer's complaint was
# that the old report listed flagged variable names with no reason at all.
#
# Each one is a short phrase, not a sentence, because the same reason lands on
# many rows — six "Timeline components" rows in r-20260923-131601 share one of
# them. A 27-word sentence repeated six times in one column is the repetition the
# same customer asked us to cut. What each phrase means is spelled out once, in
# the lead paragraph of pdf_renderer._flagged, and the phrases below are the
# keys that paragraph explains: changing one means changing that paragraph too.
REASON_DERIVED = (
    "Worked out by the tool from what the documents give; no document states it as such."
)
REASON_DISAGREE = "The documents disagree"  # "— see Disagreement 3." is appended
# "The passages differ", not "the documents answer differently": the same row
# can also carry NOTE_RECONCILABLE ("checked, the same answer"), and the two
# must not contradict each other (run r-20261123-oct29-run4, "Schedule of
# activities present"). Where it is printed, that grey note is left out, so the
# row gives one reason in one line (Angus Gray, 29 October 2026: Confirmed, or a
# one-line reason on the row). "The tool's check", not "the reviewer": a reader
# took the reviewer for a person (report-usability-reviewer, 23 November 2026).
REASON_DISMISSED_DISAGREEMENT = (
    "Budget driver; the passages differ, but the tool's check found no contradiction "
    "— see Appendix B."
)
REASON_MANY_VALUES = "Budget driver holding more than one value."
# Not "Confidence below 80%" since 29 October 2026: the report prints no
# confidence figure (Angus Gray: "it doesn't add much").
REASON_LOW_CONFIDENCE = "The document does not state it clearly — read the passage in Appendix A."
REASON_IN_SCHEDULE = "Some entries in the schedule need review."
# Must be unreachable on a real run. Printed rather than guessed at if some
# future change to GATE flags a value by a rule this function does not know:
# a report that cannot explain a flag says so instead of inventing a reason.
# No test asserts it is unreachable yet — that assertion is still to be written
# (see tests/render/test_report_model.py::assert_nothing_lost), so today the
# only evidence is that it appears in none of the runs under runs/.
REASON_UNEXPLAINED = (
    "Flagged by the review checks; the reason is recorded in extraction.json."
)


def _review_reasons(
    fd: FieldDef,
    entries: list[ResolvedField],
    decision_no: int | None,
    follows_label: str | None = None,
    name_ids: Callable[[str], str] = lambda text: text,
    listing: set[str] | None = None,
) -> list[str]:
    """Why each flagged entry in this row is flagged, de-duplicated, in GATE's order.

    One entry can only be flagged by one rule, because _gate_field returns at the
    first rule that matches — so the branches below are checked in that same order
    and the first match wins. A row holding several entries can carry several
    reasons, which is why the result is a list.

    RECONCILE's `review_note` is the exception: it is printed whenever it is
    there, after the rule that flagged the entry, because it says something no
    rule's wording does (which document lists an arm the others do not). Its
    document ids are swapped for the report's names by `name_ids`.

    Where GATE skips a rule (the documents state the row's value; the entries or
    periods agree), the same predicates GATE calls decide it here
    (`documents_state_it`, `rival_values`, given GATE's `listing`), so the
    reason never names a rule that did not fire (pipeline-rules-reviewer,
    23 November 2026).
    """
    out: list[str] = []
    for rf in entries:
        if rf.status != "needs_review":
            continue
        if rf.derived_from:
            reason = REASON_DERIVED
        elif (
            rf.contradiction is not None
            and rf.contradiction.verdict not in DISMISSED_VERDICTS
        ):
            reason = REASON_DISAGREE + (
                f" on {follows_label}" if follows_label else ""
            ) + (
                f" — see Disagreement {decision_no}." if decision_no is not None else "."
            )
        elif (
            rf.contradiction is not None and fd.budget_driver
            and not documents_state_it(rf, rf.contradiction)
        ):
            reason = REASON_DISMISSED_DISAGREEMENT
        elif rival_values(
            rf, is_budget_driver=fd.budget_driver,
            one_answer=fd if fd.one_answer_when_documents_agree else None,
            listing=listing, field_def=fd,
        ):
            reason = REASON_MANY_VALUES
        elif rf.review_note:
            reason = None
        elif rf.confidence < CONFIDENCE_CONFIRMED:
            reason = REASON_LOW_CONFIDENCE
        else:
            reason = REASON_UNEXPLAINED
        for text in (reason, name_ids(rf.review_note) if rf.review_note else None):
            if text is not None and text not in out:
                out.append(text)
    return out


def _pointer_row(fd: FieldDef, rows: list[Row]) -> Row:
    review = sum(1 for r in rows if r.status == "needs_review")
    note = f"{len(rows)} entries — see Schedules"
    if review:
        note += f" ({review} to review)"
    return Row(
        field_id=fd.id, label=fd.label, scope=None, budget_driver=fd.budget_driver,
        status=min((r.status for r in rows), key=lambda s: _STATUS_RANK.get(s, 0)),
        values=[ValueLine(items=[note], status="confirmed", confidence=1.0, sources="")],
        reasons=[REASON_IN_SCHEDULE] if review else [],
        is_pointer=True,
    )


def _label(field_by_id: dict[str, FieldDef], field_id: str) -> str:
    fd = field_by_id.get(field_id)
    return fd.label if fd else field_id


def _decisions(
    state: RunState, field_by_id: dict[str, FieldDef], docs: _Docs, wording: ReportWording,
) -> list[Decision]:
    out: list[Decision] = []
    for c in state.contradictions:
        if c.verdict not in NEEDS_DECISION:
            continue
        fd = field_by_id.get(c.field_id)
        out.append(Decision(
            no=len(out) + 1,
            field_id=c.field_id,
            label=_label(field_by_id, c.field_id),
            # A whole-study scope ("total", "study") is not printed, as Appendix A
            # and the Variable cell leave it out (report-usability-reviewer, on
            # run r-20261123-oct29-run6: "Number of interim analyses (Total)").
            scope=_capital(_scope_words(docs.name_ids(c.records[0].scope), wording), wording)
            if c.records and c.records[0].scope and not _whole_study(c.records[0].scope)
            else None,
            verdict=c.verdict,
            # A budget driver's disagreement is high, as ADJUDICATE now stores
            # it (config/precedence.yaml `severity`); a run made before that
            # holds the model's own rating (run r-20261123-oct29-run6: "medium").
            severity=fd.severity(c.severity) if fd is not None else c.severity,
            positions=_positions(c, fd, docs),
            provisional=_provisional(c, fd, docs, wording),
            explanation=_model_text(c.explanation, c, fd, docs)
            if c.explanation else None,
            signature=_signature(c),
        ))
    # High severity first. Since 2026-10-07 only "conflict" reaches this list, so
    # the first sort key no longer separates two verdicts; it is kept so the order
    # does not change if another verdict is ever added to NEEDS_DECISION.
    sev = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda d: (d.verdict != "conflict", sev.get(d.severity or "", 3)))
    for i, d in enumerate(out, 1):
        d.no = i
    return out


def _signature(c: Contradiction) -> tuple[object, ...]:
    """Identifies one disagreement. ResolvedField.contradiction is a copy of the
    entry in state.contradictions, so identity comparison would not find it."""
    return (c.field_id, c.verdict, tuple(
        (r.provenance.doc_id, r.provenance.page, r.raw_value) for r in c.records
    ))


def _positions(c: Contradiction, fd: FieldDef | None, docs: _Docs) -> list[Position]:
    grouped: dict[str, tuple[str, list[Provenance]]] = {}
    for r in c.records:
        items = format_value(r.value if r.value is not None else r.raw_value, fd)
        text = "; ".join(items)
        key = _value_key(items)
        if key not in grouped:
            grouped[key] = (text, [])
        grouped[key][1].append(r.provenance)
    return [Position(text=text, sources=docs.pages(provs)) for text, provs in grouped.values()]


def _provisional(
    c: Contradiction, fd: FieldDef | None, docs: _Docs, wording: ReportWording,
) -> str | None:
    """The value precedence chose and the rule that chose it, in the words the
    variable's own row uses (`precedence_why`), so the Disagreements table and
    the row never give two reasons for one choice (report-usability-reviewer,
    23 November 2026)."""
    if c.resolved_value is None:
        return None
    text = "; ".join(format_value(c.resolved_value, fd))
    doc = _doc_word(docs.code(c.winning_doc_id)) if c.winning_doc_id else "first-ranked document"
    why = wording.precedence_why.get(c.precedence_rule or "", wording.precedence_why["default"])
    return f"{text} ({ReportWording.fill(why, doc=doc)})"


def _dismissed(
    state: RunState, field_by_id: dict[str, FieldDef], docs: _Docs, wording: ReportWording,
) -> list[Dismissed]:
    """Appendix B's dismissed list: every adjudicated verdict except "conflict".

    That is every verdict in `gate.DISMISSED_VERDICTS` today, because
    `Contradiction.verdict` allows only "conflict", "reconcilable",
    "not_a_conflict" and None. The loop below is written as the complement of
    `NEEDS_DECISION` rather than as a test against `DISMISSED_VERDICTS`, so a
    fourth verdict added to that Literal and to neither tuple would be printed
    here as checked and dismissed while GATE flagged its field for review.
    Reported to Oliver on 2026-10-08 and deliberately not changed: the two are
    equivalent today, and which verdicts reach this appendix is change 1's
    subject, not something to alter unasked.

    Since 2026-10-07 the list includes "reconcilable", which used to be in the
    Disagreements table. The values are still printed, and still with the pages
    they came from, so moving a reconcilable verdict out of the main table does
    not take a wording out of the report — it only stops the report asking for a
    decision the reviewer already made.

    The reviewer's explanation comes with them, added 2026-10-08. Without it the
    nine variables change 1 moved here read as two bare numbers: the report
    usability review of run r-20261008-review2-run3 found
    `Total number of patients / subjects` showing "260 / 236" with nothing to say
    that 236 is the power calculation's minimum and 260 the enrolment the budget
    is built on. ADJUDICATE wrote that sentence; it was being thrown away.
    """
    out = []
    for c in state.contradictions:
        if c.verdict is None or c.verdict in NEEDS_DECISION:
            continue
        fd = field_by_id.get(c.field_id)
        out.append(Dismissed(
            field_id=c.field_id,
            label=_label(field_by_id, c.field_id),
            # A whole-study scope ("total", "study") is not printed, as Appendix A
            # and the Variable cell leave it out (report-usability-reviewer, on
            # run r-20261123-oct29-run6: "Number of interim analyses (Total)").
            scope=_capital(_scope_words(docs.name_ids(c.records[0].scope), wording), wording)
            if c.records and c.records[0].scope and not _whole_study(c.records[0].scope)
            else None,
            values=_positions(c, fd, docs),
            # Through `name_ids`, like the Disagreements explanations in
            # `_decisions`: ADJUDICATE's prompt prints `doc_id=` for every
            # candidate and asks it to name the document, so its sentences carry
            # internal ids such as `doc-2ea4cd79` routinely. On the first render
            # of this line, Appendix B of r-20261008-review2-run3 showed four
            # of them where the Disagreements table shows "Amendment" and "RFP".
            explanation=_model_text(c.explanation, c, fd, docs)
            if c.explanation else "",
        ))
    return out


def _model_text(text: str, c: Contradiction, fd: FieldDef | None, docs: _Docs) -> str:
    """ADJUDICATE's explanation in the report's words: document names for ids
    (`_Docs.name_ids`), the report's words for code words (`_name_values`),
    each numbered passage with its page (`_name_records`), and a setting
    written as code read as words (`_name_settings`)."""
    return _name_settings(_name_records(_name_values(docs.name_ids(text), fd), c, docs))


# A setting the adjudicating model wrote as code, from the field definition it
# was shown: `scope="statistical minimum"`.
_SETTING = re.compile(r'\b([a-z][a-z_]*)\s*=\s*"([^"]*)"')


def _name_settings(text: str) -> str:
    """`scope="total"` reads `the scope "total"`: run r-20261123-oct29-run6's
    Appendix B printed `scope="statistical minimum" rather than scope="total"`
    (run-comparison-reviewer, 23 November 2026)."""
    return _SETTING.sub(lambda m: f'the {m.group(1).replace("_", " ")} "{m.group(2)}"', text)


def _name_values(text: str, fd: FieldDef | None) -> str:
    """Swap the variable's code words in model-written text for the words the
    report prints for them, in quotation marks: ADJUDICATE read records holding
    `not_matching_stated` and `yes_body`, and Appendix B of run
    r-20261123-oct29-run4 printed both, and "supports value 'true'". A code
    word with an underscore is swapped wherever it stands; any other only in
    quotation marks, so a plain "yes" or "no" in a sentence is left alone."""
    if fd is None:
        return text
    for token in sorted(fd.values or [], key=len, reverse=True):
        words = format_value(token, fd)[0]
        # Words after the code word that its printed words already end with are
        # dropped: "matching_stated as supplied" read '"Yes, matching as
        # supplied" as supplied' in run r-20261123-oct29-run6's Appendix B
        # (plan-conformance-reviewer, 23 November 2026). Two words at least, so
        # one common word is never taken.
        tail = re.findall(r"[^\W_]+", words)
        repeats = "|".join(
            r"\s+".join(map(re.escape, tail[-k:])) for k in range(len(tail) - 1, 1, -1)
        )
        again = rf"(?i:\s+(?:{repeats})\b)?" if repeats else ""
        if "_" in token:
            pattern = rf"[\"']?\b{re.escape(token)}\b[\"']?{again}"
        else:
            pattern = rf"([\"']){re.escape(token)}\1{again}"
        text = re.sub(pattern, f'"{words}"', text)
    return text


# ADJUDICATE's numbers for the passages it was shown, in the order of the
# disagreement's records: "Record 3", "Records 1 and 2", "records 2/3", and a
# range, "Records 1–3" or "Records 1 to 3", whose two ends are named. A dash is
# a range only with no space around it, and only after the plural: "Record 2 -
# 1 interim analysis" and "Records 2 and 3 – 1 visit per site" give a value
# after the dash (pipeline-rules-reviewer, third reading, 23 November 2026).
_RECORD_NUMBERS = re.compile(
    r"\b(Records)\s+(\d+(?:(?:\s*(?:,|/|&|and|or|to)\s*|[-\u2013])\d+)*)\b"
    r"|\b(Record)\s+(\d+(?:\s*(?:,|/|&|and|or)\s*\d+)*)\b",
    re.IGNORECASE,
)
# A range inside those numbers: "3-5", "3–5" or "3 to 5".
_RECORD_RANGE = re.compile(r"(\d+)(?:[-\u2013]|\s+to\s+)(\d+)", re.IGNORECASE)


def _name_records(text: str, c: Contradiction, docs: _Docs) -> str:
    """Give each passage ADJUDICATE names by number its document and page, as
    Appendix B lists them: "Record 3" reads "Record 3 (RFP p.3)". Run
    r-20261123-oct29-run4's Appendix B said "Record 1" throughout, and the
    reader is never shown the numbers (report-usability-reviewer, 23 November
    2026). A number already followed by a bracket, where the model named the
    page itself, is left alone, as is a number with no such passage."""
    def page(n: int) -> str | None:
        if not 1 <= n <= len(c.records):
            return None
        # As every other page reference in the report: "Amendment p.111
        # (printed p.109)" (docs/ARCHITECTURE.md §3, printed_page).
        return docs.pages([c.records[n - 1].provenance])

    def one(d: re.Match[str]) -> str:
        ref = page(int(d.group(0)))
        return f"{d.group(0)} ({ref})" if ref else d.group(0)

    def span(r: re.Match[str]) -> str:
        # "records 3-5" reads "records 3 to 5 (Amendment p.26, 111)": every
        # passage of the range, once, after it. Run r-20261123-oct29-run6
        # printed "records 3 (Amendment p.26)-5 (Amendment p.111)", which hid
        # record 4 (plan-conformance-reviewer, 23 November 2026).
        a, b = int(r.group(1)), int(r.group(2))
        if not 1 <= a < b <= len(c.records):
            return re.sub(r"\d+", one, r.group(0))
        return f"{a} to {b} ({docs.pages([c.records[n - 1].provenance for n in range(a, b + 1)])})"

    def numbered(m: re.Match[str]) -> str:
        if m.string[m.end():].lstrip().startswith("("):
            return m.group(0)
        word, numbers = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        out, pos = [], 0
        for r in _RECORD_RANGE.finditer(numbers):
            out += [re.sub(r"\d+", one, numbers[pos:r.start()]), span(r)]
            pos = r.end()
        out.append(re.sub(r"\d+", one, numbers[pos:]))
        return f"{word} " + "".join(out)

    return _RECORD_NUMBERS.sub(numbered, text)


def _evidence(
    state: RunState,
    field_by_id: dict[str, FieldDef],
    docs: _Docs,
    decision_no: dict[tuple[object, ...], int],
    wording: ReportWording,
) -> list[Evidence]:
    """Every entry's quote, once. Registry order, so it reads like the main table.

    An entry chosen from a disagreement (_own_disagreement) is listed as its
    records instead, each with its own value, page and quote. Before fix 2 of
    the 2026-10-09 brief only the chosen value's quote was here, beside every
    record's page, so in run r-20261009-225414 the RFP's "1" interim analysis
    had no quote anywhere in the appendix and its page sat beside the
    amendment's "0". The entry itself is then listed only if no record already
    shows its value and quote. Every run since commit bf038be (2026-10-03) has
    one that does. In three earlier runs a conflict's value and quote came from
    different records of one document (CLAUDE.md open item 7), and there the
    entry is listed as well.

    Each passage behind a numbered Disagreement carries a marker saying which
    side the report used (CLAUDE.md open item 3, 2026-10-12); see `_marker`.
    A "reconcilable" disagreement has no number, so its passages carry none.
    """
    order = {f.id: i for i, f in enumerate(field_by_id.values())}
    seen: dict[tuple[str, str | None, str, str, str], Evidence] = {}
    out = []

    def add(e: Evidence) -> None:
        # The pages are in the key so that two records with one wording on
        # different pages are both listed. Two that are the same line keep the
        # lower confidence, the rule the main table follows (_rows_for).
        key = (e.field_id, normalize_scope(e.scope), e.value.casefold(),
               (e.quote or "").strip(), e.sources)
        if key in seen:
            seen[key].confidence = min(seen[key].confidence, e.confidence)
        else:
            seen[key] = e
            out.append(e)

    for rf in sorted(state.resolved, key=lambda r: order.get(r.field_id, len(order))):
        fd = field_by_id.get(rf.field_id)
        label = _label(field_by_id, rf.field_id)
        items = _items(rf, fd, wording)
        # A stage total DERIVE gave no sum, where the stage repeats until the
        # study ends, reads as the stage's own words, which DERIVE keeps in
        # `notes`, as Flagged for review prints it (_total_lines), not as "—"
        # (Oliver, 2026-10-19).
        says = bool(
            fd is not None and fd.from_schedule == "stage_totals" and rf.derived_from
            and rf.value is None and rf.notes
        )
        if says:
            items = [rf.notes or ""]
        value = "; ".join(items)
        c = _own_disagreement(rf)
        marker = _marker(c, fd, decision_no, wording)
        shown: set[tuple[str, str]] = set()
        # Records ADJUDICATE said are not about this variable: no row, but a
        # line here each, marked, for whichever verdict (fix 5 of the
        # 2026-10-12 brief). A `not_a_conflict` row written one per record has no
        # own disagreement, so these are read from the row's contradiction itself.
        about = rf.contradiction if (
            rf.contradiction is not None and rf.contradiction.field_id == rf.field_id
        ) else None
        off_topic = [
            r for i, r in enumerate(about.records, start=1)
            if i in set(about.off_topic_record_indexes)
        ] if about is not None else []
        for r in off_topic:
            said = "; ".join(_record_items(r, fd))
            shown.add((said.casefold(), r.quote.strip()))
            add(Evidence(
                field_id=rf.field_id,
                label=label,
                scope=_evidence_scope(r.scope, docs, wording),
                value=said,
                sources=docs.pages([r.provenance]),
                confidence=r.confidence,
                quote=r.quote,
                derived_from=[],
                notes=None,
                marker=wording.off_topic,
            ))
        for r in c.records if c is not None else []:
            if any(r is o for o in off_topic):
                continue
            said = "; ".join(_record_items(r, fd))
            shown.add((said.casefold(), r.quote.strip()))
            add(Evidence(
                field_id=rf.field_id,
                label=label,
                scope=_evidence_scope(rf.scope, docs, wording),
                value=said,
                sources=docs.pages([r.provenance]),
                confidence=r.confidence,
                quote=r.quote,
                derived_from=[],
                # ADJUDICATE's explanation, which is all `notes` holds on these
                # rows, is printed in Appendix B; see the comment below.
                notes=None,
                marker=marker(r),
            ))
        notes = rf.notes if (rf.derived_from or rf.contradiction is None) and not says else None
        # Each document's own statement of an entry, with its own page and quote:
        # the row's `quote` is only the most confident one, and the entries and
        # periods rows say the other wordings are quoted here (pipeline-rules-
        # reviewer, 2026-10-12). A disagreement's records are listed above.
        # The row itself is not listed after them: its value is every
        # statement's joined into one line, which ran over pages 10-11 and 14 of
        # report-oct-13-v2.pdf (Prompt B item 8(d)).
        statements = rf.statements if c is None else []
        for r in statements:
            said = "; ".join(_record_items(r, fd))
            add(Evidence(
                field_id=rf.field_id,
                label=label,
                scope=_evidence_scope(rf.scope, docs, wording),
                value=said,
                sources=docs.pages([r.provenance]),
                confidence=r.confidence,
                quote=r.quote,
                derived_from=[],
                notes=None,
                marker=marker(None),
            ))
        if statements:
            # The row's own quote and note, where no statement already carries them.
            quote = None if rf.quote is None or rf.quote.strip() in {
                r.quote.strip() for r in statements
            } else rf.quote
            if quote or notes or rf.derived_from:
                add(Evidence(
                    field_id=rf.field_id,
                    label=label,
                    scope=_evidence_scope(rf.scope, docs, wording),
                    value="",
                    sources=docs.pages(_stating(rf, fd)),
                    confidence=rf.confidence,
                    quote=quote,
                    quote_from=docs.quote_page(quote, _stating(rf, fd)),
                    derived_from=[_label(field_by_id, d) for d in rf.derived_from],
                    notes=notes,
                    marker=marker(None),
                ))
            continue
        # Each page's own quote, where RECONCILE folded several records into
        # this row: the row's quote is only the most confident one (fix 11 of
        # the 2026-10-12 brief). Appendix A used to print that one quote beside
        # every page, so RFP p.1, which says no route, read as saying "IV".
        # An `object[]` row's statements, listed above, already do this.
        own_quotes = (
            c is None and not rf.statements and len(rf.source_quotes) == len(rf.sources)
        )
        if own_quotes and len(items) > 1:
            # A list: printed once, then each page's passage under it, with no
            # value of its own. Printing the whole list beside every passage
            # repeated visits.intensity_evidence 36 times in
            # report-oct-13-v2.pdf (Prompt B item 8(d)).
            add(Evidence(
                field_id=rf.field_id,
                label=label,
                scope=_evidence_scope(rf.scope, docs, wording),
                value=value,
                sources=docs.pages(rf.sources),
                confidence=rf.confidence,
                quote=None,
                derived_from=[_label(field_by_id, d) for d in rf.derived_from],
                notes=notes,
                marker=marker(None),
            ))
            for source, quote in zip(rf.sources, rf.source_quotes, strict=True):
                add(Evidence(
                    field_id=rf.field_id,
                    label=label,
                    scope=_evidence_scope(rf.scope, docs, wording),
                    value="",
                    sources=docs.pages([source]),
                    confidence=rf.confidence,
                    quote=quote,
                    derived_from=[],
                    notes=None,
                    marker=marker(None),
                ))
            continue
        if own_quotes:
            for source, quote in zip(rf.sources, rf.source_quotes, strict=True):
                if quote.strip() == (rf.quote or "").strip():
                    continue
                add(Evidence(
                    field_id=rf.field_id,
                    label=label,
                    scope=_evidence_scope(rf.scope, docs, wording),
                    value=value,
                    sources=docs.pages([source]),
                    confidence=rf.confidence,
                    quote=quote,
                    derived_from=[],
                    notes=None,
                    marker=marker(None),
                ))
        if not rf.quote and not rf.derived_from:
            continue
        if (value.casefold(), (rf.quote or "").strip()) in shown:
            continue
        # With each page's own quote listed above, only the pages whose own
        # quote this is are printed beside it.
        cited = [
            p for p, q in zip(rf.sources, rf.source_quotes, strict=True)
            if q.strip() == (rf.quote or "").strip()
        ] if own_quotes else _stating(rf, fd)
        add(Evidence(
            field_id=rf.field_id,
            label=label,
            scope=_evidence_scope(rf.scope, docs, wording),
            value=value,
            sources=docs.pages(cited),
            confidence=rf.confidence,
            quote=rf.quote,
            quote_from=docs.quote_page(rf.quote, cited),
            # By label: Appendix A is read by the same people as the tables above.
            derived_from=[_label(field_by_id, d) for d in rf.derived_from],
            # A note is printed for a value the pipeline worked out — a derived
            # field, or one a rule in config/fields.yaml decided (see
            # reconcile/rules.py), where the note is the only thing that explains
            # why the quote beside it answers this variable. ADJUDICATE's
            # explanation is also kept in `notes`, and is not printed here: it is
            # printed in full in Appendix B, under the disagreement it belongs to.
            #
            # `rf.contradiction is None` reads broader than those two sources,
            # and the plan-conformance reviewer read it that way on 2026-10-08:
            # `config/fields.yaml` asks the extraction model for `notes` on some
            # fields, `interim.count` among them. Those notes never arrive here.
            # DERIVE, ADJUDICATE and reconcile/rules.py are the only three
            # writers of `ResolvedField.notes`; the model's note is written to
            # `FieldRecord.notes`, and nothing in RECONCILE copies it across —
            # the four `ResolvedField` calls in reconcile/__init__.py pass no
            # `notes` at all, and the fifth, reconcile/rules.py:102, passes the
            # rule's own `because` sentence. Pinned by
            # tests/reconcile/test_reconcile.py::TestARecordsOwnNoteStaysOnTheRecord,
            # which covers the three of those five that have a record to copy a
            # note from, so if that ever changes a test says so rather than a
            # report.
            notes=notes,
            # The row's own value, so the side the report used.
            marker=marker(None),
        ))
    return out


def _marker(
    c: Contradiction | None,
    fd: FieldDef | None,
    decision_no: dict[tuple[object, ...], int],
    wording: ReportWording,
) -> Callable[[FieldRecord | None], str | None]:
    """The Appendix A marker for each passage of one row's own disagreement.

    Only a disagreement with a number in the Disagreements table gets markers.
    Where precedence chose no value, every passage says so. Where it chose one,
    "shown" goes on the record precedence chose (`winning_record_index`, set
    since 2026-10-12) and on every other passage stating the same value, as the
    table above groups them (`_value_key`): calling a passage that agrees with
    the report "not used" would be wrong. Runs made before 2026-10-12 have no
    `winning_record_index` for a conflict, and the value alone finds the side.
    Passing None asks for the marker of the row's own entry, the shown value.
    """
    n = decision_no.get(_signature(c)) if c is not None else None
    if c is None or n is None:
        return lambda _record: None
    if c.resolved_value is None:
        return lambda _record: ReportWording.fill(wording.no_value_chosen, n)
    shown_key = _value_key(format_value(c.resolved_value, fd))
    index = c.winning_record_index
    chosen = c.records[index - 1] if index is not None and 1 <= index <= len(c.records) else None

    def marker(record: FieldRecord | None) -> str:
        if (
            record is None
            or record is chosen
            or _value_key(_record_items(record, fd)) == shown_key
        ):
            return ReportWording.fill(wording.shown_provisional, n)
        return ReportWording.fill(wording.not_used, n)

    return marker


# --------------------------------------------------------------------------- #
# The printed rows (Angus Gray, 29 October 2026)
# --------------------------------------------------------------------------- #
#
# "screening period in bold, this is how long it is, here's the information,
# ... and then on the right-hand side, the references, and then the information
# about where it's found the disagreement." Every row of All variables is
# Variable | Value | Status | Where: the label in bold, values only in the Value
# cell, one of two status words, and every page reference in the Where cell
# with any note in grey under it. A variable with several values, parts or
# periods, or a disagreement's sides, takes a table row for each, each with its
# own status and pages. Nothing here decides a value: the rows are only the
# model above, laid out.

# The two words the Status column prints. "The confidence ... doesn't add
# much"; the status should be "either confirmed, review" (Oliver and Angus,
# 29 October 2026).
STATUS_CONFIRMED = "Confirmed"
STATUS_REVIEW = "Review"
# The statuses that need nothing checked: a value the documents state, and the
# documents saying they do not specify it, or a rule saying the question does
# not arise. The Value cell still says which (rule 3).
_SETTLED = ("confirmed", "not_specified", "not_applicable")

# Grey notes under a row's pages, where the documents word a value differently.
NOTE_FOLDED = (
    "{n} other wording{s} in the documents; checked, not a conflict. Each is quoted in "
    "Appendix A."
)
NOTE_NOT_A_CONFLICT = "Worded differently; checked, not a conflict."
NOTE_RECONCILABLE = "Worded differently; checked, the same answer — see Appendix B."


def status_word(status: str) -> str:
    """The Status column's word for a status: "Confirmed" or "Review". Empty for
    a line with no status of its own."""
    if not status:
        return ""
    return STATUS_CONFIRMED if status in _SETTLED else STATUS_REVIEW


def _evidence_scope(scope: str | None, docs: _Docs, wording: ReportWording) -> str | None:
    """A scope as Appendix A prints it: as stored, its first letter capitalised,
    and none for the whole study, which the tables above print without one
    either ("[Total]" led most of run r-20261123-oct29-run4's Appendix A lines,
    report-usability-reviewer, 23 November 2026)."""
    return None if _whole_study(scope) else _capital(docs.name_ids(scope or ""), wording)


def _whole_study(scope: str | None) -> bool:
    """A scope that is the whole study, which the Variable cell does not print
    ("total", "study", "overall"), as RECONCILE reads scopes."""
    return scope is None or normalize_scope(scope) in (None, "total")


def value_texts(v: ValueLine, wording: ReportWording) -> list[str]:
    """A value line as the Value cell prints it: the three terminal states in
    words (rule 3), a long list an item a line, a short list on one line."""
    if not v.items or v.text == "":
        return []
    if v.text == "—":
        if v.status == "not_found":
            return [wording.not_found]
        if v.status == "not_specified":
            return [_ENUM_WORDS["not_specified"]]
    if len(v.items) > 1 and any(len(i) > 40 for i in v.items):
        return [f"• {i}" for i in v.items]
    return [", ".join(v.items)]


def _under_rows(fd: FieldDef, shown_as: dict[str, Row], field_rows: list[Row]) -> list[Row]:
    """A `shown_under` variable's rows as the lines printed under another
    variable's: a `scopes` display's parts under their headings ("Whole
    study"), any other row under the variable's own label. Not found, it still
    has its line, under the display's first heading or its label, saying what
    any `when_not_found` says."""
    rows = [shown_as[fd.id]] if fd.id in shown_as else field_rows
    first = (
        fd.display.scopes[0].label
        if isinstance(fd.display, ScopesDisplay) and fd.display.scopes else None
    )
    out: list[Row] = []
    for r in rows:
        for p in r.parts or [r]:
            if p is r or p.heading is None:
                p.heading = first if p.status == "not_found" and first else fd.label
            out.append(p)
    return out


def _once_each(rows: list[TableRow], own: Collection[str] = ()) -> list[TableRow]:
    """`rows` with each grey note printed once: a reason or note that a row
    above it in the same variable already gives is not repeated, so five
    periods of one list flagged for the same reason say it once, under the
    first. A note in `own` says something of its own line ("Other wordings are
    quoted in Appendix A.", a stretch no document describes) and is printed
    under every line that has it (pipeline-rules-reviewer, 23 November 2026).
    So is a side's: its one note names its own quote's page (`_side_row`)."""
    seen: set[str] = set()
    for t in rows:
        if t.kind == "side":
            continue
        kept = [n for n in dict.fromkeys(t.notes) if n not in seen or n in own]
        seen.update(kept)
        t.notes = kept
    return rows


def _said(quote: str) -> str:
    """A quote as a side's value is compared with it: one line, in one case."""
    return " ".join(quote.split()).casefold()


def _side_text(side: Side, wording: ReportWording) -> str:
    """A side as its row prints it: "RFP: 1 — "Interim Efficacy Analysis…"",
    with "…" outside the quotation marks where the quote was cut short. A value
    the tool also read under a row in review reads "Also read in the RFP: …"
    (`report_wording.side_also`), not as one side of a disagreement
    (report-usability-reviewer, on run r-20261123-oct29-run6). A quote that
    is only the value again is left out: "RFP: 40 month study duration"."""
    if side.also and side.doc:
        text = ReportWording.fill(wording.side_also, doc=side.doc, value=side.text)
    else:
        text = f"{side.doc}: {side.text}" if side.doc else side.text
    if side.pointer:
        text += f" — {side.pointer}"
    elif _quoted(side):
        text += f' — "{side.quote}"' + ("…" if side.quote_cut else "")
    return text


def _quoted(side: Side) -> bool:
    """Whether a side prints its quote: not where a pointer stands in its place,
    nor where the quote is only the value again."""
    return bool(side.quote) and not side.pointer and (
        _said(side.quote or "").strip(" .;") != _said(side.text).strip(" .;")
    )


def _side_row(side: Side, wording: ReportWording) -> TableRow:
    """A side as a table row: its text, its pages in the Where cell, and, where
    it cites several pages and prints one quote, the quote's page in grey
    under them, never in the Value cell (Angus Gray, 29 October 2026)."""
    return TableRow(
        kind="side", values=[_side_text(side, wording)], where=side.sources,
        notes=[ReportWording.fill(wording.quote_from, page=side.quote_from)]
        if side.quote_from and _quoted(side) else [],
    )


def _add_proof(
    row: Row, fd: FieldDef, group: list[ResolvedField], docs: _Docs, wording: ReportWording,
) -> None:
    """The phrase that proves a row's one value, where the field's `show_quote`
    asks for it: "No — "Standard of Care in Subjects with Light Chain (AL)
    Amyloidosis"" (Angus Gray, 1 October 2026: "the report should say no and
    show the phrase that proves it"). Its page, where the row cites several,
    in grey under them."""
    if not fd.show_quote or row.decision_no is not None or row.sides or len(group) != 1:
        return
    rf = group[0]
    if not rf.quote or rf.status not in ("confirmed", "needs_review"):
        return
    row.proof, row.proof_cut = _side_quote(rf.quote)
    page = docs.quote_page(rf.quote, rf.sources)
    if page:
        row.where_notes.append(ReportWording.fill(wording.quote_from, page=page))


def _table_rows(
    r: Row, wording: ReportWording, head: str | None = None, *, scope_only: bool = False,
) -> list[TableRow]:
    """The table rows report.pdf prints for one row of the model.

    `head` is None for a variable's own row, whose Variable cell is its label;
    otherwise the row is printed under another, `head` in bold as its
    sub-label (empty: a further line). `scope_only`: a row of the Schedules
    section, named by its scope.
    """
    if scope_only:
        kind, variable = "more", r.scope or ""
    elif head is None:
        kind, variable = "label", r.label
    else:
        kind, variable = ("part", head) if head else ("more", "")
    scope = None if (scope_only or r.scope_in_heading or _whole_study(r.scope)) else r.scope
    first = TableRow(
        variable=variable, kind=kind, budget=r.budget_driver and kind == "label", scope=scope,
    )
    out = [first]
    forced = r.decision_no is not None or r.depends_on is not None or r.derived_status is not None

    if r.parts:
        for p in r.parts:
            out += _table_rows(p, wording, p.heading or p.scope or "")
    elif r.sides and r.decision_no is not None:
        # Its own numbered disagreement: the red line, the provisional value,
        # then each document's side as a row with that side's pages.
        first.alert = ReportWording.fill(wording.row_disagree, r.decision_no)
        if r.provisional:
            first.grey.append(r.provisional)
        first.status = STATUS_REVIEW
        for side in r.sides:
            out.append(_side_row(side, wording))
        for v in r.values:
            if not v.on_sides:
                out.append(TableRow(
                    kind="more", values=value_texts(v, wording), status=status_word(v.status),
                    where=v.sources,
                ))
    else:
        shown = [(value_texts(v, wording), v) for v in r.values]
        shown = [(t, v) for t, v in shown if t]
        if r.depends_on is not None and r.follow_lines:
            first.values = list(r.follow_lines)
            first.where = r.follow_pages
            first.status = STATUS_REVIEW
        elif shown:
            texts, v = shown[0]
            first.values = (
                [f'{texts[0]} — "{r.proof}"' + ("…" if r.proof_cut else ""), *texts[1:]]
                if r.proof else texts
            )
            first.where = v.sources or (r.evidence_pages or "")
            one = len(r.values) == 1
            first.status = STATUS_REVIEW if forced else status_word(r.status if one else v.status)
            for texts, v in shown[1:]:
                out.append(TableRow(
                    kind="more", values=texts, where=v.sources,
                    status=STATUS_REVIEW if forced else status_word(v.status),
                ))
        elif r.values and r.block_lines:
            # Lines only, as an `entries` part's: the row's status and pages.
            first.where = r.values[0].sources
            first.status = STATUS_REVIEW if forced else status_word(r.status)
        # The other values a dismissed difference holds, each with its quote
        # and its own pages, under the row's (`_also_sides`), whatever the row
        # shows above them.
        out += [_side_row(side, wording) for side in r.others]
        first.lines = list(r.block_lines)
        if r.depends_on is not None:
            first.alert = r.depends_on
        if r.why:
            first.grey.append(r.why)
        if r.folded:
            n = len(r.folded)
            first.notes.append(NOTE_FOLDED.format(n=n, s="s" if n != 1 else ""))
        elif REASON_DISMISSED_DISAGREEMENT in r.reasons:
            pass  # The reason says the same, in one line.
        elif r.verdict == "not_a_conflict" and len(r.values) > 1:
            first.notes.append(NOTE_NOT_A_CONFLICT)
        elif r.verdict == "reconcilable":
            first.notes.append(NOTE_RECONCILABLE)
    first.notes[:0] = r.where_notes

    if not first.values and not first.lines and first.alert is None:
        # No headline value: the row is only the label the lines below sit under.
        first.status, first.where = "", ""

    # Why a row is for review, in grey under its pages, as Flagged for review
    # words it, on the first of the row's own lines marked Review. Not the
    # disagreement a red line already names, nor the count a counted row's
    # note already says the tool did.
    reasons = r.reasons or ([x for m in r.members for x in m.reasons] if not r.below else [])
    reasons = [
        x for x in dict.fromkeys(reasons)
        if not (first.alert is not None and x.startswith(REASON_DISAGREE))
        and not (r.counted and x == REASON_DERIVED)
    ]
    target = next((t for t in out if t.status == STATUS_REVIEW and t.kind != "part"
                   or t is first and t.status == STATUS_REVIEW), None)
    if target is not None:
        target.notes += [x for x in reasons if x not in target.notes]

    for b in r.below:
        out += _table_rows(b, wording, b.heading or "")
    for u in r.under:
        out += _table_rows(u, wording, u.heading or u.label)
    return out
