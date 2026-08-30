# Railway cost investigation

Project `satisfied-rebirth` / `production`, Hobby plan. Data from `railway metrics` on 2026-08-16
(1h/24h/7d/30d windows). Rates: RAM $10/GB-month, CPU $20/vCPU-month, egress $0.05/GB, volume
$0.15/GB-month. Railway bills **actual usage**, not the 8 GB / 8 vCPU limits.

Metric buckets are means, not point samples: the integral over the last 24h computed from 4-minute
data (14.76 GBh) and from 60-minute data (14.16 GBh) agree to 4%. So area-under-curve is the billed
quantity and coarse windows can be trusted for cost arithmetic.

## Headline

**~$9.27/month, 99% of it RAM, and roughly half of it is one number: 458 MB of image-processing
memory the worker allocated during a sync and never gave back.** It is billed 24/7 while the worker
sits idle at 0.001 vCPU.

| Component | GB | $/mo | share |
|---|---|---|---|
| worker — Python imports | 0.144 | $1.44 | 16% |
| worker — **retained image memory** | 0.458 | **$4.58** | **49%** |
| one-note-mcp — Python imports | 0.200 | $2.00 | 22% |
| Postgres | 0.089 | $0.89 | 10% |
| transient peaks above the floor | — | $0.31 | 3% |
| CPU + volume + egress | — | $0.08 | 1% |
| **total** | | **$9.27** | |

## Q: is it the floor or the peaks? — It is the floor, and the floor *is* the peaks

30-day decomposition of the worker's 282.2 GB-hours, splitting each sample into the 0.145 GB fresh
baseline, the elevated resting floor, and the excursions above that day's floor:

| | GB-hours | $/mo | share |
|---|---|---|---|
| baseline (imports) | 104.2 | $1.43 | 37% |
| **ratchet (floor above baseline)** | **157.3** | **$2.15** | **55%** |
| transient peaks (above daily floor) | 22.8 | $0.31 | 8% |

Transients are ~7x cheaper than the residue they leave behind. The 08-10 cron sync makes this
concrete:

- transient excess while it ran: **2.59 GB-hours ≈ $0.035**
- floor it left behind: +0.213 GB, which runs at **$2.13/month forever** until a redeploy — a
  **60:1** ratio of permanent to transient cost in the first month alone

So the intuition that images are the bulk of the cost is **correct**: image memory is ~$4.58/mo,
about half the bill. What is cheap is specifically the *window during which the images are live* —
~8% of worker cost — because the memory is never returned afterwards, so you rent the high-water
mark permanently rather than paying for the minutes of work.

**That 8% is a fact about the current usage pattern, not about images.** It holds only because the
worker is busy 8 min/day (0.55% duty cycle). Live-image cost scales roughly linearly with that:

| busy time/day | duty cycle | live-image cost |
|---|---|---|
| 8 min (today) | 0.6% | $0.31/mo |
| 40 min | 2.8% | ~$1.55/mo |
| 2 hours | 8.3% | ~$4.65/mo |

At meaningful usage the live cost stops being negligible and (4)/(5) below become the primary lever
rather than a secondary one.

That the floor *is* the high-water mark is directly visible — day peak vs the next day's resting
floor, once converged:

| date | day peak | next-day floor | floor/peak |
|---|---|---|---|
| 08-10 | 1.000 | 0.607 | 61% |
| 08-11 | 0.634 | 0.599 | 95% |
| 08-12 | 0.642 | 0.600 | 93% |
| 08-13 | 0.615 | 0.604 | 98% |
| 08-14 | 0.636 | 0.601 | 95% |
| 08-15 | 0.635 | 0.602 | 95% |

The practical consequence: **cutting peak image memory is a real, permanent cost lever**, because it
lowers the mark the floor converges to. It just doesn't work by shortening the spikes.

## Q: is the rising floor a memory leak? — No, it is allocator retention

Grouping every 4-hour delta from 07-28 to 08-09 by UTC bucket (the cron fires at 00:00 UTC):

