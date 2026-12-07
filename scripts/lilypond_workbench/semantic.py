from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import ly.document
import ly.music
import ly.pitch.rel2abs
from ly.music import event as music_event
from ly.music import items

from .common import Diagnostic, WorkbenchError
from .syntax import extract_music_variables, find_command_blocks, masked_source


INCLUDE_RE = re.compile(r'\\include\s+"([^"\n]+)"')


@dataclass(frozen=True, slots=True)
class SourceLocation:
    file: str
    line: int
    column: int
    offset: int


@dataclass(frozen=True, slots=True)
class IndexedEvent:
    kind: str
    offset: Fraction
    duration: Fraction
    pitches: tuple[int, ...]
    source: SourceLocation
    grace: bool = False
    cue: bool = False
    # Alterations parallel `pitches`, in whole tones (-1/2 is one flat).  They
    # are kept separate because staff position and range math want the
    # diatonic value, while pitch identity needs the accidental.
    alters: tuple[Fraction, ...] = ()

    @property
    def end(self) -> Fraction:
        return self.offset + self.duration


@dataclass(frozen=True, slots=True)
class SemanticMarker:
    kind: str
    offset: Fraction
    value: str
    source: SourceLocation


@dataclass(frozen=True, slots=True)
class Measure:
    number: int
    start: Fraction
    end: Fraction
    meter: Fraction
    beat: Fraction
    complete: bool


@dataclass(frozen=True, slots=True)
class SemanticIndex:
    schema_version: int
    source: str
    variable: str
    fingerprint: str
    events: tuple[IndexedEvent, ...]
    markers: tuple[SemanticMarker, ...]
    measures: tuple[Measure, ...]
    duration: Fraction
    diagnostics: tuple[Diagnostic, ...]

    def measure_at(self, offset: Fraction) -> Measure:
        if not self.measures:
            return Measure(1, Fraction(0), max(self.duration, Fraction(1)), Fraction(1), Fraction(1, 4), False)
        for measure in self.measures:
            if measure.start <= offset < measure.end:
                return measure
        return self.measures[-1]

    def position(self, offset: Fraction) -> dict[str, Any]:
        measure = self.measure_at(offset)
        beat = (offset - measure.start) / measure.beat + 1
        return {"offset": str(offset), "measure": measure.number, "beat": str(beat)}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source": self.source,
            "variable": self.variable,
            "fingerprint": self.fingerprint,
            "duration": str(self.duration),
            "events": [
                {
                    "kind": item.kind,
                    "offset": str(item.offset),
                    "duration": str(item.duration),
                    "pitches": [
                        pitch_label(value, alter)
                        for value, alter in zip(item.pitches, item.alters or (Fraction(0),) * len(item.pitches))
                    ],
                    "diatonic_pitches": list(item.pitches),
                    "alters": [str(alter) for alter in item.alters],
                    "grace": item.grace,
                    "cue": item.cue,
                    "source": asdict(item.source),
                }
                for item in self.events
            ],
            "markers": [
                {
                    "kind": item.kind,
                    "offset": str(item.offset),
                    "value": item.value,
                    "source": asdict(item.source),
                }
                for item in self.markers
            ],
            "measures": [
                {
                    "number": item.number,
                    "start": str(item.start),
                    "end": str(item.end),
                    "meter": str(item.meter),
                    "beat": str(item.beat),
                    "complete": item.complete,
                }
                for item in self.measures
            ],
        }


@dataclass(slots=True)
class _RawRecord:
    kind: str
    offset: Fraction
    duration: Fraction
    pitches: tuple[int, ...]
    value: str
    source: SourceLocation
    grace: bool = False
    alters: tuple[Fraction, ...] = ()


_ACCIDENTAL_SIGNS = {
    Fraction(0): "",
    Fraction(1, 2): "#",
    Fraction(-1, 2): "b",
    Fraction(1): "##",
    Fraction(-1): "bb",
}


def pitch_label(diatonic: int, alter: Fraction = Fraction(0)) -> str:
    """Name a pitch as C4, Fis becomes F#4, Bes becomes Bb3."""
    letters = "CDEFGAB"
    octave, note = divmod(diatonic, 7)
    sign = _ACCIDENTAL_SIGNS.get(Fraction(alter), f"{float(alter):+g}")
    return f"{letters[note]}{sign}{octave}"


