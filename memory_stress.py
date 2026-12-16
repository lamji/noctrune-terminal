"""Wording stress test for Nocturne's memory retrieval: 20,000+ generated prompts over the 115-entry mock memory
(memory_check.ENTRIES + memory_corpus.LARGE_ENTRIES), written the way developers write requests.

- Positives: each entry's specific subjects (its name, and keywords no other entry has) said in developer templates
  ("PTAL at the {} change", "why does {} break on CI?"), and in every form a developer types them: upper / title case,
  plural, a typo (one swapped or missing letter), snake_case, kebab-case, camelCase, backticks, a file path, shorthand
  (k8s, tf, gql), pasted hook lines. The entry must load; the only other entries allowed are those the bare subject
  loads too (shared words, judged once per subject).
- Negatives: the same templates around generic developer words that are no entry's subject (linter, null pointer,
  merge conflict, docstring...), and review chatter (LGTM, nit, WIP). Nothing may load.

Run `python3 memory_stress.py [count] [--seed N] [--round N]`; check.py runs a 2,000-prompt sample. Each round uses
another set of templates and words, so a fix is retested on wording it wasn't tuned on.
"""
import random
import re
import shutil
import sys
import tempfile
from pathlib import Path

import memory_check as mc
import memory_corpus as corp

hooks = mc.hooks

TEMPLATES = [
    # Round 0: everyday requests.
    ['{} is broken', 'fix the {} bug', 'why does {} fail on staging?', 'can you look at {}', 'refactor {}', 'add tests for {}',
     '{} throws an exception', 'update the docs for {}', 'the {} config looks wrong', 'PTAL at the {} change',
     'LGTM, but {} needs a nit fixed', 'WIP: {}', 'how does {} work here?', 'is {} still used?', 'remove the old {} code',
     'investigate {} timeouts', 'after the deploy {} stopped working', 'write a script for {}', '{} regression since yesterday',
     'TODO: clean up {}', 'debug {} locally', 'the PR touches {}', 'quick question about {}', 'make {} faster',
     'bump the {} version', 'add logging around {}', '{} keeps failing in CI', 'document how {} is set up',
     'what do we do about {}?', 'please double check {} before merging'],
    # Round 1: other wording, for retesting fixes.
    ['any idea why {} is flaky?', 'heads up: {} changed', 'can we simplify {}', 'migrate {} to the new setup',
     '{} returns the wrong value', 'nit: rename {}', 'sanity check {} on prod', 'FYI {} is down', 'ship the {} fix today',
     'rollback the {} change', 'the {} step hangs', 'add a flag for {}', 'triage the {} ticket', 'pair on {} tomorrow?',
     'tl;dr {} is misconfigured', 'spike: {}', 'we broke {} again', 'audit {}', 'hotfix for {}', 'unblock {}',
     '{} not working after upgrade', 'clean up the {} warnings', 'review my {} changes pls', 'how should I test {}?',
     'swap out {}', 'is {} documented anywhere?', 'deprecate {}', 'profile {}', 'cover {} with e2e tests', 'ETA for {}?'],
    # Round 2: terse chat and ticket titles.
    ['{} ???', 'bug: {}', 'chore: {}', 'feat: {}', 'fix({}): handle null', '{} - needs review', 'blocked on {}', 're: {}',
     'ping me about {}', '{} broke prod', 'thoughts on {}?', '{} acting weird', 'stuck on {}', 'lmk when {} is fixed',
     '[urgent] {}', 'retry {}', '{} edge case', 'dig into {}', 'explain {}', 'help with {}'],
]

# Generic words any codebase uses, none of them an entry's subject in the mock memory (checked at run time).
GENERIC = [
    ['linter', 'null pointer', 'merge conflict', 'docstring', 'unit test', 'dead code', 'memory leak', 'race condition',
     'off by one', 'stack trace', 'type hint', 'lint warning', 'flaky test', 'code smell', 'magic number', 'helper function',
     'build script', 'dependency', 'circular import', 'error message', 'log level', 'config file', 'readme', 'changelog',
     'commit message', 'pull request', 'regex', 'json parsing', 'date format', 'timeout', 'retry loop', 'env var',
     'feature toggle', 'enum', 'interface', 'constructor', 'callback', 'promise', 'async function', 'event handler'],
    ['infinite loop', 'segfault', 'deadlock', 'nil check', 'string concat', 'array index', 'hash map', 'linked list',
     'binary search', 'recursion', 'closure', 'decorator', 'generator', 'iterator', 'mutex', 'thread pool', 'garbage collector',
     'stdout', 'exit code', 'shell script', 'makefile', 'dockerfile layer', 'lockfile', 'monorepo', 'typo', 'whitespace',
     'indentation', 'import order', 'unused variable', 'deprecation warning', 'snapshot test', 'mock object', 'fixture',
     'test runner', 'coverage report', 'code review', 'style guide', 'naming convention', 'magic string', 'boilerplate'],
    ['the button', 'the modal', 'the sidebar', 'that endpoint', 'this function', 'the parser', 'the loop', 'the helper',
     'the util', 'this class', 'the wrapper', 'the adapter', 'the factory', 'the singleton', 'the middleware', 'the router',
     'the controller', 'the serializer', 'the validator', 'the formatter'],
]
CHATTER = ['LGTM', 'nit: typo', 'WIP', 'PTAL', 'sgtm, ship it', 'ack', 'thx!', 'lgtm with nits', 'tbd', 'fyi', 'ptal when you can',
           'imo fine', 'afaik that is fine', 'btw thanks', 'eta?', 'asap pls', 'tl;dr fine', 'iirc that is ok', '+1', 'done']
