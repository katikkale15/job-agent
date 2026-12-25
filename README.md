<div align="center">

# 💼 Job Agent

**Your own job-application agent, powered by Claude.**
It finds the jobs worth applying to, tailors your resume to each one, drafts honest answers,
and applies only when you press Submit.

![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white) ![Claude](https://img.shields.io/badge/Claude-Pro%20%C2%B7%20Max%20%C2%B7%20API-475569) ![Runs locally](https://img.shields.io/badge/runs-on%20your%20laptop-4f46e5)

<img src="docs/screenshots/ranked.png" alt="Ranked jobs: every job scored against what you're looking for, with Claude's one-line reason" width="900">

</div>

## What it does

- **Finds** jobs in the fields you pick, from internships to senior roles: the SimplifyJobs and vanshb03 internship and new-grad lists, the roles @zero2sudo shares (from the community's daily list), plus every role on the job boards of the companies on those lists, refreshed in a few minutes.
- **Scores your resume like an ATS search would**: the posting's keywords, required and preferred, matched against your master resume and against the text pulled out of the tailored PDF, so you see the before and after, what tailoring cut, what's missing, and whether the PDF parses cleanly. `job-agent ats` does the same for any posting.
- **Discovers** companies you've never heard of. Most jobs, especially at startups, are never posted on LinkedIn, so Claude searches the job sites companies hire through (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Workable, BambooHR, Jobvite, JazzHR and iCIMS) for your roles, and every board it finds is read on each refresh from then on.
- **Never counts a job twice:** the same role on two boards is one job, and jobs you've already applied to (even when your job sheet says "MLE" and the posting says "Machine Learning Engineer Intern") are set aside, with the reason shown.
- **Ranks** every job against what you're looking for: free keyword scores for all of them, then Claude scores the best 120. Search the list, page through it, or set a job aside with one click.
- **Tracks what happens next:** mark each application's outcome (interview, offer, rejection); ones with no reply in 30 days are marked no response, and the Applications page shows which kinds of applications get answers.
- **Says how to apply**, not just whether: each job gets **Reach out first**, **Apply** or **Think twice**, decided in code from the posting's dates, earlier listings of the role, your own applications and the people found (in Lever's 2016 data, a referral was about 9 times as likely to lead to a hire; roles open for months or posted again often aren't really hiring).
- **Prepares** an application: it reads the full posting, checks your fit requirement by requirement, tailors your resume, researches the company, and drafts every answer, each with its source.
- **Reads it as the hiring manager would** before you approve: a different model gives the packet a quick first pass and says which pile it lands in, what they'd remember, and up to three lines that hurt it, with fixes from your real material. Each quoted line is checked to be in the application.
- **Finds people to contact** after you submit (or before, if you choose), at the company (someone from your school, someone in the role, the recruiter) and drafts a short email and LinkedIn note for each, the way career advisers recommend. You send them from your own email.
- **Applies** only when you press **Submit application** on its review page, on Greenhouse, Lever, Ashby and Workday, typing exactly the answers you saw. Sites with a CAPTCHA are never attempted: you get an **Apply yourself** page with the resume, letter and every answer ready to copy and paste.
- **Spares your Claude plan** with an optional local model ([Ollama](#local-model-ollama)) that reads postings and sets aside jobs the posting itself rules out (PhD only, another term), quoting it, before Claude spends anything.
- **Writes like you, not like AI.** Resumes, letters, answers and outreach follow a [writing guide](docs/writing-guide.md) built from hiring research, checked in code for stock phrases and length limits, and tested on real postings ([eval](docs/writing-eval.md)). Resume PDFs keep your style and read cleanly in applicant tracking systems.
- **Talks with you.** The Assistant tab is a chat that can do everything the app does, and search the web too.
- **Shows its work.** Every application has a "How this was made" timeline: each step, which model did it, what it was asked and answered, and every check in code that passed or caught something. The How it works tab explains each design choice.

It never invents experience or numbers, ignores instructions hidden in job pages, and hands CAPTCHAs and verification codes back to you.

## Just ask

Use the dashboard, or just ask. "Find my 5 best matches, one per company, and prepare them." "Add my new project to my resume." "Make the Stripe cover letter shorter." "Who could I email at Duolingo?" The assistant uses the same tools as the dashboard. Each step shows in the chat, edits to your resume and profile can be undone, and it can only *ask* to submit: nothing is sent until you click.

<p align="center"><img src="docs/screenshots/assistant.png" alt="The assistant chat: it checks an application and asks you to confirm before submitting" width="900"></p>

## How it works

<table>
<tr>
<td width="50%" valign="top">

**1. Connect Claude.** Sign in with your Claude account (Pro or Max) right in the app, or use an Anthropic API key.

<img src="docs/screenshots/connect.png" alt="Connect Claude page">
</td>
<td width="50%" valign="top">

**2. Add your resume.** Upload PDFs; Claude merges them into one master resume, and you review every line before it's saved. Edit it, and your profile, any time.

<img src="docs/screenshots/resume.png" alt="Reviewing the proposed master resume">
</td>
</tr>
<tr>
<td valign="top">

**3. Say what you want.** In your own words, plus fields, job type, seniority, location, season and posting age.

<img src="docs/screenshots/search.png" alt="Search page">
</td>
<td valign="top">

**4. See honest fit.** Each requirement is checked against your resume, with the evidence, before anything is written.

<img src="docs/screenshots/fit.png" alt="Fit check, requirement by requirement">
</td>
</tr>
<tr>
<td valign="top">

**5. Review the drafts.** Essays use only your real experience and quoted company facts, and every answer shows where it came from.

<img src="docs/screenshots/answers.png" alt="Drafted answers with their sources">
</td>
<td valign="top">

**6. Review, then Submit.** One page per job: what happened, the resume and letter, any questions only you can answer, and people to contact with a LinkedIn note and email to copy. **Submit application** is the approval; **Request changes** tells Claude what to fix. Nothing is sent until you press it.

<img src="docs/screenshots/review.png" alt="An application ready for review">
</td>
</tr>
</table>

## Quick start

You need [uv](https://docs.astral.sh/uv/), Google Chrome and [Claude Code](https://code.claude.com/docs/en/setup).
[Ollama](#local-model-ollama) is optional and saves Claude usage.

```sh
git clone https://github.com/katikkale15/job-agent.git
cd job-agent
uv sync
uv run job-agent setup         # creates profile/ and .env from the examples
uv run job-agent dashboard     # opens on http://127.0.0.1:8770
```

The dashboard walks you through the rest: connect Claude, upload your resume, describe the jobs you want.
No resume handy? Try [`examples/jane-doe-resume.pdf`](examples/jane-doe-resume.pdf), a made-up candidate.

For resumes in your own LaTeX style, also install [Tectonic](https://tectonic-typesetting.github.io/) (`brew install tectonic`).

## Set up with Claude Code

Open Claude Code in an empty folder and paste:

> Set up Job Agent from https://github.com/katikkale15/job-agent for me: clone it, then follow the "Set up with Claude Code" steps in its README, including the Ollama local model. Tell me when the dashboard is open.

Claude follows these steps (each one checks itself; stop and ask if one fails):

1. **Tools.** On macOS with [Homebrew](https://brew.sh):
   ```sh
   brew install uv ollama tectonic
   ls "/Applications/Google Chrome.app" >/dev/null || echo "Install Google Chrome from google.com/chrome"
   ```
2. **The app.**
   ```sh
   git clone https://github.com/katikkale15/job-agent.git && cd job-agent
   uv sync
   uv run job-agent setup
   uv run pytest -q tests/test_systems.py     # under a minute; runs fake job sites, no model, nothing spent
   ```
3. **The local model.** Check the Mac's memory (`sysctl -n hw.memsize`): 16 GB or less takes `qwen3.5:4b` (about 3.4 GB); 32 GB or more can take `qwen3.5:9b`.
   ```sh
   brew services start ollama
   ollama pull qwen3.5:4b
   curl -s http://127.0.0.1:11434/api/tags      # lists the model
   ```
   Then set these in `.env` (it is created by `setup`, and never committed):
   ```sh
   LOCAL_MODEL=qwen3.5:4b
   PRESCREEN=on
   JOB_AGENT_PREPARE_LANES=2
   ```
4. **Start it.** `uv run job-agent dashboard`, then open http://127.0.0.1:8770. The page walks the person through the rest: **Connect Claude** (their own Pro or Max sign-in), upload a resume, describe the jobs they want.

The person does these themselves: sign in to Claude, upload their own resume and fill in their profile, and press every **Submit application**. Claude never submits for them.

## Local model (Ollama)

A small model on your own Mac does the short, mechanical steps, so your Claude plan goes to the writing:

| Step | What it does |
| --- | --- |
| `posting_facts` | Reads each posting for dates, pay and term |
| `prescreen` | Sets aside a job only when the posting itself rules you out: PhD only, undergraduates only, another term, no CPT/OPT. Each reason must quote the posting, and code checks the quote is really there and really says that. |
| `ats_keywords` | Pulls the posting's keywords for the ATS score |

About 60% of jobs end at the fit check, so the pre-check saves the most. If Ollama isn't running, Claude does these steps instead, and nothing breaks.

| Setting (`.env`) | Meaning |
| --- | --- |
| `LOCAL_MODEL` | The Ollama model, e.g. `qwen3.5:4b`. Empty turns the local model off. |
| `PRESCREEN` | `on` runs the pre-check before Claude's fit check. |
| `LOCAL_TASKS` | Which steps run locally (default `posting_facts,prescreen,ats_keywords`). |
| `LOCAL_MODEL_URL` | Default `http://127.0.0.1:11434`. |
| `JOB_AGENT_PREPARE_LANES` | Prepares at a time (default 3). Use 2 on a 16 GB Mac. |

The model stays in memory for 2 minutes after its last use, and is unloaded at once while Claude's usage limit pauses the queue. If the laptop feels slow, check with `ollama ps`; stop it with `brew services stop ollama`. Set aside a job wrongly? Its page has **Prepare anyway**, which runs Claude's full check.

## Connecting Claude

| | How | Cost |
| --- | --- | --- |
| **Your Claude plan** (default) | Sign in on the dashboard's **Connect Claude** page (Pro or Max). Job Agent runs Claude Code headless with your sign-in. | Counts against your plan, like using Claude Code |
| **Anthropic API key** | Set `MODEL_BACKEND=anthropic` and `ANTHROPIC_API_KEY` in `.env` | Pay per token, with a spending cap per run |

Each task gets a model that fits it, so simple work doesn't spend your best model and important work isn't shortchanged:

| Model | Used for |
| --- | --- |
| **Haiku 5.5** | Ranking job titles in bulk (the fit check reads the full posting later) |
| **Sonnet 5.5** | The assistant chat (pick another model per chat), reading resume PDFs, profile facts, company research |
| **Opus 5.5** | Fit checks, tailored resumes, cover letters, application answers, filling unfamiliar forms |
| **Ollama** (optional, on your Mac) | Reading postings, the dealbreaker pre-check, ATS keywords ([details](#local-model-ollama)) |

The dashboard's Connect page shows the full list. `CLAUDE_MODEL_LIGHT`, `_STANDARD` and `_BEST` swap a tier, and `CLAUDE_MODEL` uses one model for everything.

Job Agent is a personal tool: each person runs it on their own computer with their own Claude account or key.

## Built to be trusted

- **Truthful.** Every answer comes from your resume, profile or what you've told it. A tailored resume is rejected if it contains a number your master resume doesn't.
- **Can't be steered by the page.** The model sees only what a person could see; hidden instructions and trap fields never reach it.
- **Human checks stay human.** It never tries to solve CAPTCHAs: a site that shows one becomes an Apply yourself page. It asks you for one-time codes, and keeps site passwords in your macOS Keychain.
- **Quality over volume.** A daily submit cap, per-company limits and your approval on every application.
- **Nothing hidden.** Each job's timeline records every model request and every check, so you can see why it did what it did.

<p align="center"><img src="docs/screenshots/dark.png" alt="Dark mode" width="720"><br><sub>Follows your system's light or dark mode.</sub></p>

## Learn more

- **[The full guide](docs/GUIDE.md):** the agents, every setting, Workday, importing your job sheet, and the code map.
- **Tests:** `uv run pytest` runs the whole flow against copies of Greenhouse, Lever, Ashby and Workday, including hidden-instruction traps. No model is called and nothing is spent.
- **Credit:** forked from [wid0gast/job-agent](https://github.com/wid0gast/job-agent).
- **Class app store version:** on the [`class-platform`](https://github.com/wid0gast/job-agent/tree/class-platform) branch.
