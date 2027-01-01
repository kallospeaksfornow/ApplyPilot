# Changelog

All notable changes to ApplyPilot will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **`apply` never submits** - it fills in the form, notifies you and waits while you review and
  submit. Submit buttons are blocked in Chrome while the agent is in control
- **You solve CAPTCHAs** - ApplyPilot notifies you and carries on afterwards. CapSolver is gone
- **Applications upload Word files** instead of PDFs, so what you edit is what gets sent

### Added
- **A window instead of commands** - `applypilot ui` opens a page in your browser for setup,
  finding jobs, reviewing applications and seeing what was learned. `start-windows.bat` and
  `start-mac.command` install and open it with a double-click
- **Learns from your edits** - when you upload an edited document or submit an application, the
  final version and your changes are remembered. New resumes and cover letters start from the
  approved version for a similar job and follow the preferences behind earlier edits. Documents
  that are already written but not yet used are rewritten first. `applypilot learned` shows
  what was learned, `--forget URL` removes it
- **Editable documents** - each job has a folder with its resume and cover letter as `.docx`.
  Edit, save and press `u` to replace the files on the application
- **Notifications** on your computer, and on your phone through ntfy (`NTFY_TOPIC`)

### Fixed
- **AI features stopped working** - the default Gemini model was shut down on June 1, 2026. The
  default is now `gemini-3.6-flash`, with room for the thinking that newer models do
- **Sign-in without a saved password** - the agent stops and lets you sign in
- **Install steps** - added `curl_cffi` (required by current python-jobspy) and
  `playwright install chromium` (required for PDFs)
- **Local jobs dropped** - the location patterns in `searches.example.yaml` were never read, and
  a config without any (such as the wizard's) rejected every job that wasn't remote
- **`boards` setting ignored** - the job boards listed in `searches.yaml` are now used
- **`apply --url` found nothing** - it never matched a job that hadn't been attempted yet. It also
  no longer picks a job already marked as applied
- **Dry run** - could send email applications and recorded jobs as applied. It now does neither
- **Parallel apply** - workers shared one upload folder, so one job could get another's resume
- **Same-title jobs** - two jobs with the same title from one job board overwrote each other's
  resume and cover letter
- **Commands closed each other's Chrome** - for example, `apply --mark-applied` in a second window
  closed the application being filled in
- **Resumes without projects** always failed validation
- **Cover letter PDFs were cut off** after the first few lines
- **First run without a Chrome profile** - `apply` crashed if Chrome had never been opened

## [0.2.0] - 2026-02-17

### Added
- **Parallel workers for discovery/enrichment** - `applypilot run --workers N` enables
  ThreadPoolExecutor-based parallelism for Workday scraping, smart extract, and detail
  enrichment. Default is sequential (1); power users can scale up.
- **Apply utility modes** - `--gen` (generate prompt for manual debugging), `--mark-applied`,
  `--mark-failed`, `--reset-failed` flags on `applypilot apply`
- **Dry-run mode** - `applypilot apply --dry-run` fills forms without clicking Submit
- **5 new tracking columns** - `agent_id`, `last_attempted_at`, `apply_duration_ms`,
  `apply_task_id`, `verification_confidence` for better apply-stage observability
- **Manual ATS detection** - `manual_ats` list in `config/sites.yaml` skips sites with
  unsolvable CAPTCHAs (e.g. TCS iBegin)
- **Qwen3 `/no_think` optimization** - automatically saves tokens when using Qwen models
- **`config.DEFAULTS`** - centralized dict for magic numbers (`min_score`, `max_apply_attempts`,
  `poll_interval`, `apply_timeout`, `viewport`)

### Fixed
- **Config YAML not found after install** - moved `config/` into the package at
  `src/applypilot/config/` so YAML files (employers, sites, searches) ship with `pip install`
- **Search config format mismatch** - wizard wrote `searches:` key but discovery code
  expected `queries:` with tier support. Aligned wizard output and example config
- **JobSpy install isolation** - removed python-jobspy from package dependencies due to
  broken numpy==1.26.3 exact pin in jobspy metadata. Installed separately with `--no-deps`
- **Scoring batch limit** - default limit of 50 silently left jobs unscored across runs.
  Changed to no limit (scores all pending jobs in one pass)
- **Missing logging output** - added `logging.basicConfig(INFO)` so per-job progress for
  scoring, tailoring, and cover letters is visible during pipeline runs

### Changed
- **Blocked sites externalized** - moved from hardcoded sets in launcher.py to
  `config/sites.yaml` under `blocked:` key
- **Site base URLs externalized** - moved from hardcoded dict in detail.py to
  `config/sites.yaml` under `base_urls:` key
- **SSO domains externalized** - moved from hardcoded list in prompt.py to
  `config/sites.yaml` under `blocked_sso:` key
- **Prompt improvements** - screening context uses `target_role` from profile,
  salary section includes `currency_conversion_note` and dynamic hourly rate examples
- **`acquire_job()` fixed** - writes `agent_id` and `last_attempted_at` to proper columns
  instead of misusing `apply_error`
- **`profile.example.json`** - added `currency_conversion_note` and `target_role` fields

## [0.1.0] - 2026-02-17

### Added
- 6-stage pipeline: discover, enrich, score, tailor, cover letter, apply
- Multi-source job discovery: Indeed, LinkedIn, Glassdoor, ZipRecruiter, Google Jobs
- Workday employer portal support (46 preconfigured employers)
- Direct career site scraping (28 preconfigured sites)
- 3-tier job description extraction cascade (JSON-LD, CSS selectors, AI fallback)
- AI-powered job scoring (1-10 fit scale with rationale)
- Resume tailoring with factual preservation (no fabrication)
- Cover letter generation per job
- Autonomous browser-based application submission via Playwright
- Interactive setup wizard (`applypilot init`)
- Cross-platform Chrome/Chromium detection (Windows, macOS, Linux)
- Multi-provider LLM support (Gemini, OpenAI, local models via OpenAI-compatible endpoints)
- Pipeline stats and HTML results dashboard
- YAML-based configuration for employers, career sites, and search queries
- Job deduplication across sources
- Configurable score threshold filtering
- Safety limits for maximum applications per run
- Detailed application results logging