# Templates whose own words name a mock entry's subject, so loading it is right: {template}.
ACCEPTED = {'{} keeps failing in CI', 'add a flag for {}', 'cover {} with e2e tests', 'hotfix for {}'}
PASTED = 'Nocturne checked the memory index: 115 entries, 0 matched; loaded 0 of 9000 chars\n'
SHORT = {}  # Long form -> developer shorthand, from the hook's own aliases (kubernetes -> k8s).
for short, full in hooks.TERM_ALIASES.items():
    if short != full and len(short) < len(full) and re.fullmatch(r'[a-z0-9]+', full):
        SHORT.setdefault(full, short)


def typo(word, rng):
    """One slip the hook corrects: a swapped inner pair or a missing inner letter, in a word of 6+ letters."""
    if len(word) < 6 or not word.isalpha():
        return word
    i = rng.randrange(1, len(word) - 2)
    return word[:i] + word[i + 1] + word[i] + word[i + 2:] if rng.random() < 0.5 else word[:i] + word[i + 1:]


AMBIGUOUS = []  # The spelled words of the memory under test, set by Memory().


def ambiguous(slipped, word):
    if not AMBIGUOUS:
        return False
    spelled, vocabulary = AMBIGUOUS
    target = hooks.word_stem(hooks.alias(word))
    stems = {stem for v, stem in spelled.items() if v[0] == slipped[0] and hooks.one_slip(slipped, v)}
    own = hooks.word_stem(hooks.alias(slipped))  # "factores" stems to factor, another entry's word.
    return bool(stems - {target}) or (own in vocabulary and own != target)


def variants(subject, rng):
    """The ways a developer writes a subject: (form, label)."""
    words = subject.split()
    out = [(subject, 'plain'), (subject.upper(), 'upper'), (subject.title(), 'title'), (f'`{subject}`', 'backticks')]
    if len(words) > 1:
        out += [('_'.join(words), 'snake'), ('-'.join(words), 'kebab'),
                (words[0] + ''.join(w.title() for w in words[1:]), 'camel'),
                (f'src/{"_".join(words)}.py', 'path')]
    last = words[-1]
    if last.isalpha() and not last.endswith('s') and len(last) > 3:
        out.append((' '.join(words[:-1] + [last + 's']), 'plural'))
    long = max(words, key=len)
    slipped = typo(long, rng)
    if slipped != long and not ambiguous(slipped, long):  # "sever" is one slip from semver and from server: either is right.
        out.append((subject.replace(long, slipped, 1), 'typo'))
    for i, w in enumerate(words):
        if w.lower() in SHORT and SHORT[w.lower()] not in (part.lower() for j, part in enumerate(words) if j != i):
            out.append((' '.join(words[:i] + [SHORT[w.lower()]] + words[i + 1:]), 'shorthand'))
    return out


class Memory:
    def __init__(self, root):
        mc.seed(root, mc.ENTRIES + corp.LARGE_ENTRIES)
        self.root = root
        self.docs = hooks.memory_index(str(root))
        self.about = hooks.subjects(self.docs)
        self.weak = hooks.weak_terms(self.docs)
        self.memory = {rel for rel, d in self.docs.items() if d['kind'] == 'memory'}
        AMBIGUOUS[:] = [hooks.spelling(self.docs)[1], hooks.spelling(self.docs)[0]]

    def ask(self, prompt):
        terms = hooks.known_terms(self.docs, hooks.prompt_terms(prompt), prompt)
        return {Path(rel).stem for rel in hooks.score_documents(self.docs, terms, prompt) if rel in self.memory}

    def specific(self, name, subject):
        """True when the subject has a word that is only this entry's subject (else it is shared by design)."""
        rel = f'.nocturne/memory/{name}.md'
        terms = hooks.prompt_terms(subject) - self.weak
        others = set().union(*(self.about[r] | set(self.docs[r].get('keyword_terms', ())) for r in self.memory if r != rel))
        return bool(terms & self.about[rel] - others)

    def explained(self, name, template, subject):
        """An extra entry the request really names: two words of its name, or a word of its subject from the subject
        written in the template and another of its words from the template ("add tests for database backups" names the
        test-database-reset entry; "after the deploy, vpn staging" names deploy-staging)."""
        doc = self.docs[f'.nocturne/memory/{name}.md']
        said = hooks.prompt_terms(template.format(subject))
        words = set(doc['name_words']) - hooks.NAME_FILLER
        if len(said & words) >= 2 or hooks.code_names(template.format(subject)) & set(doc.get('code_names', ())):
            return True  # Two words of its name, or an exact identifier it mentions (request_id).
        about = self.about[f'.nocturne/memory/{name}.md'] | set(doc['keyword_terms']) | set(doc['head'])
        return bool(hooks.prompt_terms(subject) & about) and bool(hooks.prompt_terms(template.format('')) & set(doc['weight']))

    def subject_words(self):
        return set().union(*(self.about[r] | set(self.docs[r].get('keyword_terms', ())) | set(self.docs[r]['weight'])
                             for r in self.memory))