def _document_location(node: items.Item) -> SourceLocation:
    document = node.document
    text = document.plaintext()
    offset = max(0, node.position)
    line = text.count("\n", 0, offset) + 1
    line_start = text.rfind("\n", 0, offset)
    column = offset - line_start
    filename = document.filename or "<memory>"
    return SourceLocation(str(Path(filename).expanduser().resolve()) if filename != "<memory>" else filename, line, column, offset)


def _pitch_position(pitch: Any) -> int:
    return (int(pitch.octave) + 3) * 7 + int(pitch.note)


def _alter_of(pitch: Any) -> Fraction:
    """Accidental in whole tones.  \transpose shifts diatonic steps only, so a
    transposed alteration is reported as written rather than respelled."""
    return Fraction(pitch.alter).limit_denominator(4)


_ALTER_NAMES = {
    Fraction(0): "",
    Fraction(1, 2): "-sharp",
    Fraction(-1, 2): "-flat",
    Fraction(1): "-double-sharp",
    Fraction(-1): "-double-flat",
}


def _key_name(node: items.KeySignature) -> str:
    """Name a key signature without committing to a LilyPond pitch language."""
    mode = str(node.mode() or "").strip()
    pitch = node.pitch()
    if pitch is None:
        return mode
    alter = Fraction(pitch.alter).limit_denominator(4)
    letter = "CDEFGAB"[int(pitch.note)]
    return f"{letter}{_ALTER_NAMES.get(alter, f'{float(alter):+g}')} {mode}".strip()


def _tempo_text(node: items.Tempo) -> str:
    parts: list[str] = []
    text = node.text()
    if text is not None:
        try:
            parts.append(text.plaintext().strip())
        except AttributeError:
            pass
    metronome = [str(value) for value in node.tempo()]
    if metronome:
        parts.append(f"{str(Fraction(node.fraction()))}={'-'.join(metronome)}")
    return " ".join(item for item in parts if item)


def _absolute_copy(document: ly.document.Document) -> ly.document.Document:
    copied = document.copy()
    copied.filename = document.filename
    cursor = ly.document.Cursor(copied)
    cursor.select_all()
    ly.pitch.rel2abs.rel2abs(cursor, first_pitch_absolute=True)
    return copied


class _AbsoluteMusicDocument(items.Document):
    def get_music(self, filename: str) -> items.Document:
        document = ly.document.Document.load(filename)
        return type(self)(_absolute_copy(document))


def _load_tree(source: Path, *, absolute: bool) -> items.Document:
    document = ly.document.Document.load(str(source))
    if absolute:
        document = _absolute_copy(document)
        return _AbsoluteMusicDocument(document)
    return ly.music.document(document)


def _walk_documents(root: items.Document) -> Iterable[items.Document]:
    pending = [root]
    seen: set[str] = set()
    while pending:
        document = pending.pop()
        filename = document.document.filename or f"<memory:{id(document.document)}>"
        key = str(Path(filename).resolve()) if not filename.startswith("<memory:") else filename
        if key in seen:
            continue
        seen.add(key)
        yield document
        for node in document:
            if isinstance(node, items.Include):
                included = document.get_included_document_node(node)
                if included is not None:
                    pending.append(included)


def _find_assignment(root: items.Document, variable: str) -> items.Assignment:
    matches: list[items.Assignment] = []
    for document in _walk_documents(root):
        for node in document:
            if isinstance(node, items.Assignment) and str(node.name()) == variable:
                matches.append(node)
    if not matches:
        raise WorkbenchError(f"Music variable not found: {variable}", "VARIABLE_NOT_FOUND", exit_code=2)
    if len(matches) > 1:
        files = sorted({str(item.document.filename) for item in matches})
        raise WorkbenchError(
            f"Music variable {variable} is ambiguous across: {', '.join(files)}",
            "VARIABLE_AMBIGUOUS",
            exit_code=2,
        )
    if not isinstance(matches[0].value(), items.Music):
        raise WorkbenchError(f"Variable is not a music expression: {variable}", "VARIABLE_NOT_MUSIC", exit_code=2)
    return matches[0]


