# OpenReview Review Collector

Small script for collecting OpenReview review notes for one or more venues and exporting them as:

- `JSONL`
- `CSV`
- one `.txt` file per review

## Install

Create a virtual environment if you want, then install the dependency with:

```bash
pip install -r requirements.txt
```

Equivalent direct install:

```bash
pip install openreview-py
```

## Credentials

The script supports anonymous access when a venue exposes public reviews, but some venues or notes may only be visible from a logged-in OpenReview account.

Prefer environment variables instead of hardcoding credentials or passing a password on the command line:

```bash
export OPENREVIEW_USERNAME="your_email@example.com"
export OPENREVIEW_PASSWORD="your_password"
```

## Usage

Collect reviews for a single venue:

```bash
python collect.py --venue ICLR.cc/2026/Conference
```

Collect multiple venues listed in [`config/venues.txt`](config/venues.txt):

```bash
python collect.py --venues-file config/venues.txt
```

Write results to custom output paths:

```bash
python collect.py \
  --venue ICLR.cc/2026/Conference \
  --jsonl data/reviews.jsonl \
  --csv data/reviews.csv \
  --txt-dir data/review_txt
```

Collect meta-reviews instead of official reviews:

```bash
python collect.py --venue ICLR.cc/2026/Conference --reply-type Meta_Review
```

## What the script does

For each venue, the script:

1. fetches submissions from OpenReview
2. reads reply notes attached to each submission
3. filters replies by type and date range
4. deduplicates multiple revisions by default
5. writes the final rows to `JSONL`, `CSV`, and plain-text files

Run `python collect.py --help` to see all options.

## GitHub Safety Notes

- `collect.py` does not contain hardcoded personal credentials.
- Do not commit real usernames, passwords, or `.env` files.
- The included `.gitignore` skips common generated outputs and local secret files.
- Be careful with exported review data: if you run the script with an authenticated account, some collected notes may be visible only because your account has access.