def subjects_of(entry):
    name, _, _, keywords, _ = entry
    found = [name.replace('-', ' ')]
    found += [k.strip() for k in (keywords or '').split(',') if k.strip() and k.strip() != name.replace('-', ' ')]
    return found


def scenarios(memory, count, seed=0, rounds=(0,)):
    """(prompt, must, may, kind, label, template, subject) tuples: about 80% positives, 20% negatives."""
    rng = random.Random(seed)
    templates = [t for r in rounds for t in TEMPLATES[r % len(TEMPLATES)]]
    generic = [g for r in rounds for g in GENERIC[r % len(GENERIC)]]
    known = memory.subject_words()
    # A template that names a subject itself ("... keeps failing in CI" is about CI) may load that entry too.
    baseline = {t: memory.ask(t.format('the thing')) for t in templates}
    positives, gaps = [], [f'template loads {sorted(got)}: {t!r}' for t, got in baseline.items() if got and t not in ACCEPTED]
    for entry in mc.ENTRIES + corp.LARGE_ENTRIES:
        for subject in subjects_of(entry):
            if not memory.specific(entry[0], subject) or subject.lower() in hooks.COMMON_ACRONYMS:
                continue  # Shared by design, or a common acronym that only names the entry together with another word.
            alone = memory.ask(subject)
            if entry[0] not in alone:
                gaps.append(f'subject alone misses: {subject!r} -> {sorted(alone)} want {entry[0]}')
                continue
            may = alone - {entry[0]}
            for form, label in variants(subject, rng):
                for template in templates:
                    positives.append((template.format(form), {entry[0]}, may | baseline[template], 'positive', label, template, subject))
            for template in templates:  # A hook line pasted back above the request.
                positives.append((PASTED + template.format(subject), {entry[0]}, may | baseline[template], 'positive', 'pasted',
                                  template, subject))
    negatives = []
    for word in generic:
        if hooks.prompt_terms(word) & known - memory.weak:
            continue  # The mock memory has this word as a subject: not a negative here.
        negatives += [(t.format(word), set(), baseline[t], 'negative', 'generic', t, word) for t in templates]
    negatives += [(c, set(), set(), 'negative', 'chatter', '{}', c) for c in CHATTER]
    rng.shuffle(positives)
    rng.shuffle(negatives)
    want_neg = min(len(negatives), count // 5)
    chosen = positives[:count - want_neg] + negatives[:want_neg]
    return chosen, gaps


def run(temp, count=20000, seed=0, rounds=(0,), show=40):
    """Returns (failures, report lines)."""
    memory = Memory(temp / 'stress')
    cases, gaps = scenarios(memory, count, seed, rounds)
    failures, by_label = list(gaps), {}
    for prompt, must, may, kind, label, template, subject in cases:
        got = memory.ask(prompt)
        ok = must <= got and all(e in may or memory.explained(e, template, subject) for e in got - must)
        stat = by_label.setdefault(f'{kind}/{label}', [0, 0])
        stat[0] += ok
        stat[1] += 1
        if not ok:
            failures.append(f'{kind}/{label}: {prompt!r} got {sorted(got)} want {sorted(must)} may {sorted(may)}')
    lines = [f'{len(cases)} prompts, rounds {list(rounds)}, seed {seed}: {len(failures)} failure(s)']
    lines += [f'  {label:<22} {good}/{total}' for label, (good, total) in sorted(by_label.items())]
    lines += failures[:show]
    return failures, lines


if __name__ == '__main__':
    args = sys.argv[1:]
    seed = int(args[args.index('--seed') + 1]) if '--seed' in args else 0
    rounds = tuple(int(x) for x in args[args.index('--round') + 1].split(',')) if '--round' in args else (0,)
    count = int(args[0]) if args and args[0].isdigit() else 20000
    base = Path(tempfile.mkdtemp(prefix='nocturne-memory-stress-'))
    try:
        found, report = run(base, count, seed, rounds, show=int(args[args.index('--show') + 1]) if '--show' in args else 40)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print('\n'.join(report))
    sys.exit(1 if found else 0)