class _EventCollector(music_event.Events):
    def __init__(self, *, after_grace_fraction_overridden: bool = False) -> None:
        super().__init__()
        self.records: list[_RawRecord] = []
        self._pitch_shift = 0
        self._commands: set[tuple[str, str]] = set()
        self._after_grace_fraction_overridden = after_grace_fraction_overridden
        # Dynamics and articulations are siblings of the durable they belong
        # to, and traversal reaches them after its time has advanced.
        self._last_onset = Fraction(0)

    def _record(
        self,
        kind: str,
        node: items.Item,
        offset: Fraction,
        *,
        duration: Fraction = Fraction(0),
        pitches: tuple[int, ...] = (),
        value: str = "",
        grace: bool = False,
        alters: tuple[Fraction, ...] = (),
    ) -> None:
        self.records.append(
            _RawRecord(
                kind,
                Fraction(offset),
                Fraction(duration),
                pitches,
                value,
                _document_location(node),
                grace,
                alters,
            )
        )

    def _traverse_sequence(self, node: items.MusicList, time: Fraction, scaling: Fraction) -> Fraction:
        children = list(node)
        index = 0
        while index < len(children):
            child = children[index]
            if isinstance(child, items.Command) and str(child.token) == "\\after":
                index, time = self._traverse_after_run(children, index, time, scaling)
            else:
                time = self.traverse(child, time, scaling)
                index += 1
        return time

    def _traverse_after_run(
        self, children: list[items.Item], index: int, time: Fraction, scaling: Fraction
    ) -> tuple[int, Fraction]:
        """Handle the flat ``\\after duration control ... main`` run python-ly produces.

        Each control is delayed relative to the main music's onset and does not
        advance the main time; consecutive ``\\after`` groups share that onset.
        """
        controls: list[tuple[Fraction, items.Item]] = []
        while (
            index < len(children)
            and isinstance(children[index], items.Command)
            and str(children[index].token) == "\\after"
        ):
            if index + 2 >= len(children):
                raise WorkbenchError(
                    "Malformed \\after: expected a duration and a control expression",
                    "AFTER_SHAPE",
                    exit_code=2,
                )
            controls.append((_after_delay(children[index + 1]), children[index + 2]))
            index += 3
        if index >= len(children):
            raise WorkbenchError(
                "Malformed \\after: no main music follows the delayed controls",
                "AFTER_SHAPE",
                exit_code=2,
            )
        for delay, control in controls:
            self._record_after_control(control, time + delay * scaling)
        return index + 1, self.traverse(children[index], time, scaling)

    def _record_after_control(self, node: items.Item, offset: Fraction) -> None:
        if isinstance(node, (items.Dynamic, items.Articulation)):
            self._record(
                "dynamic" if isinstance(node, items.Dynamic) else "articulation",
                node,
                offset,
                value=str(node.token).lstrip("\\"),
            )
            return
        found = False
        if isinstance(node, items.Postfix):
            for child in (*node.find(items.Articulation), *node.find(items.Dynamic)):
                found = True
                self._record(
                    "dynamic" if isinstance(child, items.Dynamic) else "articulation",
                    child,
                    offset,
                    value=str(child.token).lstrip("\\"),
                )
        if found:
            return
        raise WorkbenchError(
            "Static indexing cannot place this \\after expression; only dynamics and articulations are supported",
            "AFTER_CONTROL_UNSUPPORTED",
            exit_code=2,
        )

    def traverse(self, node: items.Item, time: Fraction, scaling: Fraction) -> Fraction:
        time = Fraction(time)
        scaling = Fraction(scaling)
        if isinstance(node, items.MusicList):
            if not node.simultaneous:
                return self._traverse_sequence(node, time, scaling)
            if any(
                isinstance(child, items.Command) and str(child.token) == "\\after" for child in node
            ):
                raise WorkbenchError(
                    "Static indexing cannot place \\after directly inside simultaneous music",
                    "AFTER_CONTROL_UNSUPPORTED",
                    exit_code=2,
                )
        if isinstance(node, items.Transpose):
            notes = [item for item in node if isinstance(item, items.Note)]
            music = [item for item in node if isinstance(item, items.Music)]
            shift = _pitch_position(notes[1].pitch) - _pitch_position(notes[0].pitch) if len(notes) >= 2 else 0
            previous = self._pitch_shift
            self._pitch_shift += shift
            try:
                for item in music[-1:]:
                    time = self.traverse(item, time, scaling)
                return time
            finally:
                self._pitch_shift = previous
        if isinstance(node, items.AfterGrace):
            children = list(node)
            if children and isinstance(children[0], (items.Number, items.Scheme)):
                raise WorkbenchError(
                    "Static indexing does not support \\afterGrace with an explicit fraction",
                    "AFTER_GRACE_EXPLICIT_FRACTION",
                    exit_code=2,
                )
            if len(children) < 2 or not isinstance(children[-1], items.Grace):
                raise WorkbenchError(
                    "Malformed \\afterGrace: expected a main expression and a grace expression",
                    "AFTER_GRACE_SHAPE",
                    exit_code=2,
                )
            main, *post_events, grace = children
            # python-ly 0.9.10 puts the main note's post-events in Grace and the grace music after \afterGrace.
            if not any(isinstance(child, (items.Music, items.Durable)) for child in grace):
                raise WorkbenchError(
                    "The installed python-ly cannot separate the grace music from post-events "
                    "on the \\afterGrace main note; wrap the main note in braces, "
                    "for example \\afterGrace { c'1\\trill( } { d'16) }",
                    "AFTER_GRACE_POST_EVENTS",
                    exit_code=2,
                )
            if self._after_grace_fraction_overridden:
                raise WorkbenchError(
                    "Static indexing cannot evaluate a global afterGraceFraction override",
                    "AFTER_GRACE_FRACTION_OVERRIDE",
                    exit_code=2,
                )
            main_end = self.traverse(main, time, scaling)
            for item in post_events:
                self.traverse(item, main_end, scaling)
            grace_time = time + (main_end - time) * Fraction(3, 4)
            self.traverse(grace, grace_time, scaling)
            return main_end
        if isinstance(node, items.UserCommand):
            name = node.name()
            if name == "mark":
                self._record("seam", node, time, value="rehearsal")
            value = node.value()
            if value is None:
                return time
            filename = str(value.document.filename or "<memory>")
            key = (filename, name)
            if key in self._commands:
                return time
            self._commands.add(key)
            try:
                return self.traverse(value, time, scaling)
            finally:
                self._commands.remove(key)
        if isinstance(node, items.Chord):
            voiced = sorted(
                (_pitch_position(item.pitch) + self._pitch_shift, _alter_of(item.pitch))
                for item in node.find(items.Note)
            )
            if not voiced:
                # LilyPond gives <> no duration even though python-ly copies the
                # preceding one; attached dynamics still belong at this instant.
                self._last_onset = time
                return time
            duration = Fraction(node.duration[0]) * Fraction(node.duration[1]) * scaling
            pitches = tuple(position for position, _alter in voiced)
            if duration or scaling == 0:
                self._record(
                    "chord",
                    node,
                    time,
                    duration=duration,
                    pitches=pitches,
                    grace=scaling == 0,
                    alters=tuple(alter for _position, alter in voiced),
                )
                self._last_onset = time
            return time + duration
        if isinstance(node, items.Note):
            duration = Fraction(node.duration[0]) * Fraction(node.duration[1]) * scaling
            if duration or scaling == 0:
                self._record(
                    "note",
                    node,
                    time,
                    duration=duration,
                    pitches=(_pitch_position(node.pitch) + self._pitch_shift,),
                    grace=scaling == 0,
                    alters=(_alter_of(node.pitch),),
                )
                self._last_onset = time
            return time + duration
        if isinstance(node, (items.Rest, items.Skip)):
            duration = Fraction(node.duration[0]) * Fraction(node.duration[1]) * scaling
            if duration:
                self._record("rest" if isinstance(node, items.Rest) else "skip", node, time, duration=duration)
                self._last_onset = time
            return time + duration
        if isinstance(node, items.Clef):
            self._record("clef", node, time, value=str(node.specifier()))
        elif isinstance(node, items.TimeSignature):
            self._record(
                "meter",
                node,
                time,
                duration=Fraction(node.measure_length()),
                value=f"{node.numerator()}/{Fraction(node.fraction()).denominator}",
            )
        elif isinstance(node, items.Dynamic):
            self._record("dynamic", node, self._last_onset, value=str(node.token).lstrip("\\"))
        elif isinstance(node, items.Articulation):
            self._record("articulation", node, self._last_onset, value=str(node.token).lstrip("\\"))
        elif isinstance(node, items.Postfix):
            for child in node.find(items.Articulation):
                self._record("articulation", child, self._last_onset, value=str(child.token).lstrip("\\"))
            for child in node.find(items.Dynamic):
                self._record("dynamic", child, self._last_onset, value=str(child.token).lstrip("\\"))
        elif isinstance(node, items.KeySignature):
            self._record("key", node, time, value=_key_name(node))
        elif isinstance(node, items.Tempo):
            self._record("tempo", node, time, value=_tempo_text(node))
        elif isinstance(node, items.Repeat):
            self._record("repeat", node, time, value=f"{node.specifier() or ''} {node.repeat_count() or ''}".strip())
        elif isinstance(node, items.Partial):
            self._record("partial", node, time, duration=Fraction(node.partial_length()))
        elif isinstance(node, items.PipeSymbol):
            self._record("seam", node, time, value="barline")
        elif isinstance(node, items.PhrasingSlur):
            self._record("seam", node, time, value=f"phrase-{node.event}")
        elif isinstance(node, items.Command) and str(node.token) in {"\\mark", "\\bar"}:
            self._record("seam", node, time, value="rehearsal" if str(node.token) == "\\mark" else "barline")
        return node.events(self, time, scaling)


