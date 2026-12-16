"""Memory retrieval QA for Nocturne's prompt hook (assets/cli/hooks/nocturne_hook.py), no GUI.

A realistic project memory (30 entries, 10 flow reports) whose entries share words on purpose (alert, login, agent,
staging, budget, allocation, typecheck), then 130+ prompts that each say which entries must load and which may; any
other entry is a wrong pull. Then the life cycle (create, update, rename, delete, near-duplicates, rapid edits), scale
(1000 distractor entries), concurrency, damaged files, and the memory upkeep notes.

Run it alone with `python3 memory_check.py`; check.py runs it too. Add a case for every wrong pull seen in a real run.
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOOK = ROOT / 'assets/cli/hooks/nocturne_hook.py'
sys.path.insert(0, str(HOOK.parent))
import nocturne_hook as hooks  # noqa: E402

# name, type, description, keywords, body
ENTRIES = [
    ('google-login', 'environment', 'Google login needs the OAuth client id from backend/.env', 'google, login, oauth, sso',
     'Google sign-in fails with redirect_uri_mismatch when GOOGLE_CLIENT_ID is unset.\nThe login page shows an alert banner when '
     'the OAuth client is missing.\nCheck: open /login and sign in with a test Google account.'),
    ('login-rate-limit', 'fact', 'Login attempts are rate limited to 5 per minute per IP address', 'login, rate limit, throttle, brute force',
     'After 5 failed attempts the API returns 429 for 60 seconds.\nThe counter lives in Valkey, so flushing the cache resets it.'),
    ('api-validation-workflow', 'preference', 'Validate API changes with an authenticated local tenant run, not only unit tests',
     'api, postman, validation, tenant, alert',
     'Run an authenticated request against the local tenant mirror and read the persisted result.\nFor alert producers use the '
     'synthetic POST /api/v1/alerts trigger.\nReport the before and after values.'),
    ('alert-dedupe', 'fact', 'Alert producers dedupe notifications by key for 24 hours', 'alert, dedupe, dedupe key, notification',
     'A second alert with the same dedupe key inside 24 hours is dropped.\nBudget and anomaly alerts both go through this path.'),
    ('budget-alert-thresholds', 'fact', 'Budget alerts fire at 50, 80 and 100 percent of the budget amount', 'budget, threshold, alert, percent',
     'Thresholds are per budget and editable in the budget form.\nForecast alerts are separate and off by default.'),
    ('redis-cache', 'environment', 'Staging uses Valkey on port 6380; Redis is not used locally', 'valkey, redis, cache, staging',
     'Locally there is no cache server; the in-memory cache is used.\nFlush staging with `valkey-cli -p 6380 FLUSHALL` only when asked.'),
    ('local-postgres', 'environment', 'Local PostgreSQL runs natively on port 5544, never in Docker', 'postgres, database, port, docker',
     'Connect with `psql -p 5544 app`.\nMigrations run with `make migrate`.'),
    ('gcp-impersonation', 'environment', 'Local backend ADC setup for GCP service account impersonation', '',
     'Set GOOGLE_APPLICATION_CREDENTIALS to the impersonated ADC file.\nRun `gcloud auth application-default login '
     '--impersonate-service-account=backend@proj.iam.gserviceaccount.com`.'),
    ('deploy-staging', 'fact', 'Staging deploys run from the release branch through Cloud Build', 'deploy, staging, cloud build, release',
     'Merging to release/* triggers Cloud Build.\nProduction deploys need a manual approval.'),
    ('ci-pipeline', 'fact', 'CI runs lint, typecheck and unit tests on every pull request', 'ci, pipeline, lint, typecheck, github actions',
     'The workflow is .github/workflows/ci.yml.\nA red typecheck blocks merging.'),
    ('pr-comment-review', 'preference', 'Address every PR review comment before asking for another review', 'pull request, review, comments',
     'Reply to each comment with the commit that fixes it.\nRun the tests before pushing the fixes.'),
    ('git-flow-branches', 'naming', 'Feature branches start from develop and are named feature/<ticket>', 'git flow, branch, develop, feature branch',
     'Hotfix branches start from main.\nNever commit directly to develop.'),
    ('mvvm-architecture', 'preference', 'Android screens use MVVM with one ViewModel per screen', 'mvvm, viewmodel, android, architecture',
     'Views only observe state; logic lives in the ViewModel.\nRepositories are injected with Hilt.'),
    ('agent-rules', 'fact', 'Global agent rules apply to every project at session start and survive compaction',
     'rules, agent rules, global rules, session start, compaction',
     'Rules are edited from the Rules icon at the top right.\nThey are stored once, not per workspace.'),
    ('notes-feature', 'fact', 'Notes are a Notion-style Agent view group saved as Markdown outside the project',
     'notes, notion, markdown, ctrl+shift+j', 'Paste as note reads the clipboard.\nNotes autosave 500 ms after a change.'),
    ('screenshot-tool', 'fact', 'Lightshot is the built-in screenshot tool; it grabs all monitors', 'lightshot, screenshot, camera, monitor, capture',
     'Ctrl+Shift+S opens it; copy with Enter, save with Ctrl+S.\nNocturne is never hidden for a shot.'),
    ('i18n-translations', 'preference', 'UI strings live in locales/<lang>.json and every string needs a Spanish translation',
     'i18n, translation, locale, spanish', 'Never hard-code user-facing text.\nRun `npm run i18n:check` before a PR.'),
    ('stripe-payments', 'environment', 'Payments use Stripe Checkout in test mode locally, with the CLI forwarding webhooks',
     'stripe, payments, checkout, webhook', 'Run `stripe listen --forward-to localhost:8000/webhooks/stripe`.\nUse card 4242 4242 4242 4242.'),
    ('email-delivery', 'environment', 'Local email delivery is disabled; Mailpit on port 8025 catches all mail', 'email, mailpit, smtp',
     'Budget alert emails show up in Mailpit, not in real inboxes.'),
    ('timezone-dates', 'preference', "Store dates in UTC and render them in the tenant's timezone", 'timezone, utc, dates',
     'Never use naive datetimes in the backend.'),
    ('feature-flags', 'environment', 'Feature flags come from LaunchDarkly and default to off', 'feature flag, launchdarkly, toggle',
     'Local runs read flags from flags.local.json.'),
    ('lite-query-switch', 'fact', 'The lite query switch serves allocation queries from the summary table', 'lite query, allocation, summary table',
     'Toggle it with LITE_QUERY=1.\nCompare results with compareAllocationTotals in the tests.'),
    ('allocation-delete', 'correction', 'Deleting a shared allocation must keep its history rows', 'allocation, delete, history, shared',
     'Use a soft delete (deleted_at); never drop history.\nThe old hard delete lost audit data.'),
    ('typecheck-command', 'correction', 'Run the typecheck with npm run typecheck, never npx tsc directly', 'typecheck, tsc, npm',
     'npx tsc ignores the project references and reports false errors.'),
    ('naming-tiger', 'naming', 'Tiger is the invoicing API', 'tiger, invoicing, invoice api', 'Repository invoice-api; database user app_rw.'),
    ('docker-compose', 'environment', 'Services start with make up, which wraps docker compose', 'docker, compose, make up',
     'Postgres is not in compose; it runs natively.'),
    ('logging-format', 'preference', 'Backend logs are structured JSON with a request_id on every line', 'logging, json logs, request_id',
     'Use logger.bind(request_id=...); never print().'),
    ('user-roles', 'fact', 'Roles are owner, admin and viewer; viewers cannot edit budgets', 'roles, permissions, owner, admin, viewer',
     'Role checks live in backend/auth/roles.py.'),
    ('anomaly-detection', 'fact', 'Anomaly detection runs nightly on cost data and saves anomalies per tenant', 'anomaly, nightly, anomalies',
     'The job is jobs/anomaly_scan.py at 02:00 UTC.'),
    ('websocket-reconnect', 'fact', 'The dashboard websocket reconnects with exponential backoff up to 30 seconds',
     'websocket, reconnect, backoff, dashboard', 'Backoff starts at 1 second and doubles.'),
]

# id, title, sections. Every report also has the template sections real flow reports have.
REPORTS = [
    ('20261001-000001-alert-center', 'Alert Center end-to-end', {'Bell': 'The bell shows the unread alert count.',
                                                                   'Mark as read': 'Marking an alert read updates the count.'}),
    ('20261002-000002-budgets-crud', 'Budgets CRUD', {'Create': 'A budget gets a distribution list.',
                                                       'Distribution list': 'Recipients get the budget alert emails.'}),
    ('20261003-000003-notes-feature', 'Notes feature', {'Opening the Notes group': 'Ctrl+Shift+J opens it.',
                                                         'Paste as note': 'The clipboard is read without blocking.'}),
    ('20261004-000004-screenshot-capture', 'Screenshot capture', {'Portal grab': 'The portal returns a PNG.',
                                                                   'Selection': 'The selection can cross monitors.'}),
    ('20261005-000005-login-flow', 'Login flow', {'Google sign-in': 'The OAuth redirect returns to /login/callback.',
                                                   'Session cookie': 'The session cookie lasts 7 days.'}),
    ('20261006-000006-allocation-delete', 'Allocation delete', {'Soft delete': 'deleted_at is set.', 'History': 'History rows stay.'}),
    ('20261007-000007-deploy-pipeline', 'Deploy pipeline', {'Cloud Build trigger': 'release/* triggers it.', 'Approval': 'Manual.'}),
    ('20261008-000008-agent-rules-hooks', 'Agent rules through hooks', {'Session start': 'Rules are injected.',
                                                                         'Compaction': 'Rules are injected again.'}),
    ('20261009-000009-cache-invalidation', 'Budget cache invalidation', {'Keys': 'budget:<id>:totals', 'Invalidation on edit': 'On save.'}),
    ('20261010-000010-stripe-webhook', 'Stripe webhook', {'Signature check': 'The signing secret is checked.', 'Retries': 'Stripe retries.'}),
]

NONE = ()
# (prompt, memory entries that must load, entries that may load too)
CASES = [
    # A. Each entry by its own subject.
    ('google login fails with redirect_uri_mismatch', {'google-login'}, NONE),
    ('users get 429 after a few login attempts', {'login-rate-limit'}, NONE),
    ('how should I validate the api change?', {'api-validation-workflow'}, NONE),
    ('the same alert was sent twice, dedupe is broken', {'alert-dedupe'}, NONE),
    ('change the budget alert thresholds to 90 percent', {'budget-alert-thresholds'}, NONE),
    ('flush the valkey cache on staging', {'redis-cache'}, NONE),
    ('cannot connect to postgres locally', {'local-postgres'}, NONE),
    ('ADC impersonation is not working', {'gcp-impersonation'}, NONE),
    ('deploy the release to staging', {'deploy-staging'}, NONE),
    ('the ci pipeline is red on lint', {'ci-pipeline'}, NONE),
    ('address the pr review comments', {'pr-comment-review'}, NONE),
    ('what should I name the feature branch?', {'git-flow-branches'}, NONE),
    ('create a new branch called feature/x', {'git-flow-branches'}, NONE),
    ('build the settings screen with mvvm', {'mvvm-architecture'}, NONE),
    ('add a global agent rule that survives compaction', {'agent-rules'}, NONE),
    ('paste a note into the notion style notes', {'notes-feature'}, NONE),
    ('lightshot does not capture the second monitor', {'screenshot-tool'}, NONE),
    ('add the spanish translation for the new button', {'i18n-translations'}, NONE),
    ('stripe webhook returns 400 locally', {'stripe-payments'}, NONE),
    ('where do local emails go, mailpit?', {'email-delivery'}, NONE),
    ('dates show in the wrong timezone', {'timezone-dates'}, NONE),
    ('turn on the launchdarkly flag for exports', {'feature-flags'}, NONE),
    ('enable the lite query switch', {'lite-query-switch'}, NONE),
    ('deleting a shared allocation lost its history', {'allocation-delete'}, NONE),
    ("npx tsc shows errors that the typecheck doesn't", {'typecheck-command'}, NONE),
    ('what is tiger?', {'naming-tiger'}, NONE),
    ('make up fails to start the services', {'docker-compose'}, NONE),
    ('add request_id to the logs', {'logging-format'}, NONE),
    ('can a viewer edit a budget?', {'user-roles'}, NONE),
    ('the nightly anomaly job failed', {'anomaly-detection'}, NONE),
    ('websocket keeps reconnecting too fast', {'websocket-reconnect'}, NONE),
    ('the user rules screen in the top right', {'agent-rules'}, NONE),
    # B. One word, several contexts: the other words of the request pick the context.
    ('test the alert api with postman', {'api-validation-workflow'}, NONE),
    ('the login alert banner does not show', {'google-login'}, NONE),
    ('budget alert emails never arrive locally', {'email-delivery'}, {'budget-alert-thresholds', 'alert-dedupe'}),  # A deduped alert sends no email.
    ('dedupe the budget alerts', {'alert-dedupe'}, {'budget-alert-thresholds'}),
    ('the alert bell unread count is wrong', set(), NONE),
    ('budget distribution list recipients', set(), {'budget-alert-thresholds'}),  # Budget is that entry's domain too.
    ('the login page is blank', set(), NONE),
    ('alert', set(), {'alert-dedupe', 'budget-alert-thresholds'}),
    ('staging is down', set(), {'redis-cache', 'deploy-staging'}),
    ('allocation totals are off', set(), {'lite-query-switch', 'allocation-delete'}),
    ('the typecheck fails', set(), {'typecheck-command', 'ci-pipeline'}),
    ('agent tabs flicker when switching', set(), NONE),
    ('the session list is empty', set(), NONE),
    ('add a new rule to eslint', set(), NONE),
    ('history of this file in git', set(), NONE),
    ('monitor cpu usage of the backend', set(), NONE),
    ('the dashboard is slow', set(), NONE),
    ('percent sign in the format string', set(), NONE),
    ('nightly build failed', set(), NONE),
    ('write a regex for emails', set(), NONE),
    ('owner of this module?', set(), NONE),
    ('google sheets export', set(), {'google-login'}),
    ('release notes for 2.0', set(), {'deploy-staging', 'notes-feature'}),
    # C. Everyday requests: nothing.
    *[(p, set(), NONE) for p in [
        'fix the typo in the readme', 'why is this slow', 'refactor this function', 'explain this error', 'run the build',
        'rename the variable', 'what does this do', 'add a docstring', 'make it faster', 'clean up the code', 'show me the diff',
        'revert my last change', 'format this file', 'add types', 'delete unused imports', 'the page is blank', 'it crashes on start',
        'convert this to async', 'add a loading spinner', 'make the button bigger', 'the modal does not close', 'add pagination',
        'sort the list by date', 'handle the null case', 'add error handling', 'summarize this', 'what is the time complexity',
        'is this secure', 'parse this json', 'set up eslint', 'the test is flaky', 'commit the changes', 'center the div',
        'cache the response', 'write unit tests for this', 'let and const difference', 'installed?', 'ok thanks', 'continue',
        'this is wrong', 'still not working', 'try again', 'it works now', 'go ahead', 'push it', 'any updates?',
        'so this prompts can still retrieve right and correct memris',
        'also check if there are tools in python that coorects grammar and worong speelings, but the correctioness should '
        'based on grmmar. just like waht i type her']],
    # D. Typos still find the entry.
    ('gogle login fails', {'google-login'}, NONE),
    ('lightshto broken', {'screenshot-tool'}, NONE),
    ('valky cache on staging', {'redis-cache'}, NONE),
    ('postgress port', {'local-postgres'}, NONE),
    ('mvvm achitecture for the profile screen', {'mvvm-architecture'}, NONE),
    ('stirpe webhook', {'stripe-payments'}, NONE),
    ('webscoket reconnect', {'websocket-reconnect'}, NONE),
    ('anomoly job failed', {'anomaly-detection'}, NONE),
    ('timezoen bug in reports', {'timezone-dates'}, NONE),
    ('launchdarkley flag', {'feature-flags'}, NONE),
    ('allocaton delete history', {'allocation-delete'}, NONE),
    ('typechek with npx tsc', {'typecheck-command'}, NONE),
    ('deply to staging from release', {'deploy-staging'}, NONE),
    ('translaton for spanish', {'i18n-translations'}, NONE),
    ('notse group', {'notes-feature'}, NONE),
    ('screnshot of the notes page is blank', {'notes-feature'}, NONE),
    ('impersonaton ADC', {'gcp-impersonation'}, NONE),
    # E. Pasted noise.
    ('↳ Hook · Nocturne checked the memory index: 30 entries, 1 matched (notes-feature.md); loaded 1.1k of 9k chars\nfix the typo',
     set(), NONE),
    ('[Image #4] the alert bell shows 0', set(), NONE),
    ('Relevant to this request: .nocturne/memory/notes-feature.md\nwhy did it load that?', set(), NONE),
    ('Memory: updated redis-cache.md\nok and now rename the variable', set(), NONE),
    ('Traceback (most recent call last):\n  File "backend/alerts/service.py", line 42, in send\nKeyError: \'dedupe_key\'',
     {'alert-dedupe'}, NONE),
    ('• Ran npm run typecheck\n  └ error TS2322\nwhy?', {'typecheck-command'}, {'ci-pipeline'}),
    ('in top right, add another icon for agent rules not isolated each workspace. user can add rules there. if user add rule '
     'like always usse MVVM approach. it should apply in all projects in everys ession start via hooks and usrvive in comapction '
     'via hooks', {'agent-rules'}, {'mvvm-architecture'}),
    # F. Several subjects in one request.
    ('deploy to staging and then flush the valkey cache', {'deploy-staging', 'redis-cache'}, NONE),
    ('add a spanish translation and a launchdarkly flag for the export button', {'i18n-translations', 'feature-flags'}, NONE),
    ('google login works but users hit the login rate limit after 5 attempts', {'google-login', 'login-rate-limit'}, NONE),
    ('run the typecheck with npm and fix the ci lint', {'typecheck-command', 'ci-pipeline'}, NONE),
    ('stripe webhook emails should show in mailpit', {'stripe-payments', 'email-delivery'}, NONE),
    ('viewer role cannot change budget alert thresholds', {'user-roles', 'budget-alert-thresholds'}, NONE),
    ('soft delete the shared allocation and keep history; check the lite query switch too', {'allocation-delete', 'lite-query-switch'}, NONE),
    ('postgres runs natively, not in docker compose', {'local-postgres', 'docker-compose'}, NONE),
    # G. Code identifiers.
    ('compareAllocationTotals returns different numbers', {'lite-query-switch'}, NONE),
    ('LITE_QUERY=1 is ignored', {'lite-query-switch'}, NONE),
    ('where is jobs/anomaly_scan.py', {'anomaly-detection'}, NONE),
    ('GOOGLE_CLIENT_ID is unset', {'google-login'}, NONE),
    ('stripe listen --forward-to fails', {'stripe-payments'}, NONE),
    ('valkey-cli FLUSHALL', {'redis-cache'}, NONE),
    ('redirect_uri_mismatch again', {'google-login'}, NONE),
    # H. A blind set: written before running, scored 56/60 on its first run; the four misses were fixed (a stem that
    # became the stopword "local", the dev alias, ctrl+shift+j split into words, API counted as a specific acronym).

    ('oauth redirect broken on google sign in', {'google-login'}, NONE), ('brute force protection on the login form', {'login-rate-limit'}, NONE),
    ('postman collection for the tenant api', {'api-validation-workflow'}, NONE), ('why was my second alert dropped?', {'alert-dedupe'}, NONE),
    ("budget threshold at 80 percent didn't fire", {'budget-alert-thresholds'}, NONE), ('is redis used locally?', {'redis-cache'}, NONE),
    ('psql connection refused on 5544', {'local-postgres'}, NONE), ('gcloud impersonate service account error', {'gcp-impersonation'}, NONE),
    ('cloud build trigger for staging', {'deploy-staging'}, NONE), ('github actions workflow failing on lint', {'ci-pipeline'}, NONE),
    ('reply to each review comment', {'pr-comment-review'}, NONE), ('hotfix branch from main', {'git-flow-branches'}, NONE),
    ('where should the viewmodel logic go', {'mvvm-architecture'}, NONE), ('rules should survive compaction', {'agent-rules'}, NONE),
    ('ctrl+shift+j does nothing', {'notes-feature'}, NONE), ('camera button screenshot is black', {'screenshot-tool'}, NONE),
    ('locale file for french', {'i18n-translations'}, NONE), ('test card for stripe checkout', {'stripe-payments'}, NONE),
    ('smtp settings for local dev', {'email-delivery'}, NONE), ('store timestamps in utc', {'timezone-dates'}, NONE),
    ('flags.local.json is ignored', {'feature-flags'}, NONE), ('summary table for the lite query', {'lite-query-switch'}, NONE),
    ('soft delete with deleted_at', {'allocation-delete'}, NONE), ('tsc reports false errors', {'typecheck-command'}, NONE),
    ('invoice api repository name', {'naming-tiger'}, NONE), ("docker compose services won't start", {'docker-compose'}, NONE),
    ('structured json logs', {'logging-format'}, NONE), ('admin vs owner permissions', {'user-roles'}, NONE),
    ('anomaly_scan.py runs at 2am', {'anomaly-detection'}, NONE), ('exponential backoff on reconnect', {'websocket-reconnect'}, NONE),
    ('dashboard websocket drops every minute', {'websocket-reconnect'}, NONE),
    ("ctrl+c doesn't copy in the terminal", set(), NONE), ('the google font looks wrong', set(), {'google-login'}), ('rate this answer', set(), NONE),
    ('add a limit to the query', set(), NONE), ('approve the plan', set(), NONE), ('make the screen responsive', set(), NONE),
    ('check the cost of this change', set(), NONE), ('use a dedicated branch for experiments', set(), {'git-flow-branches'}),
    ('rename the session', set(), NONE), ('why does the agent keep asking for approval', set(), NONE), ('open the settings page', set(), NONE),
    ('update the readme with install steps', set(), NONE), ('add a toggle for dark mode', set(), NONE), ('fix the off by one in the loop', set(), NONE),
    ('the backend returns html instead of json', set(), NONE), ('add an index to the users table', set(), NONE),
    ('explain the release process', set(), {'deploy-staging'}), ('write a migration for the new column', set(), {'local-postgres'}),
    ('how do I run the app locally', {'docker-compose'}, NONE),  # Asked 2026-12-16: a run question loads how to start it.
    ('how do I run the tests', set(), NONE), ('run the migrations again', set(), {'local-postgres'}),
    ('upgrade react to 19', set(), NONE), ('the export csv is empty', set(), NONE),
    ('rotate the api keys', set(), NONE), ('the second monitor is black', set(), {'screenshot-tool'}), ('notification sound is too loud', set(), NONE),
    ('translate this error message', set(), {'i18n-translations'}), ('schedule a nightly backup', set(), NONE),
    ('add percent formatting to the chart', set(), NONE), ('who owns the payments module', set(), {'stripe-payments'}),
    ('users complain about slow login', set(), {'google-login', 'login-rate-limit'}),
]

# (prompt, reports that must be pointed to, reports that may)
REPORT_CASES = [
    ('the alert bell unread count is wrong', {'alert-center'}, NONE),
    ('[Image #4] the alert bell shows 0', {'alert-center'}, NONE),
    ('budget distribution list recipients', {'budgets-crud'}, NONE),
    ('the login page is blank', {'login-flow'}, NONE),
    ('notion style notes', {'notes-feature'}, NONE),
    ('budget cache invalidation on edit', {'cache-invalidation'}, {'budgets-crud'}),
    ('agent rules at session start', {'agent-rules-hooks'}, NONE),
    ('fix the typo in the readme', set(), NONE),
    ('the test is flaky', set(), NONE),
]


def seed(root, entries=ENTRIES, reports=REPORTS):
    memory, flows = root / '.nocturne/memory', root / '.nocturne/reports'
    memory.mkdir(parents=True, exist_ok=True)
    flows.mkdir(parents=True, exist_ok=True)
    for name, kind, description, keywords, body in entries:
        (memory / f'{name}.md').write_text(f'---\nname: {name}\ndescription: {description}\ntype: {kind}\n'
                                           + (f'keywords: {keywords}\n' if keywords else '') + f'---\n\n{body}\n')
    for rid, title, sections in reports:
        text = (f'---\nid: {rid}\nsession: s1\ntitle: {title}\n---\n# {title}\n\n## Request\nThe user asked about {title.lower()}.\n\n'
                '## Trigger Point\n`backend/main.py:1`\n\n## Flow\n')
        text += ''.join(f'\n### {heading}\n{body} (`backend/{rid[16:]}.py:{i + 10}`)\n' for i, (heading, body) in enumerate(sections.items()))
        (flows / f'{rid}.md').write_text(text)


def retrieve(root, prompt):
    info = hooks.memory_context(str(root), prompt=prompt)[1]
    return {Path(x).stem for x in info['relevant']}, {Path(x).stem[16:] for x in info['reports']}


def judge(got, must, may):
    return must <= got <= (set(must) | set(may))


def run(temp):
    """All checks; returns the failures (an empty list when everything passes)."""
    failures = []

    def check(ok, label, detail=''):
        if not ok:
            failures.append(f'{label} {detail}'.strip())

    close = hooks.fuzzy_matches('yperframes', ['hyperframes', 'hyperframe', 'postgres'])
    check(close and close[0][0] == 'hyperframes' and close[0][1] >= 0.80,
          'fuzzy helper: returns closest current-index spelling at 80 percent', f'got {close}')
    check(not hooks.fuzzy_matches('post', ['posts']), 'fuzzy helper: short words stay exact')

    project = temp / 'project'
    seed(project)
    for prompt, must, may in CASES:
        got, _ = retrieve(project, prompt)
        check(judge(got, must, may), f'memory {prompt[:70]!r}', f'got {sorted(got)} want {sorted(must)} may {sorted(may)}')
    for prompt, must, may in REPORT_CASES:
        _, got = retrieve(project, prompt)
        check(judge(got, must, may), f'reports {prompt[:70]!r}', f'got {sorted(got)} want {sorted(must)} may {sorted(may)}')
    variants = temp / 'word-variants'
    variant_entries = [
        ('hyperframes-pipeline', 'fact', 'Build explainer videos with HyperFrames', 'hyperframes, gsap, pipeline',
         'Use word timings and render the HyperFrames composition.'),
        ('full-screen-explainer-layout', 'fact', 'The full-screen explainer uses HyperFrames', 'hyperframes, layout, mobile',
         'Keep important elements within the frame.'),
        ('post-pipeline', 'fact', 'The post pipeline publishes content', 'posts, publishing, social',
         'Publish posts to the social channel.'),
    ]
    variant_entries.extend((f'generic-pipeline-{i:02d}', 'fact', f'Routine pipeline for service {i:02d}', '',
                            f'This generic pipeline handles service {i:02d}.') for i in range(17))
    seed(variants, variant_entries, [])
    for prompt in ('hyperframe', 'HyperFrames', 'hyperfrmes', 'hyperframse', 'yperframes'):
        got, _ = retrieve(variants, prompt)
        check('hyperframes-pipeline' in got, f'word variants: HyperFrames matches for {prompt!r}', f'got {sorted(got)}')
    report_variants = temp / 'report-word-variants'
    seed(report_variants, [('unrelated-memory', 'fact', 'Unrelated setup note', 'setup', 'Use the standard setup.')],
         [('20261011-000011-hyperframes-video', 'HyperFrames video pipeline',
                                {'Render': 'Render the HyperFrames video.'})])
    check(retrieve(report_variants, 'HyperFrames')[1] == {'hyperframes-video'},
          'word variants: a case-insensitive project term points to its report')
    for prompt in ('post', 'posts', 'POST'):
        got, _ = retrieve(variants, prompt)
        check('post-pipeline' in got, f'word variants: posts match for {prompt!r}', f'got {sorted(got)}')
    contents = (project / '.nocturne/index/CONTENTS.md').read_text()
    check(all(f'`{name}.md`' in contents or f'{name}.md' in contents for name, *_ in ENTRIES), 'contents lists every entry')
    check('- **alert' in contents and 'in Alert Center end-to-end' in contents and 'in alert-dedupe (memory)' in contents, 'contents index groups alert by context', contents[-1500:])

    # Life cycle: created, updated, renamed, deleted entries are seen at once, through the real hook command.
    life = temp / 'life'
    seed(life, [], [])
    entry = life / '.nocturne/memory/kafka-topics.md'

    def hook_prompt(prompt, root=life, session='qa'):
        env = dict(os.environ, NOCTURNE_PROJECT=str(root), NOCTURNE_CLI_DIR=str(temp / 'cli'), NOCTURNE_TOOLS=str(temp / 'tools.json'),
                   CODEX_HOME=str(temp / 'codex'))
        out = subprocess.run([sys.executable, str(HOOK), 'prompt', 'codex'], input=json.dumps(
            {'hook_event_name': 'UserPromptSubmit', 'session_id': session, 'cwd': str(root), 'prompt': prompt}),
            capture_output=True, text=True, env=env, timeout=30)
        return json.loads(out.stdout or '{}'), out

    # A real run (DF, 2026-10-21): "is the number correct from big query? check the token…" loaded only the token entry,
    # though memory said how to reach BigQuery locally (an entry about GCP impersonation that mentions BigQuery), so the
    # agent improvised the wrong check; the follow-up "cg=heck the memory on how to do it" loaded nothing; and a long
    # pasted ticket crashed the hook on a lone "s" (IndexError in suffix_stem).
    real = temp / 'bigquery-run'
    seed(real, [
        ('local-gcp-impersonation', 'environment', 'Local backend ADC setup for GCP service account impersonation',
         '[adc, impersonation, gcp, backend, credentials]',
         'Set GOOGLE_APPLICATION_CREDENTIALS in the ignored backend .env. This source obtained a target token and read\n'
         'BigQuery dataset metadata. Preserve the tenant connection\'s existing target.'),
        ('backend-local-credential-ignore', 'fact', 'Local API tests use the ignored .env.credentials file for login credentials and a reusable token.',
         'credentials, login, password, token, api, testing, gitignore', 'Save the token as token= in that file and reuse it while valid.'),
        ('api-validation-workflow', 'preference', "Validate API changes with an authenticated local tenant run and compare the persisted result with the UI's exact query",
         'api, postman, manual, test, validation, tenant, alert', 'Test every affected endpoint against the local tenant mirror.'),
        ('contract-management-summary', 'fact', 'Contract Management shows commitment health, remaining commitment and monthly performance per contract',
         'contract management, commitment, health label, remaining', 'Remaining commitment is allocations minus net billing.'),
    ], [])
    asked = 'is the number correct from big query? check the token if it still active and do a comparison always'
    got, _ = retrieve(real, asked)
    check({'local-gcp-impersonation', 'backend-local-credential-ignore'} <= got <= {'local-gcp-impersonation', 'backend-local-credential-ignore', 'api-validation-workflow'},
          'real run: the BigQuery check loads how to reach BigQuery and the token entry', f'got {sorted(got)}')
    check(retrieve(real, 'is the number correct from bigquery?')[0] == {'local-gcp-impersonation'}, 'real run: one-word bigquery finds the GCP entry')
    check(hooks.word_stem('comparison') == hooks.word_stem('compare') == hooks.word_stem('compared'), 'real run: comparison is compare')
    first, raw = hook_prompt(asked, real, 'bq')
    follow, raw = hook_prompt('cg=heck the memory on how to do it', real, 'bq')
    check('local-gcp-impersonation.md' in follow.get('systemMessage', ''), 'real run: a follow-up without a subject keeps the previous one',
          follow.get('systemMessage', '') + raw.stderr[-300:])
    alone, _ = hook_prompt('cg=heck the memory on how to do it', real, 'fresh')
    check('none matched' in alone.get('systemMessage', ''), 'real run: a first prompt without a subject loads nothing', alone.get('systemMessage', ''))
    confirm_project = temp / 'confirmation'
    seed(confirm_project, [('contract-marketplace-cap', 'fact',
                            'Marketplace contribution cap applies to monthly and heatmap contract usage',
                            'marketplace, contribution cap, monthly, heatmap, contract',
                            'Apply the same Marketplace cap to contract monthly totals and heatmap series.')], [])
    no_context, _ = hook_prompt('go', confirm_project, 'contract-confirm-empty')
    check('none matched' in no_context.get('systemMessage', ''), 'confirmation: a bare go without a previous assistant message has no context')
    rollout = temp / 'codex/sessions/2026/10/28/rollout-contract-confirm.jsonl'
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'contract-confirm', 'cwd': str(confirm_project)}}) + '\n' +
                       json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
                           {'type': 'output_text', 'text': 'The reviewer reports the contract summary applies the Marketplace contribution cap, but monthly and heatmap series still add uncapped spend. Should I implement the cap in both series?'}]}}) + '\n')
    confirmed, raw = hook_prompt('go', confirm_project, 'contract-confirm')
    check('contract-marketplace-cap.md' in confirmed.get('systemMessage', ''),
          'confirmation: go retrieves memory using the previous assistant proposal', confirmed.get('systemMessage', '') + raw.stderr[-300:])
    worktree_project = temp / 'worktree-followup'
    seed(worktree_project, [('worktree-branch-lock', 'fact',
                             'Git keeps a branch checked out in one worktree at a time',
                             'worktree, branch lock, checkout, git',
                             'Use the existing worktree or remove it before checking out its branch elsewhere.')], [])
    rollout = temp / 'codex/sessions/2026/10/28/rollout-worktree-remove.jsonl'
    rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'worktree-remove', 'cwd': str(worktree_project)}}) + '\n' +
                       json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
                           {'type': 'output_text', 'text': 'The contract-management branch is already checked out in another worktree. It is clean. I can remove that folder, then check out contract-management here.'}]}}) + '\n')
    removed, raw = hook_prompt('remove it and i want the contract-management to be the current branch',
                               worktree_project, 'worktree-remove')
    check('worktree-branch-lock.md' in removed.get('systemMessage', ''),
          'follow-up command: remove it retrieves memory using the preceding worktree explanation',
          removed.get('systemMessage', '') + raw.stderr[-300:])
    pasted, raw = hook_prompt("so? is this fixed? Description Same two contracts as Ticket 19. 1. Health label contradicts the score s "
                              "2. 'Remaining commitment' card shows - on both contract's rows", real, 'paste')
    check(raw.returncode == 0 and 'contract-management-summary.md' in pasted.get('systemMessage', ''), 'real run: a pasted ticket with a lone "s" is looked up',
          pasted.get('systemMessage', '') + raw.stderr[-300:])
    first, _ = hook_prompt('kafka topic naming')
    check('kafka-topics' not in json.dumps(first), 'life: nothing before the entry exists')
    entry.write_text('---\nname: kafka-topics\ndescription: Kafka topics are named <team>.<domain>.<event>\ntype: naming\n'
                     'keywords: kafka, topic, naming, events\n---\n\nUse dots, never dashes.\n')
    made, raw = hook_prompt('kafka topic naming')
    context = made.get('hookSpecificOutput', {}).get('additionalContext', '')
    check('Use dots, never dashes' in context and 'kafka-topics.md' in made.get('systemMessage', ''), 'life: a new entry is retrieved', raw.stderr[-300:])
    check('kafka-topics' in (life / '.nocturne/index/CONTENTS.md').read_text(), 'life: CONTENTS lists the new entry')
    entry.write_text('---\nname: kafka-topics\ndescription: Redpanda topics are named <team>.<domain>.<event>\ntype: naming\n'
                     'keywords: redpanda, topic, naming, events\n---\n\nUse dots, never dashes.\n')
    check(retrieve(life, 'redpanda topic names')[0] == {'kafka-topics'}, 'life: an updated subject is retrieved')
    entry.rename(entry.with_name('event-topics.md'))
    (entry.with_name('event-topics.md')).write_text((entry.with_name('event-topics.md')).read_text().replace('name: kafka-topics', 'name: event-topics'))
    check(retrieve(life, 'redpanda topic names')[0] == {'event-topics'}, 'life: a renamed entry is retrieved under its new name')
    check('kafka-topics' not in (life / '.nocturne/index/CONTENTS.md').read_text(), 'life: CONTENTS drops the old name')
    check(retrieve(life, 'kafka setup')[0] == set(), 'life: the old subject is gone after the rename')
    entry.with_name('event-topics.md').unlink()
    check(retrieve(life, 'redpanda topic names')[0] == set(), 'life: a deleted entry is gone')
    check('event-topics' not in (life / '.nocturne/index/CONTENTS.md').read_text(), 'life: CONTENTS drops a deleted entry')
    # Rapid edits: each one is seen by the next prompt (same size, same second).
    for i in range(30):
        word = f'zeta{i:03d}'
        (life / '.nocturne/memory/burst.md').write_text(f'---\nname: burst\ndescription: The burst marker is {word} now\ntype: fact\n'
                                                      f'keywords: burst, marker, {word}\n---\n\nMarker {word}.\n')
        if retrieve(life, f'{word} marker')[0] != {'burst'}:
            check(False, f'life: rapid edit {i} not seen')
            break
    # Upkeep: near-duplicates are named for merging once; a short complaint is not a rule to save.
    (life / '.nocturne/memory/cache-a.md').write_text('---\nname: cache-a\ndescription: Valkey cache on staging port 6380\ntype: environment\n'
                                                      'keywords: valkey, cache, staging\n---\n\nValkey runs on port 6380 on staging.\n')
    (life / '.nocturne/memory/cache-b.md').write_text('---\nname: cache-b\ndescription: Valkey cache on staging port 6380\ntype: environment\n'
                                                      'keywords: valkey, cache, staging\n---\n\nValkey runs on port 6380 on staging; restart after deploys.\n')
    note = lambda prompt: hook_prompt(prompt)[0].get('hookSpecificOutput', {}).get('additionalContext', '')
    merged = note('actually the valkey cache port is 6390 now')
    check('Merge cache-a.md into cache-b.md' in merged or 'Merge cache-b.md into cache-a.md' in merged, 'upkeep: near-duplicates are merged', merged[-600:])
    check('Merge cache' not in note('actually the valkey cache port is 6391 now'), 'upkeep: a merge is asked once per change')
    check('The user said' in note('that is wrong, the valkey port is 6390'), 'upkeep: a correction with a fact is quoted')
    for complaint in ['this is wrong', 'still wrong', "no that's wrong", 'never mind', "don't", 'actually no']:
        check('The user said' not in note(complaint), f'upkeep: {complaint!r} is not a rule to save')
    check('When this task is done' in note('add a kafka consumer for the billing events'), 'upkeep: a task is asked to save what it settles')
    check('Memory' not in note('what port does staging valkey use?'), 'upkeep: a question gets no memory note')
    decided = note('Add slugify to app.py. We decided with the product team that slugs are capped at 60 characters.')
    check('"We decided with the product team that slugs are capped at 60 characters."' in decided, 'upkeep: a decision is quoted to be saved', decided[-400:])
    # The memory step comes back once, after the first code edit (a prompt-only note was forgotten in a real run), and
    # not when the edit is the memory entry itself.
    post = lambda path: subprocess.run([sys.executable, str(HOOK), 'post-tool', 'codex'], input=json.dumps(
        {'session_id': 'qa', 'cwd': str(life), 'tool_name': 'Write', 'tool_input': {'file_path': str(life / path), 'content': 'x = 1\n'}}),
        capture_output=True, text=True, timeout=30, env=dict(os.environ, NOCTURNE_PROJECT=str(life), NOCTURNE_CLI_DIR=str(temp / 'cli'),
                                                             NOCTURNE_TOOLS=str(temp / 'tools.json'))).stdout
    note('Add slugify to app.py. We decided that slugs are capped at 60 characters.')
    first = post('app.py')
    check('Nocturne memory step' in first and 'capped at 60 characters' in first, 'upkeep: the memory step comes back after the first edit', first[-400:])
    check('Nocturne memory step' not in post('app.py'), 'upkeep: the memory step comes back once')
    note('Add a kafka consumer for the billing events')
    check('Nocturne memory step' not in post('.nocturne/memory/kafka-billing.md'), 'upkeep: no reminder when the edit is the memory entry')
    check('Memory:' not in note('ok thanks'), 'upkeep: a short reply gets no note')

    # Damaged files never hide the others.
    damaged = temp / 'damaged'
    seed(damaged)
    memory = damaged / '.nocturne/memory'
    (memory / 'empty.md').write_text('')
    (memory / 'no-frontmatter.md').write_text('just a line about valkey\n')
    (memory / 'binary.md').write_bytes(bytes(range(256)) * 40)
    (memory / 'zebra-facts.md').write_text('---\nname: zebra-facts\ndescription: Huge entry about zebras\ntype: fact\n---\n' + 'zebra line\n' * 200000)
    (memory / 'broken-frontmatter.md').write_text('---\nname: [unclosed\ndescription: : :\n---\n')
    (damaged / '.nocturne/index').mkdir(exist_ok=True)
    (damaged / '.nocturne/index/index.json').write_text('{"version": 999, "docs": "nope"')
    check(retrieve(damaged, 'flush the valkey cache on staging')[0] == {'redis-cache'}, 'damaged: other entries still found')
    check(retrieve(damaged, 'zebras')[0] == {'zebra-facts'}, 'damaged: a huge entry is still indexed')

    # Scale: 1000 distractor entries with their own subjects change none of the answers, and stay fast.
    big = temp / 'big'
    seed(big)
    rng = random.Random(7)
    nouns = ['ledger', 'parcel', 'quota', 'invoice', 'tariff', 'courier', 'voucher', 'rebate', 'payroll', 'escrow', 'refund', 'shipment']
    for i in range(1000):
        a, b = rng.sample(nouns, 2)
        (big / f'.nocturne/memory/svc{i:04d}-{a}.md').write_text(
            f'---\nname: svc{i:04d}-{a}\ndescription: Service svc{i:04d} handles {a} and {b} records\ntype: fact\n'
            f'keywords: svc{i:04d}, {a}, {b}\n---\n\nThe {a} job for svc{i:04d} runs hourly and logs to the dashboard.\n')
    start = time.time()
    retrieve(big, 'warm up')
    cold = time.time() - start
    start = time.time()
    wrong = [(p, got) for p, must, may in CASES for got in [retrieve(big, p)[0]] if not judge(got, must, may)]
    warm = (time.time() - start) / len(CASES)
    check(not wrong, f'scale: {len(wrong)} answers changed with 1000 more entries', str(wrong[:5]))
    check(cold < 20 and warm < 1.0, f'scale: cold {cold:.1f}s, {warm * 1000:.0f} ms per prompt warm')
    check(retrieve(big, 'svc0417 records')[0] == {f.stem for f in (big / '.nocturne/memory').glob('svc0417-*.md')}, 'scale: a unique id finds its one entry')

    # Concurrency: 12 hooks at once while an entry changes; every answer is valid and the index is whole.
    race = temp / 'race'
    seed(race)
    results = []

    def one():
        results.append(hook_prompt('flush the valkey cache on staging', race))
    threads = [threading.Thread(target=one) for _ in range(12)]
    for t in threads:
        t.start()
    (race / '.nocturne/memory/redis-cache.md').write_text((race / '.nocturne/memory/redis-cache.md').read_text() + 'Also on 6381.\n')
    for t in threads:
        t.join()
    check(all(r[1].returncode == 0 and 'redis-cache.md' in r[1].stdout for r in results), 'race: every hook answered with the entry',
          str([r[1].stderr[-200:] for r in results if r[1].returncode]))
    try:
        json.loads((race / '.nocturne/index/index.json').read_text())
    except ValueError:
        check(False, 'race: index.json is valid')
    check(not [p for p in (race / '.nocturne/index').iterdir() if p.name not in ('index.json', 'CONTENTS.md')], 'race: no temp files left')

    # A large memory (115 entries, memory_corpus.py): its own prompts, developer shorthand, and every base prompt again.
    import memory_corpus as corpus
    large = temp / 'large'
    seed(large, ENTRIES + corpus.LARGE_ENTRIES)
    for label, cases in (('large', corpus.LARGE_CASES), ('jargon', corpus.JARGON_CASES)):
        for prompt, must, may in cases:
            got, _ = retrieve(large, prompt)
            check(judge(got, must, may), f'{label} {prompt[:70]!r}', f'got {sorted(got)} want {sorted(must)} may {sorted(may)}')
    for prompt, must, may in CASES:
        must, may = corpus.LARGE_OVERRIDES.get(prompt, (must, may))
        got, _ = retrieve(large, prompt)
        check(judge(got, must, may), f'large/base {prompt[:70]!r}', f'got {sorted(got)} want {sorted(must)} may {sorted(may)}')
    docs = hooks.memory_index(str(large))
    check('tenant' in hooks.learned_common(docs), 'large: "tenant" (in 17 descriptions) is learned as common', str(sorted(hooks.learned_common(docs))))
    check(retrieve(large, 'the tenant is wrong')[0] == set(), 'large: a learned common word alone loads nothing')
    check('tenant' in (large / '.nocturne/index/CONTENTS.md').read_text().split('## Dictionary')[-1], 'large: CONTENTS lists the learned words')

    # Dictionary files: a project alias, a word made specific or common, the global file, a damaged file, and the index
    # rebuilt when the dictionary changes.
    words = temp / 'words'
    seed(words, ENTRIES + corpus.LARGE_ENTRIES)
    project_words, global_words = words / '.nocturne/dictionary.json', temp / 'memory-dictionary.json'
    saved_cli = os.environ.get('NOCTURNE_CLI_DIR')
    os.environ['NOCTURNE_CLI_DIR'] = str(temp / 'cli')  # The global dictionary sits beside cli/.
    try:
        check(retrieve(words, 'the mbx catches nothing')[0] == set(), 'dictionary: unknown jargon loads nothing')
        before = json.loads((words / '.nocturne/index/index.json').read_text()).get('dictionary')
        project_words.write_text(json.dumps({'aliases': {'mbx': 'mailpit'}}))
        check(retrieve(words, 'the mbx catches nothing')[0] == {'email-delivery'}, 'dictionary: a project alias finds the entry')
        check(json.loads((words / '.nocturne/index/index.json').read_text()).get('dictionary') not in (None, before), 'dictionary: the index keeps its fingerprint')
        check(retrieve(words, 'the second monitor is black')[0] <= {'screenshot-tool'}, 'dictionary: monitor is weak by default')
        project_words.write_text(json.dumps({'specific': ['monitor'], 'common': ['valkey']}))
        check('screenshot-tool' in retrieve(words, 'the second monitor is black')[0], 'dictionary: a word made specific counts alone')
        check('redis-cache' not in retrieve(words, 'valkey')[0], 'dictionary: a word made common no longer counts alone')
        project_words.write_text('{not json')
        check(retrieve(words, 'valkey')[0] == {'redis-cache'}, 'dictionary: a damaged file is ignored')
        project_words.unlink()
        global_words.write_text(json.dumps({'aliases': {'hpa': 'autoscaling'}}))
        check(retrieve(words, 'hpa keeps flapping')[0] == {'kubernetes-cluster'}, 'dictionary: the global file applies to every project')
        global_words.unlink()
        check(retrieve(words, 'hpa keeps flapping')[0] == set(), 'dictionary: removing the file takes the alias away')

        # Training: jargon the hook doesn't know, among ordinary prompts that must keep their answers.
        trained = [('the mbx catches nothing', {'email-delivery'}, set()), ('hpa keeps flapping', {'kubernetes-cluster'}, set())] \
            + [(prompt, must, may) for prompt, must, may in corpus.LARGE_CASES[:40]]
        learned = hooks.train_dictionary(str(words), [(q, sorted(m), sorted(y)) for q, m, y in trained])
        check({'mbx', 'hpa'} <= set(learned.get('aliases', {})), 'training: learns an alias for each unknown word', str(learned))
        check(learned.get('fixed', 0) >= 2 and not learned.get('failing'), 'training: fixes the jargon and breaks nothing', str(learned))
        check(not project_words.exists(), 'training: nothing is written without --apply')
        cases_file = temp / 'train.json'
        cases_file.write_text(json.dumps([{'prompt': q, 'must': sorted(m), 'may': sorted(y)} for q, m, y in trained]))
        env = dict(os.environ, NOCTURNE_CLI_DIR=str(temp / 'cli'))
        out = subprocess.run([sys.executable, str(HOOK), '--train', str(words), str(cases_file), '--apply'], capture_output=True, text=True, env=env, timeout=600)
        check(out.returncode == 0 and project_words.exists(), 'training: --train --apply writes .nocturne/dictionary.json', out.stderr[-300:])
        check(retrieve(words, 'the mbx catches nothing')[0] == {'email-delivery'} and retrieve(words, 'hpa keeps flapping')[0] == {'kubernetes-cluster'},
              'training: the applied dictionary answers the jargon')
        for prompt, must, may in corpus.LARGE_CASES[:40]:
            got, _ = retrieve(words, prompt)
            check(judge(got, must, may), f'training kept {prompt[:60]!r}', f'got {sorted(got)}')
    finally:
        if saved_cli is None:
            os.environ.pop('NOCTURNE_CLI_DIR', None)
        else:
            os.environ['NOCTURNE_CLI_DIR'] = saved_cli
        hooks.use_dictionary(str(words))
    return failures


def count():
    import memory_corpus as corpus
    return 2 * len(CASES) + len(REPORT_CASES) + len(corpus.LARGE_CASES) + len(corpus.JARGON_CASES)


if __name__ == '__main__':
    base = Path(tempfile.mkdtemp(prefix='nocturne-memory-qa-'))
    try:
        found = run(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    for failure in found:
        print('FAIL', failure)
    print(f'{count()} retrieval prompts plus life cycle, scale, race and upkeep checks: {len(found)} failure(s)')
    sys.exit(1 if found else 0)
