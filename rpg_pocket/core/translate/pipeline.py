"""The automatic translation job: extract -> bible -> translate in story order (checks + retries) -> review
-> write ``Language/<Name>/`` -> refresh the library so sync/export carry it to the PSP.

Everything paid for is kept in a per-game cache (``<library entry>/translations/<code>.json``), so a
cancelled or failed run resumes where it stopped and a re-run only pays for what changed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Union

from .. import paths
from ..errors import RPGPocketError
from ..jobs import CancelToken, ProgressFn, Reporter, check
from . import po, prompts
from .checks import (TargetLanguage, check_unit, line_width, needs_translation, normalize, protect, restore,
                     target_language)
from .extract import Script, Unit, extract, pin_encoding
from .providers import (ClaudeCodeProvider, LLMRequest, OpenAICompatProvider, Provider, ProviderError,
                        SystemBlock, Usage)

CACHE_VERSION = 1


@dataclass
class Options:
    batch_chars: int = 2500          # source characters per translation call
    batch_units: int = 45
    max_retries: int = 2             # format-fix rounds per batch
    review: bool = True              # second (editor) pass per batch
    prefix_budget_tokens: int = 150_000   # whole script goes into the cached prefix when it fits
    previous_units: int = 30         # translated lines shown before each batch for continuity
    codepage: Optional[int] = None   # override the detected game encoding
    pin_encoding: bool = True        # write the encoding we used into RPG_RT.ini (non-ASCII games)
    only_files: Optional[set] = None # restrict to some .po files (e.g. {"RPG_RT.ldb.po"} for a cheap test)
    only_contexts: Optional[set] = None  # restrict to some msgctxt prefixes (e.g. {"terms."})
    description: str = ""            # meta.ini Description; default "Automatic translation (RPG Pocket)"
    on_projection: Optional[Callable[["Projection"], None]] = None   # live cost projection after each batch


@dataclass
class Estimate:
    units: int                # strings in the game
    to_translate: int         # distinct strings that need a translation
    already_done: int         # in the cache from an earlier run
    source_chars: int
    script_tokens: int
    whole_script_in_prompt: bool
    calls: int
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    cost_usd: Optional[float]     # None = unknown (custom endpoint)
    note: str = ""


@dataclass
class Projection:
    """Live cost while translating (sent after every batch). Dollars are API list prices (with Claude Code:
    what the API would cost; the plan is what actually pays)."""
    lines_done: int                       # this run
    lines_left: int
    spent_usd: float                      # this run so far
    spent_total_usd: float                # all runs for this game + language (includes the bible)
    cost_per_line_usd: Optional[float]    # measured; None until PROJECTION_MIN_BATCHES batches are done
    projected_total_usd: Optional[float]  # spent_total_usd + lines_left x cost_per_line_usd
    projected_run_usd: Optional[float]    # spent_usd + lines_left x cost_per_line_usd

    @property
    def text(self) -> str:
        if self.projected_total_usd is None:
            return ""
        return f"At this pace: about ${self.projected_total_usd:.2f} total"


PROJECTION_MIN_BATCHES = 3


class ProgressText(str):
    """The progress message string; during translation it also carries ``.projection`` (or None)."""
    projection: Optional[Projection] = None

    def __new__(cls, text: str, projection: Optional[Projection] = None) -> "ProgressText":
        obj = super().__new__(cls, text)
        obj.projection = projection
        return obj


@dataclass
class TranslationResult:
    language: TargetLanguage
    folder: Path
    files: list[str]
    total: int                  # strings written
    translated: int
    kept_original: int          # left in the original language (refused / failed / nothing to translate)
    problems: list[str]         # plain notes on lines that still break a rule (best attempt was used)
    usage: Usage                # this run
    total_usage: Usage          # all runs for this game + language (from the cache)
    cost_usd: float
    encoding: int
    encoding_pinned: bool


def est_tokens(text: str) -> int:
    # calibrated on a real Japanese script with Claude Code's reported usage (Opus 5.5): 1.8 per CJK char
    ascii_n = sum(1 for c in text if ord(c) < 128)
    return int(ascii_n / 3.6 + (len(text) - ascii_n) * 1.8) + 1


def _key(u: Unit) -> str:
    return "\x1f".join(u.key)


# ------------------------------------------------------------------------------------------- cache
class _Cache:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = {"version": CACHE_VERSION, "bible": None, "entries": {}, "usage": {}}
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("version") == CACHE_VERSION:
                self.data.update(d)
        except (OSError, ValueError):
            pass

    @property
    def entries(self) -> dict:
        return self.data["entries"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


def _game_id(game) -> Optional[str]:
    if isinstance(game, Path):
        return None
    return game if isinstance(game, str) else getattr(game, "id", None)


def _resolve(game, lib, lang: TargetLanguage, options: Options) -> tuple[Path, Path, Optional[str]]:
    """(game dir, cache file, library id). With ``lib``: a GameRecord or id; without: a game folder."""
    if lib is not None and _game_id(game):
        gid = _game_id(game)
        return lib.game_dir(gid), lib.entry_dir(gid) / "translations" / f"{lang.code}.json", gid
    gdir = Path(game)
    h = hashlib.sha1(str(gdir.resolve()).encode()).hexdigest()[:16]
    return gdir, paths.app_cache_dir() / "translations" / h / f"{lang.code}.json", None


# ------------------------------------------------------------------------------------------- planning
@dataclass
class _Plan:
    script: Script
    work: list[Unit]                    # first occurrence of every distinct string that needs translating
    groups: dict[str, list[Unit]]       # key -> all units sharing it
    scene_of: dict[str, str]
    scene_ids: Optional[set] = None     # scenes in scope when only part of the game is translated


def _plan(script: Script, options: Options) -> _Plan:
    groups: dict[str, list[Unit]] = {}
    scene_of = {}
    work = []
    for sc in script.scenes:
        for uid in sc.uids:
            u = script.units[uid]
            if options.only_files and u.file not in options.only_files:
                continue
            if options.only_contexts and not any(u.context.startswith(c) for c in options.only_contexts):
                continue
            scene_of[uid] = sc.title
            k = _key(u)
            if k not in groups:
                groups[k] = []
                if needs_translation(u.source):
                    work.append(u)
            groups[k].append(u)
    scoped = None
    if options.only_files or options.only_contexts:
        scoped = {sc.sid for sc in script.scenes if any(uid in scene_of for uid in sc.uids)}
    return _Plan(script, work, groups, scene_of, scoped)


def _batches(units: list[Unit], options: Options) -> list[list[Unit]]:
    out, cur, chars = [], [], 0
    for u in units:
        if cur and (chars + len(u.source) > options.batch_chars or len(cur) >= options.batch_units):
            out.append(cur)
            cur, chars = [], 0
        cur.append(u)
        chars += len(u.source)
    if cur:
        out.append(cur)
    return out


def _prefix_fits(script_tokens: int, options: Options) -> bool:
    return script_tokens <= options.prefix_budget_tokens


def estimate(game, language, provider: Optional[Provider] = None, options: Optional[Options] = None,
             lib=None) -> Estimate:
    """Rough cost before running (from text size; Opus 5.5 list prices)."""
    options = options or Options()
    lang = target_language(language) if isinstance(language, str) else language
    gdir, cache_file, _ = _resolve(game, lib, lang, options)
    script = extract(gdir, options.codepage)
    plan = _plan(script, options)
    cache = _Cache(cache_file)
    pending = [u for u in plan.work if _key(u) not in cache.entries]
    src_chars = sum(len(u.source) for u in plan.work)
    rules_t = est_tokens(prompts.rules(lang))
    script_t = est_tokens(prompts.script_text(script, plan.scene_ids)) + rules_t
    fits = _prefix_fits(script_t, options)
    chunks = 1 if fits else math.ceil(script_t / options.prefix_budget_tokens)
    bible_t = min(12000, 1500 + script_t // 8) + (0 if fits else 30 * len(script.scenes))
    prefix_t = (script_t if fits else rules_t) + bible_t
    batches = _batches(pending, options)
    nb = len(batches)
    src_t = sum(est_tokens(u.source) for u in pending)
    need_bible = cache.data.get("bible") is None
    calls = nb * (2 if options.review else 1) + (chunks if need_bible else 0) + math.ceil(nb * 0.15)
    out_t = int(src_t * 1.4 * 2.5) + (nb * 600 if options.review else 0) + (bible_t * 2 if need_bible else 0)
    suffix_t = int(src_t * (3.2 if options.review else 1.6)) + nb * (options.previous_units * 50 + 400)
    # The 1 h cache is refreshed by every read, so during a run the prefix is written once: the bible call
    # writes rules + script, the first translation call adds the bible (or, chunked, rules + bible once).
    cache_write = (script_t + bible_t) if (need_bible and fits) else prefix_t
    cache_read = prefix_t * max(calls - (chunks if need_bible else 0) - 1, 0)
    input_t = suffix_t + (script_t if need_bible and not fits else 0)
    from .providers import CLAUDE_BASE_TOKENS, CLAUDE_TAIL_TOKENS, PRICES
    note = ""
    if isinstance(provider, ClaudeCodeProvider):
        # `claude -p` reads its own preamble from the cache on every call and writes (1 h price) the per-call
        # part instead of sending it as plain input (calibrated, see providers.CLAUDE_ISOLATION_FLAGS)
        cache_read += calls * CLAUDE_BASE_TOKENS
        cache_write += input_t + calls * CLAUDE_TAIL_TOKENS
        input_t = 0
        note = "Uses your Claude plan through Claude Code; the dollar amount is what the API would cost."
    cost: Optional[float] = (input_t * PRICES["input"] + out_t * PRICES["output"] + cache_read * PRICES["cache_read"]
                             + cache_write * PRICES["cache_write"]) / 1e6
    if isinstance(provider, OpenAICompatProvider):
        cost, note = None, "Cost depends on your service's prices."
    return Estimate(len(plan.groups), len(plan.work), len(plan.work) - len(pending), src_chars, script_t, fits,
                    calls, input_t, cache_write, cache_read, out_t, cost, note)


# ------------------------------------------------------------------------------------------- the job
class _Run:
    def __init__(self, plan: _Plan, lang: TargetLanguage, provider: Provider, cache: _Cache, options: Options,
                 rep: Reporter, cancel: Optional[CancelToken]) -> None:
        self.plan, self.lang, self.provider, self.cache, self.o = plan, lang, provider, cache, options
        self.rep, self.cancel = rep, cancel
        self.usage = Usage()
        self.projection: Optional[Projection] = None
        self.prefix: list[SystemBlock] = []
        self.glossary: list[tuple[str, str]] = []
        self.name_width = max([line_width(n) for n in plan.script.actor_names] + [6])

    # -- calls
    def call(self, user: str, schema: dict, system: Optional[list] = None, purpose: str = "") -> dict:
        check(self.cancel)
        resp = self.provider.complete(LLMRequest(system or self.prefix, user, schema, purpose=purpose), self.cancel)
        self.usage.add(resp.usage)
        tot = Usage.from_dict(self.cache.data.get("usage"))
        tot.add(resp.usage)
        self.cache.data["usage"] = tot.to_dict()
        return resp.data or {}

    # -- bible
    def bible(self) -> None:
        script = self.plan.script
        rules = prompts.rules(self.lang, self._source_hint())
        full = prompts.script_text(script, self.plan.scene_ids)
        fits = _prefix_fits(est_tokens(full) + est_tokens(rules), self.o)
        if self.cache.data.get("bible") is None:
            parts = [None] if fits else self._script_chunks()
            merged = {"setting": "", "glossary": [], "voices": [], "summaries": []}
            for i, part in enumerate(parts):
                self.rep(0.02 + 0.06 * i / len(parts), "Reading the whole story…")
                text = full if part is None else prompts.script_text(script, part)
                data = self.call(prompts.bible_request(self.lang, part is not None), prompts.BIBLE_SCHEMA,
                                 [SystemBlock(rules), SystemBlock("# Game script (source)\n" + text, cache=fits)],
                                 "bible")
                merged["setting"] = merged["setting"] or str(data.get("setting", ""))
                have = {g["source"] for g in merged["glossary"]}
                merged["glossary"] += [g for g in data.get("glossary", []) if isinstance(g, dict)
                                       and g.get("source") and g.get("source") not in have]
                faces = {v["face"] for v in merged["voices"]}
                merged["voices"] += [v for v in data.get("voices", []) if isinstance(v, dict)
                                     and v.get("face") not in faces]
                merged["summaries"] += [s for s in data.get("summaries", []) if isinstance(s, dict)]
            self.cache.data["bible"] = merged
            self.cache.save()
        bible = self.cache.data["bible"]
        self.glossary = [(g["source"], g["target"]) for g in bible.get("glossary", [])
                         if g.get("kind") in ("character", "place") and len(g.get("source", "")) >= 3
                         and g.get("target")]
        if fits:
            self.prefix = [SystemBlock(rules), SystemBlock("# Game script (source)\n" + full, cache=True),
                           SystemBlock(prompts.bible_text(bible), cache=True)]
        else:
            self.prefix = [SystemBlock(rules), SystemBlock(prompts.bible_text(bible), cache=True)]

    def _source_hint(self) -> str:
        return ("The source text is Japanese (Shift-JIS game)." if self.plan.script.codepage == 932 else "")

    def _script_chunks(self) -> list[set]:
        out, cur, tok = [], set(), 0
        for sc in self.plan.script.scenes:
            if self.plan.scene_ids is not None and sc.sid not in self.plan.scene_ids:
                continue
            t = est_tokens(prompts.script_text(self.plan.script, {sc.sid}))
            if cur and tok + t > self.o.prefix_budget_tokens:
                out.append(cur)
                cur, tok = set(), 0
            cur.add(sc.sid)
            tok += t
        if cur:
            out.append(cur)
        return out

    # -- one unit's answer
    def judge(self, u: Unit, text: str) -> tuple[str, list[str]]:
        p = protect(u.source)
        restored, problems = restore(normalize(text.replace("\r\n", "\n")), p.codes)
        problems += check_unit(u, restored, self.lang, self.glossary, self.name_width)
        return restored, problems

    def translate_batch(self, batch: list[Unit], history: list) -> None:
        titles = list(dict.fromkeys(self.plan.scene_of[u.uid] for u in batch))
        memory = self._memory(batch)
        prev = history[-self.o.previous_units:]
        try:
            data = self.call(prompts.translate_request(self.lang, batch, titles, prev, memory),
                             prompts.TRANSLATION_SCHEMA, purpose="translate")
        except ProviderError as e:
            if not e.refusal:
                raise
            if len(batch) > 1:
                half = len(batch) // 2
                self.translate_batch(batch[:half], history)
                self.translate_batch(batch[half:], history)
                return
            self.cache.entries[_key(batch[0])] = {"p": "", "t": "", "problems": ["the model declined this line"]}
            return
        best: dict[str, tuple[str, str, list[str]]] = {}   # uid -> (protected, restored, problems)
        self._absorb(batch, data, best)
        for _ in range(self.o.max_retries):
            bad = [u for u in batch if best.get(u.uid, ("", "", ["missing"]))[2]]
            if not bad:
                break
            items = [(u, best.get(u.uid, ("", "", []))[0], best.get(u.uid, ("", "", ["no translation given"]))[2])
                     for u in bad]
            try:
                data = self.call(prompts.retry_request(self.lang, items), prompts.TRANSLATION_SCHEMA,
                                 purpose="retry")
            except ProviderError as e:
                if not e.refusal:
                    raise
                break
            self._absorb(bad, data, best)
        if self.o.review:
            items = [(u, best[u.uid][0]) for u in batch if u.uid in best]
            if items:
                try:
                    data = self.call(prompts.review_request(self.lang, items, titles), prompts.TRANSLATION_SCHEMA,
                                     purpose="review")
                    self._absorb(batch, data, best, review=True)
                except ProviderError as e:
                    if not e.refusal:
                        raise
        for u in batch:
            if u.uid in best:
                p, t, probs = best[u.uid]
                self.cache.entries[_key(u)] = {"p": p, "t": t, "problems": probs}
                history.append((u, p))
            else:
                self.cache.entries[_key(u)] = {"p": "", "t": "", "problems": ["no translation came back"]}

    def _absorb(self, units: list[Unit], data: dict, best: dict, review: bool = False) -> None:
        by_id = {u.uid: u for u in units}
        for item in data.get("translations", []) if isinstance(data, dict) else []:
            if not isinstance(item, dict):
                continue
            u = by_id.get(str(item.get("id", "")).strip("[] "))
            text = item.get("text")
            if u is None or not isinstance(text, str):
                continue
            restored, problems = self.judge(u, text)
            old = best.get(u.uid)
            # keep the attempt with fewest problems; a reviewer fix may not add problems
            if old is None or len(problems) < len(old[2]) or (review and len(problems) <= len(old[2])):
                best[u.uid] = (text, restored, problems)

    def _memory(self, batch: list[Unit]) -> list[tuple[str, str]]:
        text = "\n".join(u.source for u in batch)
        out = [(s, t) for s, t in self.glossary if s in text]
        for k, e in self.cache.entries.items():
            src = k.split("\x1f", 2)[2]
            if e.get("t") and 3 <= len(src) <= 24 and "\n" not in src and src in text and (src, e["t"]) not in out:
                out.append((src, e["t"]))
            if len(out) >= 60:
                break
        return out


def _language_dir_name(lang: TargetLanguage) -> str:
    return lang.folder


def translate_game(game, language: Union[str, TargetLanguage], provider: Provider,
                   progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None, lib=None,
                   options: Optional[Options] = None) -> TranslationResult:
    """Translate the whole game into ``language`` and install it as ``Language/<Name>/``.

    ``game``: a library ``GameRecord`` or id (with ``lib``; the library is refreshed so sync/export include the
    translation) or a game folder ``Path``. Raises ``Cancelled`` (finished parts are kept for the next run),
    ``ProviderError`` (plain message), ``UnsupportedLanguageError``.
    """
    options = options or Options()
    lang = target_language(language) if isinstance(language, str) else language
    rep = Reporter(progress)
    rep(0.0, "Reading the game's text…")
    gdir, cache_file, gid = _resolve(game, lib, lang, options)
    script = extract(gdir, options.codepage)
    plan = _plan(script, options)
    cache = _Cache(cache_file)
    run = _Run(plan, lang, provider, cache, options, rep, cancel)
    run.bible()

    pending_total = sum(1 for u in plan.work if _key(u) not in cache.entries) or 1
    history: list = []
    batch: list[Unit] = []
    done = 0
    batch_costs: list[tuple[int, float]] = []   # (lines, cost) per finished batch
    projection: Optional[Projection] = None

    def project() -> Projection:
        # the first batch also pays the one-time prefix write, so the rate comes from the later ones
        later = batch_costs[1:]
        rate = None
        if len(batch_costs) >= PROJECTION_MIN_BATCHES and sum(n for n, _ in later):
            rate = sum(c for _, c in later) / sum(n for n, _ in later)
        spent = run.usage.cost_usd()
        spent_total = Usage.from_dict(cache.data.get("usage")).cost_usd()
        left = max(pending_total - done, 0)
        return Projection(done, left, spent, spent_total, rate,
                          None if rate is None else spent_total + left * rate,
                          None if rate is None else spent + left * rate)

    def flush() -> None:
        nonlocal batch, done, projection
        if not batch:
            return
        msg = f"Translating… {done} of {pending_total} lines"
        rep(0.1 + 0.85 * done / pending_total, ProgressText(msg, projection))
        before = run.usage.cost_usd()
        run.translate_batch(batch, history)
        cache.save()
        done += len(batch)
        batch_costs.append((len(batch), run.usage.cost_usd() - before))
        batch = []
        projection = project()
        run.projection = projection
        if options.on_projection is not None:
            options.on_projection(projection)

    chars = 0
    for u in plan.work:
        e = cache.entries.get(_key(u))
        if e is not None:
            if e.get("p"):
                history.append((u, e["p"]))
            continue
        if batch and (chars + len(u.source) > options.batch_chars or len(batch) >= options.batch_units):
            flush()
            chars = 0
        batch.append(u)
        chars += len(u.source)
    flush()

    rep(0.96, "Writing the language files…")
    result = _write(plan, lang, cache, gdir, options, run.usage)
    if options.pin_encoding and script.encoding_source == "detected" and script.codepage == 932:
        result.encoding_pinned = pin_encoding(gdir, script.codepage)
    if lib is not None and gid is not None:
        lib.refresh(gid)
    rep(1.0, "Translation installed.")
    return result


def _write(plan: _Plan, lang: TargetLanguage, cache: _Cache, gdir: Path, options: Options,
           usage: Usage) -> TranslationResult:
    files: dict[str, list[po.PoEntry]] = {}
    translated = kept = 0
    problems: list[str] = []
    for k, units in plan.groups.items():
        e = cache.entries.get(k) or {}
        t = e.get("t", "")
        if t and t != units[0].source:
            translated += 1
        else:
            kept += 1
        if e.get("problems"):
            problems.append(f"{units[0].where}: " + "; ".join(e["problems"]))
        for u in units:
            notes = [u.where] + ([f"face {u.face}"] if u.face else [])
            files.setdefault(u.file, []).append(po.PoEntry(u.context, u.source, t, notes))
    rendered = {name: po.render_po(entries, title=gdir.name, code=lang.code) for name, entries in files.items()}
    desc = options.description or "Automatic translation (RPG Pocket)"
    folder = po.write_language(gdir, _language_dir_name(lang), rendered,
                               po.render_meta(lang.native, lang.code, desc))
    total = Usage.from_dict(cache.data.get("usage"))
    return TranslationResult(lang, folder, sorted(rendered), len(plan.groups), translated, kept, problems, usage,
                             total, usage.cost_usd(), plan.script.codepage, False)


def list_translations(game, lib=None) -> list[po.InstalledTranslation]:
    """Language packs installed in the game (ours and hand-made ones)."""
    gid = _game_id(game) if lib is not None else None
    return po.list_translations(lib.game_dir(gid) if gid else Path(game))


def remove_translation(game, folder: str, lib=None) -> None:
    """Delete ``Language/<folder>`` (and refresh the library entry)."""
    import shutil
    gid = _game_id(game) if lib is not None else None
    gdir = lib.game_dir(gid) if gid else Path(game)
    root = po.language_root(gdir)
    target = root / folder if root else None
    if not target or not target.is_dir() or target.resolve().parent != root.resolve():
        raise RPGPocketError("That translation isn't there any more.")
    shutil.rmtree(target)
    if root and not any(root.iterdir()):
        root.rmdir()
    if gid is not None:
        lib.refresh(gid)
