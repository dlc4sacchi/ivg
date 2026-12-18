# ivg

A command-line tool that lets AI agents make images and videos. Agents name a model and describe the job. ivg picks the cheapest provider line that can do it, uploads reference files, quotes the price, waits for approval when needed and saves the results with a receipt.

It was built for one person's agent setup, so some choices are opinionated: prices are shown in Polish złoty, and the confirmation threshold is 3 zł. It has no dependencies beyond Python 3.13 and ffmpeg.

## What it does

- **One interface, many models.** Images: Nano Banana 3, GPT Image 2.6 (Sunburst, Flare), Grok Imagine Image, Seedream 5.5, Midjourney v8.2. Videos: MiniMax H3, Gemini Omni Flash, Kling 4.0 and 4.0 Flash, Seedance 2.5 and 2.5 Flash, Grok Imagine Video, HappyWan, Veo 3.1. `ivg models` lists them and `ivg models MODEL` shows every setting and limit.
- **Cheapest working route.** Seedance has several provider lines with different prices and limits. ivg drops the lines that can't do the job (length, resolution, reference count, frames, audio) and picks the cheapest. Stable lines win ties.
- **Live prices.** Read from the providers' public price lists and converted at the day's NBP exchange rate. `ivg price ...` quotes one job, `ivg price --batch file.json` a batch, `ivg prices` the whole rate card.
- **Spending guard.** A video quoted over 3 zł waits for `ivg confirm`, unless the user already approved it in chat (`--approved-in-chat "<their words>"`, recorded in the receipt). Switching video lines still requires confirmation.
- **Never pays twice.** Paid requests are sent once. If the outcome is unclear, the job becomes `unknown` and is not resent. A job that only runs past its time limit is still checked for 24 hours and saved if it finishes.
- **Hidden plumbing.** Local reference images, videos and audio are uploaded automatically. Prompts cite them as `@image1`, `@video1`, `@audio1`, and ivg converts the tags for each model.
- **Checked results.** Each output gets a `*.receipt.json`, an ffprobe check against what was asked (length, size, aspect, sound) and, for videos, a frame grid.
- **Background-friendly.** Videos return a job id immediately. `ivg wait ID` is silent until the job ends, so an agent can run it in the background. A small worker service downloads results before the provider deletes them.

## Providers

- **[OpenPix](https://openpix.cc)** is the main provider for every model. Prices are in OpenPix credits (1 credit = ¥1).
- **[KovAPI](https://kovapi.com)** runs Veo 3.1 and is the backup route for every other model it also sells, usually at a higher price. A backup is used only when OpenPix fails a job or can't take it. Images switch automatically after a clear rejection or an uncharged or refunded failure, if the job or batch total stays at most 3 zł; otherwise, and for every video, the job waits for `ivg confirm` with the KovAPI price. Uncertain submissions are never retried automatically. KovAPI prices are in USD; the daily check compares them with KovAPI's published list.

## Install

```bash
git clone https://github.com/dlc4sacchi/ivg && cd ivg
uv build --wheel && uv tool install dist/ivg-*.whl     # puts `ivg` on PATH
```

Keys live in `~/.config/ivg/` (directory 700, files 600) and never in the repo:

| File | What |
|---|---|
| `openpix-key-<hostname>` or `openpix-key` | OpenPix API key (or env `IVG_OPENPIX_KEY`) |
| `openpix-account.json` | `{"username": ..., "password": ...}`, only for `ivg balance` |
| `kovapi-key` | KovAPI key, needed for Veo 3.1 and the backup routes (or env `IVG_KOVAPI_KEY`) |

Then start the worker and save the first price baseline:

```bash
cp systemd/ivg-worker.service ~/.config/systemd/user/
systemctl --user enable --now ivg-worker
ivg sync --check
```

## Use

```bash
ivg models                                   # what's available
ivg image -p "a red paper boat at dawn"      # waits and prints the file path
ivg price video -m seedance-2.5 -p "..." -d 10 --resolution 1080p
ivg video -m kling-4.0-flash -p "the boat drifts @image1" -r boat.png -d 5
ivg wait v-abc123                            # 0 done, 1 failed, 2 needs confirmation, 3 still running
ivg batch jobs.json                          # one quote, one confirmation
ivg jobs --state attention                   # what needs a decision
```

Results go to `--out` or `~/ivg-output/YYYY-MM-DD/` and are never deleted automatically. `--json` gives machine-readable output.

`skill/SKILL.md` is a short agent skill that points agents at the CLI.

## Daily check

`ivg sync --check` compares live prices and lines with the last accepted baseline. A major change is a price move over 30%, a line that is gone or unreachable, or a new Seedance line. With `--todoist` a major change becomes a Todoist task due today (needs the `td` CLI). `ivg sync --accept` takes the current state as the new baseline. New lines are never used until they are added by hand in `src/ivg/catalog.py`.

The same set of changes only becomes a task once, so a daily run stays quiet until something new happens. To run it every morning at 09:00 (on one machine only, to avoid duplicate tasks):

```bash
cp systemd/ivg-sync.service systemd/ivg-sync.timer ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now ivg-sync.timer
```

## Data

- `~/.local/share/ivg/`: `jobs.db` (SQLite job list), `cache/` (prices, line limits, exchange rates), `locks/`, `sync-baseline.json`.
- `src/ivg/data/`: bundled price and capability snapshots, used only when a provider can't be reached.

## Tests

```bash
uv run pytest
```

Offline: a fake provider and the bundled snapshots.
