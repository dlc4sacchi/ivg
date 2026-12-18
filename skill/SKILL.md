---
name: ivg
description: Make images and videos with the `ivg` CLI (Nano Banana 3, GPT Image 2.6, Midjourney, Seedream, Grok, MiniMax, Kling, Seedance, Gemini Omni, HappyWan). Use whenever the user wants an image, a video clip, an edit from reference images, a price for generation, or a batch of either.
---

# ivg

`ivg` is the only way to generate images and videos here. It picks the cheapest working route, uploads reference files itself, quotes prices in zł, and saves files with a receipt. Everything about models lives in the CLI, so ask it:

```bash
ivg models                 # all models, one line each, with a starting price
ivg models seedance-2.5    # one model: settings, limits, routes, prices
ivg price video -m kling-4.0 -p "..." -d 5      # quote, sends nothing
ivg price video -p "..." -d 10 --resolution 720p   # no model: compare all
```

Add `--json` to any command for machine-readable output.

## Images (wait by default)

```bash
ivg image -p "prompt" [-m nano-banana-3] [--aspect 16:9] [--resolution 2K] [-r ref.png]... [-o out/dir/or/file.png]
```

Model-specific settings that have no flag go in `--param key=value` (see `ivg models MODEL`). Initial image requests need no confirmation.

## Videos (return a job id at once)

```bash
ivg video -p "prompt" [-m minimax-h3] [-d 6] [--resolution 720p] [--aspect 9:16] [-r file]... [--first-frame f] [--last-frame f] [-o ...]
ivg wait JOB_ID        # run this as a BACKGROUND command; it is silent until the job ends
```

`ivg wait` exits 0 done, 1 failed, 2 needs confirmation, 3 still running after 25 min (run it again). When it ends, read its output: file paths, a frame grid (`*.grid.jpg`, look at it to see the video), the receipt, and any mismatch between what was asked and what came back.

## Rules

- Reference files: local paths or https URLs with `-r`. Cite them in the prompt as `@image1`, `@video1`, `@audio1` in the order given; ivg converts them per model.
- A video quoted over 3 zł waits for confirmation. Show the user the price, and after they agree run `ivg confirm JOB_ID`. If the user already approved this spend in chat, pass `--approved-in-chat "<their words>"` instead.
- For Seedream 5.5 and Grok Imagine Image 2.0, ivg automatically uses KovAPI after a clear OpenPix rejection or uncharged or refunded failure if the key is configured and the revised job or batch total is at most 3 zł. Do not start a second job.
- For a backup above 3 zł, unclear billing, or a switch between video lines, show the proposed price and wait for approval before `ivg confirm JOB_ID`. Use `ivg drop JOB_ID` to decline.
- A job in state `unknown` may have been charged. Never re-run it blindly: tell the user, check `ivg balance`. If it only ran past its time limit, ivg keeps checking it for 24 hours and saves it if it finishes; `ivg status ID` checks now.
- Batches: a JSON array of jobs with the same keys as the flags (`model`, `prompt`, `refs`, `duration`, `out`, ...; `kind` if no model). `ivg price --batch file.json` to quote, `ivg batch file.json` to run (one `ivg confirm b-...` if videos total over 3 zł), then `ivg wait b-...` in the background.
- Other commands: `ivg jobs`, `ivg status ID`, `ivg result ID`, `ivg prices`, `ivg balance`.
- Default output folder: `~/ivg-output/YYYY-MM-DD/`. Nothing is deleted automatically.