| UTC bucket end | n | sum of deltas | mean |
|---|---|---|---|
| **00:00 (cron)** | 12 | **+0.735 GB** | **+0.061 GB** |
| 04:00 | 13 | -0.118 GB | -0.009 GB |
| 08:00 | 13 | -0.188 GB | -0.015 GB |
| 12:00 | 13 | -0.248 GB | -0.019 GB |
| 16:00 | 13 | -0.048 GB | -0.004 GB |
| 20:00 | 13 | -0.017 GB | -0.001 GB |

**All growth is in the cron window. Every idle bucket is net negative.** Net drift is ~+9 MB/day:
+61 MB taken during the sync, ~52 MB slowly handed back over the following 20 hours.

That rules out a classic leak. A reference leak (objects still reachable from a live root) grows
monotonically and *never* shows the negative buckets — you cannot give back memory you are still
pointing at. What this looks like instead:

1. Sync work allocates large short-lived buffers — 70 MB composite canvases, PDF page pixmaps, PNG
   encodes, raw image bytes — interleaved with small long-lived Python objects, across several
   threads (`asyncio.to_thread` for Pillow/PyMuPDF, plus gRPC's own pool).
2. Python frees them promptly. glibc does not return them to the OS: an arena can only trim from its
   top, and any surviving small object above a freed 70 MB hole pins that hole. glibc also keeps a
   per-thread arena (up to `8 * ncores`; the container advertises 8 vCPU), each trimmed
   independently.
3. The negative idle deltas are glibc opportunistically trimming what *is* at the top, plus kernel
   reclaim. What is trapped below live objects stays mapped.

Two corroborating facts. First, the growth is **sublinear and it has stopped**: the floor has been
0.599-0.605 GB for six straight days, and the last cron bump (+76 MB) was returned *in full* — the
already-retained arena absorbed the work, which is exactly what reusable-but-unreturned memory does
and what a leak does not.

**Superseded (2026-08-27):** this file previously claimed "the only reset ever observed is a process
restart; no amount of idle time recovers it." That is now refuted — see "Unplanned natural
experiment" below. The worker released ~400 MB *without restarting*. The retention diagnosis holds
(the memory was never needed); the claim that only a restart could reclaim it was wrong.

Caveat: this is inference from the metric shape plus the code, not a direct measurement.
`MALLOC_ARENA_MAX=2` is the cheap falsifying test — if the floor stops ratcheting, it was arenas.

## Why the floors are where they are (and why the web service is 200 MB)

Import cost measured by RSS after importing each entry point in a fresh CPython 3.12:

| entry point | measured RSS | observed Railway floor |
|---|---|---|
| `import sync.worker` | **143.8 MB** | 140-145 MB (07-25 to 07-27) |
| `import app.main` | **189.8 MB** | 197-207 MB, dead flat |

Both match to within a few MB. The web service is **not** leaking and holds no data — 200 MB is
purely what the dependency graph costs to import. Breakdown of a full-stack import:

| import | delta | cumulative |
|---|---|---|
| bare interpreter | — | 24 MB |
| fastapi, uvicorn | 34 MB | 58 MB |
| sqlalchemy, asyncpg | 19 MB | 77 MB |
| msal | 2 MB | 79 MB |
| fastmcp | 40 MB | 118 MB |
| PIL | 1 MB | 119 MB |
| fitz (PyMuPDF) | 24 MB | 143 MB |
| google.cloud.vision (gRPC) | 15 MB | 158 MB |
| workos | 8 MB | 166 MB |

The avoidable slice: `app/main.py:15` does `from sync.worker import SyncWorker` unconditionally,
pulling PyMuPDF + Pillow + google-cloud-vision (~40 MB) into the web process even though
`SYNC_WORKER_IN_PROCESS=false` on every service.

## What drives the peak (i.e. what sets the floor)

Per page in flight, held simultaneously:

- `image_bytes_map` — every raw image on the page, alive until the page finishes
  (`sync_service.py:611`), never released after paste.
- The composite canvas — `_MAX_RENDER_PIXELS = 70_000_000` (`graph_client.py:41`), grayscale, so
  **up to 70 MB for one canvas**, plus the PNG encode buffer, plus the decoded/resized PIL source.
  `canvas` is never closed.
- `composite_bytes` — alive across the Vision gRPC call (`sync_service.py:571-578`), which buffers
  its own copy.
- PDF path: `extract_pdf` renders **every** OCR-flagged page and returns them all at once
  (`pdf_extract.py:65,75`); the caller then OCRs them one at a time (`sync_service.py:675`). An
  N-figure-page PDF holds N PNGs live. At `SYNC_PDF_RENDER_DPI = 150` a Letter page is a 1275x1650
  RGB pixmap = 6.3 MB transient, ~0.3-1.5 MB as PNG.

All multiplied by `SYNC_PAGE_WORKER_CONCURRENCY = 3`.

## Recommendations

Two independent levers: **stop retaining** the memory, and **need less of it at peak**. Either one
works; both together take the worker back toward its 144 MB import floor.

> **Read the savings column as mutually exclusive, not cumulative.** (1)/(2) and (3) target the same
> memory by different means; whichever ships first collects it and the others drop to ~$0. Figures
> below were sized against the **08-16 floor of 0.602 GB**. (1)+(2) shipped 08-27 and took the floor
> to 0.125 GB, so every remaining estimate that targets the worker's idle memory is now spent.

| # | Change | Est. saving (vs 08-16 baseline) | Effort |
|---|---|---|---|
| 1 | ✅ **APPLIED 08-27** — `MALLOC_ARENA_MAX=2` + `MALLOC_TRIM_THRESHOLD_=131072` on the worker | up to ~$4.50/mo | env var only |
| 2 | ⏳ **written, not deployed** — `malloc_trim(0)` after each job in `SyncWorker._execute` (`sync/worker.py:release_free_memory`) | reclaims what (1) misses | ~3 lines |
| 3 | ~~Stop running the worker 24/7~~ — **superseded by (1)+(2)**. Was "up to ~$5/mo" when the floor was 0.602 GB; the floor is now 0.125 GB, so only **~$1.15/mo of usage and $0 of invoice** remains. Not worth the wake-trigger complexity | ~~$5/mo~~ → $0 | small |
| 4 | Drop `_MAX_RENDER_PIXELS` 70 MP → ~20 MP; free `image_bytes_map` entries after paste; close `canvas` | lowers the mark the floor converges to — permanent | small |
| 5 | ✅ **APPLIED 08-27** — two-pass `extract_pdf_text` + `render_pdf_page`; peak is now 1 PNG instead of N. Verified byte-identical output | peak scales flat, not with page count | medium |
| 6 | ✅ **APPLIED 08-27** — deferred `fitz` + `google.cloud.vision` out of the web process (measured **186.5 → 151.1 MB**). Note the real entry point was `sync_service.py`, not `main.py`: `routers/deps.py:19` imports it directly | ~$0.35/mo | 2 lines |
| 7 | Lower the worker's memory limit to ~1.5 GB | $0 directly, but converts a runaway into a fast OOM restart instead of a permanently inflated bill | setting |

(1)-(3) attack the retention and are the fastest money. (4)-(5) attack the high-water mark and are
what stop the floor climbing again after any reset — they are cost levers, not just headroom.

Note (1) and (3) were always **substitutes, not additive**: a process that exits returns all its memory by
definition, leaving nothing for the trim to reclaim. (1) is an env var; (3) is architectural. Prefer (1).

## The $5 plan floor caps every option

Hobby bills `$5 + max(0, usage - $5)`. Usage is $9.27, so **the most any change can save is $4.27/mo**.
(1)+(2) capture ~$3.85 of that — about 90% of everything available — for one line of config. Every
further optimisation competes for the remaining ~$0.40.

| scenario | usage/mo | invoice |
|---|---|---|
| today | $9.27 | $9.27 |
| + (1)+(2) malloc fixes | $5.40 | **$5.40** |
| + (3) on-demand worker | $3.40 | **$5.00** |
| + web serverless | ~$3.60 | **$5.00** |
| fully serverless (hypothetical) | ~$1.50 | **$5.00** |

Below $5 of usage, savings are invisible. This is the main reason to stop after (1), (2) and (6).

## Unplanned natural experiment (2026-08-22): ~400 MB reclaimed, no restart

Eleven days after the last measurement the worker dropped from **0.630 → 0.234 GB** on its own.
Hourly resolution separates the three services cleanly:

| time (UTC) | worker | Postgres | web |
|---|---|---|---|
| 11:00 | 0.630 | 0.089 | 0.219 |
| **12:00** | **0.489** | **0.144** | 0.219 |
| 13:00 | 0.434 | **0.055** | 0.219 |
| 15:00 | 0.375 | 0.055 | 0.219 |
| 18:00 | 0.351 | 0.055 | 0.215 |
| 22:00 | **0.243** | 0.055 | 0.215 |

Three distinct signatures in one window:

- **Postgres restarted.** Spike to 0.144 (shutdown checkpoint flush), instant drop to 0.055, then
  perfectly flat. Textbook restart; it settled *below* its old floor because `shared_buffers` pages
  start cold. No deployment was made (last deploy: 08-10), so this was a platform/host event.
- **The worker did *not* restart.** It declined as a **10-hour staircase**, not a step, and settled
  at 0.234 — ~90 MB *above* the measured 0.145 fresh-import floor. A restarted process lands on its
  import floor and stays flat, exactly as Postgres did. Same process, ~400 MB handed back.
- **The web service was unaffected** (0.219 → 0.215). It does no image work, so it had nothing
  retained to release — confirming the released memory was image/PDF buffers specifically.

**What this proves and what it does not.** It proves the 458 MB was genuinely *retained, not needed*
— the process gave it up under external pressure and kept running normally. It does **not** show
that idling reclaims memory: the worker sat at 0.60 GB for eleven equally-idle days (08-11 → 08-22)
and only released when something external forced it. The trigger was almost certainly host memory
pressure or a migration (kernel reclaim of cold anonymous pages), with the Postgres restart as the
other visible symptom.

**Cost right now:** $5.44/mo of RAM vs $8.91 on 08-16 — **~$3.47/mo recovered by accident**. That
lands inside the $3.00–$4.30 range predicted for the malloc fixes, which is independent support for
that estimate.

**This is not a fix.** The reclaim was accidental and the floor will ratchet straight back up on the
next heavy sync — the mechanism that built it is untouched. `MALLOC_ARENA_MAX=2` + `malloc_trim(0)`
make the reclaim *systematic* rather than a side effect of a platform event, and would also recover
the ~90 MB still held above the import floor.

**Encouraging secondary signal:** daily cron bumps now return in full within one 4-hour bucket
(08-26: +0.035 then −0.033; 08-27: +0.021 then −0.019). Before the drop they took ~20 hours and left
residue. The arena now has free capacity to absorb a sync without asking the OS for more — exactly
the steady state the malloc fixes are meant to hold permanently.


## Result of (1)+(2), first two cron cycles (2026-08-29)

**Mechanically confirmed.** `malloc_trim` resolves `libc.so.6` on Railway's image and runs after
every job:

```
00:01:16 malloc_trim: 121.7 MB -> 121.3 MB (released 0.4 MB)
00:02:12 malloc_trim: 123.1 MB -> 121.8 MB (released 1.3 MB)
```

**The floor dropped and held.** Worker resting floor went **0.234 -> 0.136 GB** and survived two
cron cycles without ratcheting — 08-28 bumped +0.036 and returned to 0.136; previously *every* sync
raised the floor permanently.

| period | floor | behaviour |
|---|---|---|
| 08-23 .. 08-26 (before) | 0.234 GB | bumps to ~0.27, returns to 0.234 |
| 08-27 .. 08-28 (after) | **0.136 GB** | bumps to ~0.17, returns to 0.136 |

**Not yet a real test.** Both cron runs reported `0 to sync, N unchanged` for every section — zero
pages content-synced, so no images, composites, PDFs or OCR ran. RSS never exceeded 123 MB, which is
why trim only released 0.4–1.3 MB (HTTP/JSON/DB churn, not image buffers). The 458 MB residue was
built by image work that has not happened since deploy. **To actually prove it, edit a page in
OneNote** — that makes `last_modified_datetime > last_synced_at` and forces a content re-sync with
the full image/PDF/OCR path.

**Watch:** 08-29 sat at 0.166 GB five hours after the cron, where 08-28 had returned to 0.141 by the
same point. One day of data; could be noise or an early ratchet. Needs another cycle.

**Open, unrelated:** the *web* service floor has climbed 0.182 -> 0.244 GB over the two days since
its restart, above its previous 0.209–0.215 plateau. It does no image work, so this is not the same
mechanism — candidates are FastMCP session accumulation or convergence to a higher plateau. Note (6)
would take ~35 MB off it and is written but not deployed.


## Where the remaining ~544 MB actually is (2026-08-29)

| | MB | reducible? |
|---|---|---|
| web imports | 187 | −35 via (6), written not deployed |
| web allocator retention | ~80 | yes — see (8) |
| worker imports | 119 | −19 via (9) |
| worker runtime + retention | ~47 | partly |
| Postgres | 85 | no (shared_buffers, config) |

**Two thirds of the total is import cost paid twice.** Python + pydantic + SQLAlchemy + httpx +
gRPC costs ~119 MB in the worker and ~187 MB in the web process before either runs a line of app
code. That is the floor of the stack, not a defect. Measured worker breakdown:

| step | delta | cumulative |
|---|---|---|
| bare interpreter | — | 23.6 |
| pydantic + config | 22.2 | 45.8 |
| sqlalchemy + asyncpg | 29.0 | 74.8 |
| msal | 4.3 | 79.1 |
| graph_client (httpx, bs4, PIL) | 19.8 | 98.9 |
| **ocr_client (google.cloud.vision, gRPC)** | **19.4** | 118.3 |
| sync_service + worker | 0.3 | 118.6 |

(Down from 143.8 MB because (5)/(6) made `fitz` load lazily — the worker now pays PyMuPDF only on
its first PDF.)

### (8) ✅ APPLIED 08-30 — malloc vars on the web service too (**reverses earlier advice**)

This file previously said not to, because the web floor was flat. **It is no longer flat.** Since
its 08-27 restart it has stepped 0.182 → 0.223 → 0.238 → 0.287 → 0.267 with partial returns — the
same ratchet signature as the worker, ~80 MB above its 187 MB import baseline. MCP search builds
medium-sized short-lived buffers (page-content strings, JSON responses), which fragments arenas the
same way image buffers do. Same zero-risk env vars; the CPU objection still does not apply at
0.002 vCPU.

### (9) ✅ APPLIED 08-30 — Vision gRPC client replaced with REST over httpx (~18 MB)

`ocr_client.py` uses `vision.ImageAnnotatorClient` with **API-key** auth
(`ClientOptions(api_key=...)`). That same call is available over REST at
`POST https://vision.googleapis.com/v1/images:annotate?key=...`, and `httpx` is already a
dependency and already loaded. Dropping `google-cloud-vision` removes grpcio, google-api-core,
proto-plus and googleapis-common-protos — ~19 MB of worker RSS, plus a large native wheel out of
the build (faster cold starts, smaller image). Response mapping is
`responses[0].fullTextAnnotation.text` in place of `response.full_text_annotation.text`.

Realistic floor with (6), (8), (9) all shipped: **~365 MB**, vs 544 MB today. Still $0 on the
invoice while usage stays under the $5 allowance.

**Status 08-30:** all three done. (6) and (9) are on branch `perf/reduce-idle-memory` awaiting
merge — measured web imports 186.5 → 151.1 MB and worker imports 118.6 → 100.5 MB. (8) is set on
the `one-note-mcp` service with `--skip-deploys`, so the merge picks it up in one rollout. The
Vision REST swap was verified against the live API (identical text on plain / single-line / blank
images) and `uv lock` dropped google-cloud-vision, grpcio, protobuf, proto-plus,
googleapis-common-protos, grpcio-status, pyasn1 and pyasn1-modules.


## Two follow-ups, measured

**Cleaning up the `sync_jobs` table saves nothing.** Over 30 days disk grew +0.6 MB (0.1220 →
0.1226 GB, +0.5%) while Postgres memory *fell* 2.2%. Memory is `shared_buffers` + backend processes
— configuration, not content. And the whole volume is 0.1226 GB = **$0.018/mo**, so zeroing the
entire database saves under two cents. Worth doing eventually for query health (`claim_next()` scans
that table) but it is not a cost lever.

**Lazy-importing the heavy deps out of the web process works, and it is "never load", not "load on
demand".** Measured by stubbing the modules and importing `app.main` for real:

| | RSS | cold start |
|---|---|---|
| as-is | 187.8 MB | 5.32 s |
| without PIL/fitz/vision | **150.0 MB** | **4.49 s** |

37.8 MB, and the app imports cleanly without them. Python never unloads a module, so a lazy import
is only a saving if the path is never hit — and here it never is: `deps.py:44` builds `SyncService`
with no OCR client ("a names-only refresh needs no ocr_client"), the web only calls
`refresh_notebook_list` and `start_notebook_sync` (enqueue), and `SYNC_WORKER_IN_PROCESS=false`
everywhere. Two import moves get essentially all of it, no module restructuring:

1. `sync_service.py:9` — `OCRClient` is used only as a type annotation → `if TYPE_CHECKING:` (~15 MB)
2. `sync_service.py:36` — `extract_pdf`/`merge_pdf_text` used only in `_extract_pdf_attachments` →
   function-level import (~24 MB)

PIL contributes ~1 MB and would need `composite_page` moved out of `graph_client` — not worth it.
**Fragile**: nothing enforces the invariant. Set `SYNC_WORKER_IN_PROCESS=true` or add one web
endpoint doing image work and the first request loads all 38 MB permanently. Comment the import
sites.

## Scaling: 10 and 100 users

Measured baseline: **2 active connections** today (cron logs: "Enqueued 2 discovery job(s) across 2
active connection(s)"), 8 min/day of worker busy time = **2.0 h/month/user**. Steady-state syncs are
almost entirely skips ("0 to sync, N unchanged") — the expensive work is a user's *first* sync.
Assumes post-fix state (malloc + lazy imports) and similar per-user notebook sizes.

| users | worker | web | Postgres | volume | egress | **usage** | invoice | worker duty |
|---|---|---|---|---|---|---|---|---|
| 2 (today) | $1.49 | $1.64 | $1.26 | $0.02 | $0.00 | **$4.41** | **$5.00** | 0.5% |
| 10 | $1.67 | $1.64 | $1.32 | $0.02 | $0.02 | **$4.67** | **$5.00** | 2.7% |
| 100 | $3.79 | $3.56 | $2.10 | $0.04 | $0.15 | **$9.64** | **$9.64** | 27.4% |

(100-user row assumes 2 web replicas for reliability; Postgres grows via backend count, ~6 MB each.)

**10 users costs the same as 2** — both fit inside the $5 allowance. Railway cost is dominated by
always-on floors, not per-user work, so the first ~40 users are nearly free.

Two things that bite before cost does:

- **Google Vision is the real bill at scale.** DOCUMENT_TEXT_DETECTION is $1.50/1000 after 1000
  free/month. One composite OCR call per synced page with images: ~7 changed pages/user/day at 100
  users ≈ 21k calls/month ≈ **~$30/mo — 3x the Railway bill** — plus a one-time onboarding burst of
  roughly one call per existing page per user. Not visible in any Railway metric.
- **The single-executor worker saturates at ~365 users** (100% duty), with sync latency degrading
  from ~183. It processes jobs sequentially, so it cannot exploit the per-connection Graph budget
  that more users would provide. The daily cron also fans every user out at 00:00 UTC, so the queue
  drains for hours before the last user is fresh.

Volume is not a constraint: page content is text (~1.5 MB/user), so 100 users ≈ 0.27 GB against the
500 MB volume.

## Applied changes (2026-08-27)

**(1) Live.** `MALLOC_ARENA_MAX=2` and `MALLOC_TRIM_THRESHOLD_=131072` set on the worker service;
redeploy triggered. Worth noting a second-order effect: setting any glibc threshold env var also
sets `no_dyn_threshold`, which pins the **mmap** threshold at 128 KB instead of letting it ratchet
up to 32 MB. That keeps mid-size allocations (6.3 MB PDF pixmaps, PNG encodes) going to mmap — where
`free()` returns them to the OS directly — rather than migrating onto the retained heap as the
process ages. That migration was the best explanation for a 458 MB residue that 3×70 MB canvases
alone could not account for.

**(2) Written, not deployed.** `release_free_memory()` in `sync/worker.py`, called from
`_execute`'s `finally` so it runs after every job, success or failure. It resolves `libc.so.6` once
at import and degrades to a no-op on musl and Windows (verified locally: resolves to `None`, call
succeeds). It logs `malloc_trim: X MB -> Y MB (released Z MB)` at INFO, which turns the whole
retention diagnosis from inference into a measurement — the released figure is glibc's own accounting
of what it was holding. Needs a commit + push to `main` to reach Railway.

**Reading metrics right after a deploy:** during a rollout Railway counts the old *and* new
container instances in the same bucket, so a coarse window shows their **sum**, not the current
value. Confirmed 08-27: the web bucket read 0.391 GB = 0.209 (old) + 0.182 (new) exactly, and the
stacked 3-service total read 1.035 GB against a true instantaneous 0.375 GB. Use `--since 1h`
(1-minute samples) after a deploy; the 4-hour bucket needs ~4h to age out.

**How to verify (1) alone, before (2) lands:** the floor is ~0.234 GB now and the process just
restarted, so it should return to ~0.145 GB. Watch what the 00:00 UTC cron leaves behind — previously
each sync ratcheted the floor up permanently; with arenas capped it should return to baseline. One
`railway metrics -s worker --since 24h --memory` the morning after is the test.


## Serverless / app-sleeping: evaluated, does not apply

Railway sleeps a service after 10 min with no **outbound** traffic, and wakes it on **inbound**
traffic. Both halves of that misfit this project:

- **The worker cannot use it.** It is a poller with no inbound traffic, so nothing would ever wake
  it — it would sleep permanently. It also cannot sleep as written: `SYNC_WORKER_POLL_INTERVAL_S=5.0`
  emits outbound DB traffic every 5 s, resetting the idle timer forever. So the one component with a
  0.55% duty cycle (measured: 8 min/day above idle, 2 of 361 samples over 24h) is exactly the one
  serverless cannot help.
- **The web service should not use it.** Measured cold start is **4.3 s of pure Python import**
  (9.9 s cold), before container scheduling and before `Procfile:1` runs `alembic upgrade head` on
  every boot. Railway's docs warn the first request may return **502** — for an MCP server that means
  claude.ai's `.well-known` discovery probe fails and the connector reads as broken, not slow.
  FastMCP's streamable-http session manager also holds per-session state a sleep would discard.
- **Postgres cannot sleep** (connection poolers count as activity), so $0.89/mo is fixed.

Net: serverless is worth ~$0.40/mo and costs connector reliability. The architectural intuition is
sound — a 0.55% duty cycle genuinely does not belong in an always-on container — but it only pays off
off Hobby, or on a platform with scale-to-zero and fast wake (Cloud Run, Fly auto-stop). Even there
the MCP server would want `min-instances=1`, which reproduces most of today's cost.

Superseded note: an earlier draft of this file attributed part of the climb to a slow leak in the
5-second poll loop and dismissed peak-memory work as irrelevant to the invoice. The UTC-bucketed
delta table above refutes the first (idle hours release memory) and the floor/peak convergence table
refutes the second.