def _after_delay(node: items.Item) -> Fraction:
    if isinstance(node, items.Unpitched):
        return Fraction(node.duration[0]) * Fraction(node.duration[1])
    raise WorkbenchError(
        "Static indexing only supports a literal duration on \\after",
        "AFTER_DURATION_UNSUPPORTED",
        exit_code=2,
    )


def _after_grace_fraction_overridden(root: items.Document) -> bool:
    """Detect a user override of LilyPond's global afterGraceFraction."""
    for document in _walk_documents(root):
        for node in document:
            if isinstance(node, items.Assignment):
                if str(node.name()) == "afterGraceFraction":
                    return True
            elif isinstance(node, items.Scheme):
                tokens = [str(item.token) for item in node.find(items.SchemeItem)]
                if "afterGraceFraction" in tokens and (
                    "define" in tokens or "set!" in tokens
                ):
                    return True
    return False


def _collect(
    assignment: items.Assignment, *, after_grace_fraction_overridden: bool = False
) -> list[_RawRecord]:
    collector = _EventCollector(after_grace_fraction_overridden=after_grace_fraction_overridden)
    collector.read(assignment.value(), Fraction(0), Fraction(1))
    return collector.records


_REPEAT_RE = re.compile(r"\\repeat\b")


def _dropped_repeat_diagnostic(assignment: items.Assignment) -> Diagnostic | None:
    """Warn when the parser silently discarded a repeat and its music.

    python-ly drops the whole `\repeat` subtree when it directly follows a
    `\tempo` mark, so the index comes back short with no other symptom.  The
    text says how many repeats exist; the tree says how many survived.
    """
    document = assignment.document
    text = document.plaintext()
    name = str(assignment.name())
    variable = next((item for item in extract_music_variables(text) if item.name == name), None)
    if variable is None:
        return None
    body = masked_source(text)[variable.open_brace : variable.close_brace]
    written = len(_REPEAT_RE.findall(body))
    parsed = sum(1 for node in assignment.iter_depth() if isinstance(node, items.Repeat))
    if written <= parsed:
        return None
    offset = variable.open_brace + (_REPEAT_RE.search(body).start() if _REPEAT_RE.search(body) else 0)
    filename = document.filename or "<memory>"
    return Diagnostic(
        "warning",
        "SEMANTIC_REPEAT_DROPPED",
        f"{written - parsed} of {written} \\repeat block(s) in {name} could not be parsed; "
        "their notes are missing from this index",
        file=str(Path(filename).expanduser().resolve()) if filename != "<memory>" else filename,
        line=text.count("\n", 0, offset) + 1,
        suggestion="Separate \\tempo from a following \\repeat, for example by putting a note or a newline-separated command between them.",
    )


def _remap_locations(absolute: list[_RawRecord], original: list[_RawRecord]) -> tuple[list[_RawRecord], bool]:
    if len(absolute) != len(original) or any(left.kind != right.kind for left, right in zip(absolute, original, strict=False)):
        return absolute, False
    for target, source in zip(absolute, original, strict=True):
        target.source = source.source
    return absolute, True


def _dedupe_markers(records: Iterable[_RawRecord]) -> list[_RawRecord]:
    output: list[_RawRecord] = []
    seen: set[tuple[str, Fraction, str]] = set()
    for record in records:
        key = (record.kind, record.offset, record.value)
        if key not in seen:
            seen.add(key)
            output.append(record)
    return output


def _meter_at(meters: list[_RawRecord], offset: Fraction) -> tuple[Fraction, Fraction]:
    active = next((item for item in reversed(meters) if item.offset <= offset), None)
    if active is None:
        return Fraction(1), Fraction(1, 4)
    denominator = int(active.value.split("/", 1)[1]) if "/" in active.value else 4
    return active.duration, Fraction(1, denominator)


def _build_measures(records: list[_RawRecord], duration: Fraction) -> tuple[Measure, ...]:
    meters = sorted(_dedupe_markers(item for item in records if item.kind == "meter"), key=lambda item: item.offset)
    partials = sorted((item for item in records if item.kind == "partial"), key=lambda item: item.offset)
    changes = sorted({item.offset for item in meters if item.offset > 0})
    measures: list[Measure] = []
    start = Fraction(0)
    number = 1
    first = True
    while start < duration:
        meter, beat = _meter_at(meters, start)
        length = partials[0].duration if first and partials and partials[0].offset == 0 else meter
        planned_end = start + length
        intervening = next((item for item in changes if start < item < planned_end), None)
        end = min(intervening or planned_end, duration)
        measures.append(Measure(number, start, end, meter, beat, end - start == length))
        start = end
        number += 1
        first = False
    return tuple(measures)


def _local_dependencies(source: Path) -> list[Path]:
    pending = [source.resolve()]
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        text = path.read_text(encoding="utf-8")
        for match in INCLUDE_RE.finditer(text):
            included = (path.parent / match.group(1)).resolve()
            if included.is_file():
                pending.append(included)
    return sorted(seen)


def _cue_ranges(source: Path) -> dict[str, list[tuple[int, int]]]:
    ranges: dict[str, list[tuple[int, int]]] = {}
    for path in _local_dependencies(source):
        text = path.read_text(encoding="utf-8")
        blocks = [
            block
            for command in ("cueDuring", "cueDuringWithClef")
            for block in find_command_blocks(text, command)
        ]
        if blocks:
            ranges[str(path)] = [(item.open_brace, item.close_brace) for item in blocks]
    return ranges


def semantic_fingerprint(source: Path) -> str:
    digest = hashlib.sha256()
    for path in _local_dependencies(source):
        digest.update(str(path).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


@lru_cache(maxsize=32)
def _cached_index(source_name: str, variable: str, fingerprint: str) -> SemanticIndex:
    source = Path(source_name)
    original_root = _load_tree(source, absolute=False)
    absolute_root = _load_tree(source, absolute=True)
    original_assignment = _find_assignment(original_root, variable)
    absolute_assignment = _find_assignment(absolute_root, variable)
    after_grace_override = _after_grace_fraction_overridden(original_root)
    original_records = _collect(
        original_assignment, after_grace_fraction_overridden=after_grace_override
    )
    absolute_records = _collect(
        absolute_assignment, after_grace_fraction_overridden=after_grace_override
    )
    records, mapped = _remap_locations(absolute_records, original_records)
    diagnostics: list[Diagnostic] = []
    if not mapped:
        diagnostics.append(
            Diagnostic(
                "warning",
                "SEMANTIC_SOURCE_MAP",
                "Absolute-pitch parsing changed the event structure; some source columns may refer to the normalized copy",
                file=str(source),
            )
        )
    dropped = _dropped_repeat_diagnostic(original_assignment)
    if dropped is not None:
        diagnostics.append(dropped)
    cue_ranges = _cue_ranges(source)
    events = tuple(
        IndexedEvent(
            item.kind,
            item.offset,
            item.duration,
            item.pitches,
            item.source,
            item.grace,
            any(start <= item.source.offset <= end for start, end in cue_ranges.get(item.source.file, [])),
            item.alters,
        )
        for item in records
        if item.kind in {"note", "chord", "rest", "skip"}
    )
    marker_records = _dedupe_markers(item for item in records if item.kind not in {"note", "chord", "rest", "skip"})
    markers = tuple(SemanticMarker(item.kind, item.offset, item.value, item.source) for item in marker_records)
    duration = max((item.end for item in events), default=Fraction(0))
    return SemanticIndex(
        schema_version=2,
        source=str(source),
        variable=variable,
        fingerprint=fingerprint,
        events=events,
        markers=markers,
        measures=_build_measures(records, duration),
        duration=duration,
        diagnostics=tuple(diagnostics),
    )


def build_semantic_index(source: Path, variable: str) -> SemanticIndex:
    resolved = source.expanduser().resolve()
    return _cached_index(str(resolved), variable, semantic_fingerprint(resolved))
