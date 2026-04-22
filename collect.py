from __future__ import annotations

import argparse
import csv
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import openreview


def parse_iso_date(date_str: str, end_of_day: bool = False) -> int:
    """
    Convert YYYY-MM-DD to epoch milliseconds (UTC).
    """
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999000)
    dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def ms_to_iso(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def unwrap_value(value: Any) -> Any:
    """
    OpenReview content fields are often stored as {"value": ...}.
    """
    if isinstance(value, dict) and "value" in value:
        return unwrap_value(value["value"])
    if isinstance(value, dict):
        return {k: unwrap_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap_value(v) for v in value]
    return value


def get_content_value(content: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in content:
            return unwrap_value(content[key])
    return None


def normalize_note_content(content: Dict[str, Any]) -> Dict[str, Any]:
    return {k: unwrap_value(v) for k, v in (content or {}).items()}


def ensure_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def first_non_empty(content: Dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = get_content_value(content, key)
        if value not in (None, "", [], {}):
            return value
    return None


class OpenReviewReviewCollector:
    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        baseurl: str = "https://api2.openreview.net",
        start_date: str = "2025-01-01",
        end_date: str = "2026-12-31",
        reply_types: Sequence[str] = ("Official_Review",),
        request_pause_seconds: float = 0.0,
        max_retries: int = 3,
        latest_only: bool = True,
    ) -> None:
        self.client = self._make_client(baseurl, username, password)
        self.start_ms = parse_iso_date(start_date)
        self.end_ms = parse_iso_date(end_date, end_of_day=True)
        self.reply_types = tuple(reply_types)
        self.request_pause_seconds = request_pause_seconds
        self.max_retries = max_retries
        self.latest_only = latest_only

    @staticmethod
    def _make_client(
        baseurl: str,
        username: Optional[str],
        password: Optional[str],
    ) -> openreview.api.OpenReviewClient:
        if username and password:
            return openreview.api.OpenReviewClient(
                baseurl=baseurl,
                username=username,
                password=password,
            )
        return openreview.api.OpenReviewClient(baseurl=baseurl)

    def _call_with_retry(self, func, *args, **kwargs):
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                last_error = exc
                if attempt == self.max_retries:
                    raise
                sleep_for = min(2 ** (attempt - 1), 8)
                print(f"[warn] attempt {attempt} failed: {exc}; retrying in {sleep_for}s")
                time.sleep(sleep_for)
        raise last_error

    def _get_submission_name(self, venue_id: str) -> str:
        venue_group = self._call_with_retry(self.client.get_group, venue_id)
        content = getattr(venue_group, "content", {}) or {}
        submission_name = get_content_value(content, "submission_name")
        if not submission_name:
            raise ValueError(
                f"Could not determine submission_name for venue '{venue_id}'. "
                "Check that this is an API v2 venue and that the ID is correct."
            )
        return str(submission_name)

    def get_submissions(self, venue_id: str) -> List[Any]:
        submission_name = self._get_submission_name(venue_id)
        invitation = f"{venue_id}/-/{submission_name}"
        submissions = self._call_with_retry(
            self.client.get_all_notes,
            invitation=invitation,
            details="replies",
        )
        if self.request_pause_seconds:
            time.sleep(self.request_pause_seconds)
        return list(submissions)

    def _match_reply_type(self, reply: Dict[str, Any]) -> Optional[str]:
        invitations = ensure_list(reply.get("invitations"))
        if not invitations and reply.get("invitation"):
            invitations = [reply["invitation"]]

        for invitation in invitations:
            invitation = str(invitation)
            for reply_type in self.reply_types:
                if invitation.endswith(reply_type):
                    return reply_type
        return None

    def _in_date_window(self, note_dict: Dict[str, Any]) -> bool:
        cdate = note_dict.get("cdate") or note_dict.get("tcdate") or note_dict.get("mdate")
        if cdate is None:
            return True
        return self.start_ms <= int(cdate) <= self.end_ms

    def _review_sort_key(self, row: Dict[str, Any]) -> Tuple[int, int]:
        cdate = row.get("review_cdate_ms") or 0
        tmdate = row.get("review_tmdate_ms") or 0
        return (int(cdate), int(tmdate))

    def _looks_like_acl_commitment_venue(self, venue_id: str) -> bool:
        return venue_id in {
            "aclweb.org/ACL/2025/Conference",
            "aclweb.org/ACL/2026/Conference",
            "EMNLP/2025/Conference",
            "EMNLP/2026/Conference",
            "aclweb.org/NAACL/2025/Conference",
            "aclweb.org/AACL-IJCNLP/2025/ARR_Commitment",
        }

    def _logical_review_key(self, row: Dict[str, Any]) -> Tuple[Any, ...]:
        primary_signature = row["review_signatures"][0] if row["review_signatures"] else None
        return (
            row["venue_id"],
            row["forum_id"],
            row["reply_type"],
            primary_signature,
        )

    def _is_publicly_readable(self, row: Dict[str, Any]) -> bool:
        readers = {str(reader) for reader in row.get("review_readers", [])}
        return "everyone" in readers

    def _row_from_submission_and_reply(
        self,
        venue_id: str,
        submission: Any,
        reply: Dict[str, Any],
        reply_type: str,
    ) -> Dict[str, Any]:
        submission_content = normalize_note_content(getattr(submission, "content", {}) or {})
        reply_content = normalize_note_content(reply.get("content", {}) or {})

        forum_id = getattr(submission, "forum", None) or getattr(submission, "id", None)
        review_signatures = ensure_list(reply.get("signatures"))
        review_readers = ensure_list(reply.get("readers"))
        review_writers = ensure_list(reply.get("writers"))

        row = {
            "venue_id": venue_id,
            "submission_id": getattr(submission, "id", None),
            "forum_id": forum_id,
            "submission_number": getattr(submission, "number", None),
            "paper_title": get_content_value(submission_content, "title"),
            "paper_abstract": get_content_value(submission_content, "abstract"),
            "paper_authors": get_content_value(submission_content, "authors"),
            "paper_authorids": get_content_value(submission_content, "authorids"),
            "paper_keywords": get_content_value(submission_content, "keywords"),
            "paper_pdf": get_content_value(submission_content, "pdf"),
            "paper_venue": get_content_value(submission_content, "venue"),
            "paper_venueid": get_content_value(submission_content, "venueid"),
            "review_id": reply.get("id"),
            "reply_type": reply_type,
            "review_invitation": reply.get("invitation"),
            "review_invitations": ensure_list(reply.get("invitations")),
            "review_signatures": review_signatures,
            "review_readers": review_readers,
            "review_writers": review_writers,
            "review_cdate_ms": reply.get("cdate"),
            "review_tmdate_ms": reply.get("tmdate"),
            "review_mdate_ms": reply.get("mdate"),
            "review_cdate_iso": ms_to_iso(reply.get("cdate")),
            "review_tmdate_iso": ms_to_iso(reply.get("tmdate")),
            "review_mdate_iso": ms_to_iso(reply.get("mdate")),
            "review_title": first_non_empty(reply_content, ["title"]),
            "review_text": first_non_empty(
                reply_content,
                [
                    "review",
                    "main_review",
                    "summary",
                    "comments_to_author",
                    "comments",
                    "comment",
                ],
            ),
            "review_strengths": first_non_empty(reply_content, ["strengths"]),
            "review_weaknesses": first_non_empty(reply_content, ["weaknesses"]),
            "review_questions": first_non_empty(reply_content, ["questions"]),
            "review_limitations": first_non_empty(reply_content, ["limitations"]),
            "review_rating": first_non_empty(
                reply_content,
                ["rating", "recommendation", "overall_assessment", "overall"],
            ),
            "review_confidence": first_non_empty(reply_content, ["confidence"]),
            "review_soundness": first_non_empty(reply_content, ["soundness"]),
            "review_novelty": first_non_empty(reply_content, ["novelty"]),
            "review_presentation": first_non_empty(reply_content, ["presentation"]),
            "review_empirical_novelty": first_non_empty(
                reply_content, ["empirical_novelty_and_significance"]
            ),
            "review_content_raw": reply_content,
        }
        return row

    def collect_for_venue(self, venue_id: str) -> List[Dict[str, Any]]:
        submissions = self.get_submissions(venue_id)
        rows: List[Dict[str, Any]] = []
        total_replies = 0
        total_matching_type = 0
        total_in_window = 0

        for submission in submissions:
            details = getattr(submission, "details", {}) or {}
            replies = details.get("replies", []) or []
            total_replies += len(replies)

            for reply in replies:
                reply_type = self._match_reply_type(reply)
                if not reply_type:
                    continue
                total_matching_type += 1
                if not self._in_date_window(reply):
                    continue
                total_in_window += 1

                row = self._row_from_submission_and_reply(
                    venue_id=venue_id,
                    submission=submission,
                    reply=reply,
                    reply_type=reply_type,
                )
                rows.append(row)

        if self.latest_only:
            deduped: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
            for row in rows:
                key = self._logical_review_key(row)
                current = deduped.get(key)
                if current is None or self._review_sort_key(row) > self._review_sort_key(current):
                    deduped[key] = row
            rows = list(deduped.values())

        public_rows = sum(1 for row in rows if self._is_publicly_readable(row))
        restricted_rows = len(rows) - public_rows

        print(
            f"[info] {venue_id}: {len(submissions)} submissions, "
            f"{total_replies} replies, {total_matching_type} matching reply-type notes, "
            f"{total_in_window} matching date window, {len(rows)} rows after dedup, "
            f"{public_rows} public rows, {restricted_rows} restricted-reader rows"
        )

        if not rows and self._looks_like_acl_commitment_venue(venue_id):
            print(
                f"[warn] {venue_id}: this is a *CL commitment venue, not the ARR review venue. "
                "Its replies are typically decisions/meta-reviews, not Official_Review notes."
            )
            print(
                "[warn] Use the corresponding ARR venue to scrape reviews, and note that "
                "many *CL reviews are not publicly visible unless your account has access."
            )
        elif not rows and total_matching_type == 0 and total_replies > 0:
            print(
                f"[warn] {venue_id}: replies were found, but none matched reply types "
                f"{self.reply_types}. Try --reply-type Meta_Review if you want meta-reviews."
            )
        elif not rows and total_matching_type > 0 and total_in_window == 0:
            print(
                f"[warn] {venue_id}: matching review-type replies exist, but none fell inside "
                f"{ms_to_iso(self.start_ms)} .. {ms_to_iso(self.end_ms)}. Check your date range."
            )
        elif rows and restricted_rows > 0 and public_rows == 0:
            print(
                f"[warn] {venue_id}: every collected review has restricted readers. "
                "This account is only seeing reviews whose readers include one of its groups "
                "(for example author/reviewer/committee groups); the venue is not exposing "
                "public reviews to everyone."
            )
        elif rows and restricted_rows > 0:
            print(
                f"[warn] {venue_id}: some collected reviews have restricted readers, so this run "
                "may still be incomplete for users without venue-level access."
            )

        return rows

    def collect(self, venue_ids: Sequence[str]) -> List[Dict[str, Any]]:
        all_rows: List[Dict[str, Any]] = []
        for venue_id in venue_ids:
            print(f"[info] collecting {venue_id}")
            try:
                venue_rows = self.collect_for_venue(venue_id)
            except Exception as exc:
                print(f"[error] {venue_id}: {exc}")
                continue
            print(f"[info] {venue_id}: collected {len(venue_rows)} matching reviews")
            all_rows.extend(venue_rows)

        return sorted(
            all_rows,
            key=lambda row: (
                row["venue_id"],
                row["submission_number"] or 0,
                row["review_cdate_ms"] or 0,
            ),
        )


def write_jsonl(rows: Iterable[Dict[str, Any]], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_csv(rows: Sequence[Dict[str, Any]], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    rows_for_csv: List[Dict[str, Any]] = []
    all_keys = set()

    for row in rows:
        flat_row = dict(row)
        for key in (
            "paper_authors",
            "paper_authorids",
            "paper_keywords",
            "review_signatures",
            "review_readers",
            "review_writers",
            "review_invitations",
        ):
            flat_row[key] = json.dumps(flat_row.get(key), ensure_ascii=False)
        flat_row["review_content_raw"] = json.dumps(
            flat_row.get("review_content_raw"), ensure_ascii=False
        )
        rows_for_csv.append(flat_row)
        all_keys.update(flat_row.keys())

    fieldnames = sorted(all_keys)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_for_csv)


def default_review_txt_dir(jsonl_path: str | Path) -> Path:
    jsonl_path = Path(jsonl_path)
    return jsonl_path.with_name(f"{jsonl_path.stem}_txt")


def sanitize_path_component(value: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("._-")
    return text or fallback


def format_review_text_value(value: Any) -> Optional[str]:
    value = unwrap_value(value)
    if value in (None, "", [], {}):
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, list):
        parts = [format_review_text_value(item) for item in value]
        parts = [part for part in parts if part]
        return "\n".join(parts) if parts else None
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            formatted = format_review_text_value(item)
            if formatted:
                label = key.replace("_", " ").strip().title()
                parts.append(f"{label}\n{formatted}")
        return "\n\n".join(parts) if parts else None
    return str(value)


def build_review_text_body(row: Dict[str, Any]) -> str:
    sections: List[str] = []
    canonical_sections = [
        ("Title", row.get("review_title")),
        ("Review", row.get("review_text")),
        ("Strengths", row.get("review_strengths")),
        ("Weaknesses", row.get("review_weaknesses")),
        ("Questions", row.get("review_questions")),
        ("Limitations", row.get("review_limitations")),
    ]

    for label, value in canonical_sections:
        formatted = format_review_text_value(value)
        if formatted:
            sections.append(f"{label}\n{formatted}")

    if sections:
        return "\n\n".join(sections).strip() + "\n"

    ignored_keys = {
        "code_of_conduct",
        "confidence",
        "contribution",
        "empirical_novelty_and_significance",
        "flag_for_ethics_review",
        "novelty",
        "overall",
        "overall_assessment",
        "presentation",
        "rating",
        "recommendation",
        "soundness",
    }
    raw_content = row.get("review_content_raw")
    if isinstance(raw_content, dict):
        for key, value in raw_content.items():
            if key in ignored_keys:
                continue
            formatted = format_review_text_value(value)
            if formatted:
                label = key.replace("_", " ").strip().title()
                sections.append(f"{label}\n{formatted}")

    return ("\n\n".join(sections).strip() + "\n") if sections else ""


def write_review_texts(rows: Sequence[Dict[str, Any]], base_dir: str | Path) -> int:
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    for index, row in enumerate(rows, start=1):
        venue_dir = base_dir / sanitize_path_component(row.get("venue_id"), "venue")
        venue_dir.mkdir(parents=True, exist_ok=True)

        submission_number = row.get("submission_number")
        if isinstance(submission_number, int):
            submission_part = f"submission_{submission_number:05d}"
        else:
            submission_part = "submission_unknown"

        review_id = sanitize_path_component(row.get("review_id"), f"review_{index:06d}")
        filename = f"{index:06d}__{submission_part}__{review_id}.txt"

        text_path = venue_dir / filename
        text_path.write_text(build_review_text_body(row), encoding="utf-8")

    return len(rows)


def load_venues_from_args(venues: Sequence[str], venues_file: Optional[str]) -> List[str]:
    result = list(venues)
    if venues_file:
        with open(venues_file, "r", encoding="utf-8") as f:
            result.extend(
                line.strip()
                for line in f
                if line.strip() and not line.lstrip().startswith("#")
            )

    deduped = []
    seen = set()
    for venue in result:
        if venue not in seen:
            seen.add(venue)
            deduped.append(venue)

    if not deduped:
        raise SystemExit("No venue IDs were provided. Use --venue or --venues-file.")
    return deduped


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect OpenReview reviews for papers from 2025 to 2026."
    )
    parser.add_argument(
        "--venue",
        action="append",
        default=[],
        help="Venue ID, e.g. ICLR.cc/2026/Conference. Repeatable.",
    )
    parser.add_argument(
        "--venues-file",
        help="Text file with one venue ID per line.",
    )
    parser.add_argument(
        "--start-date",
        default="2025-01-01",
        help="Inclusive UTC date filter for review creation time. Format: YYYY-MM-DD",
    )
    parser.add_argument(
        "--end-date",
        default="2026-12-31",
        help="Inclusive UTC date filter for review creation time. Format: YYYY-MM-DD",
    )
    parser.add_argument(
        "--reply-type",
        action="append",
        default=["Official_Review"],
        help=(
            "Review-like reply type suffix to collect. "
            "Examples: Official_Review, Meta_Review. Repeatable."
        ),
    )
    parser.add_argument(
        "--jsonl",
        default="openreview_reviews_2025_2026.jsonl",
        help="Output JSONL path.",
    )
    parser.add_argument(
        "--csv",
        default="openreview_reviews_2025_2026.csv",
        help="Output CSV path.",
    )
    parser.add_argument(
        "--txt-dir",
        help=(
            "Directory for one standalone .txt file per review. "
            "Defaults to a sibling of --jsonl with a _txt suffix."
        ),
    )
    parser.add_argument(
        "--baseurl",
        default="https://api2.openreview.net",
        help="OpenReview API v2 base URL.",
    )
    parser.add_argument(
        "--username",
        default=os.getenv("OPENREVIEW_USERNAME"),
        help=(
            "OpenReview username. Defaults to OPENREVIEW_USERNAME. "
            "Using environment variables is safer than hardcoding credentials."
        ),
    )
    parser.add_argument(
        "--password",
        default=os.getenv("OPENREVIEW_PASSWORD"),
        help=(
            "OpenReview password. Defaults to OPENREVIEW_PASSWORD. "
            "Prefer environment variables to avoid exposing secrets in shell history."
        ),
    )
    parser.add_argument(
        "--request-pause-seconds",
        type=float,
        default=0.0,
        help="Optional pause after each venue fetch.",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Retries for transient request failures.",
    )
    parser.add_argument(
        "--keep-all-matching-notes",
        action="store_true",
        help="Do not deduplicate multiple revisions; keep all matching review notes.",
    )
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    venue_ids = load_venues_from_args(args.venue, args.venues_file)

    collector = OpenReviewReviewCollector(
        username=args.username,
        password=args.password,
        baseurl=args.baseurl,
        start_date=args.start_date,
        end_date=args.end_date,
        reply_types=args.reply_type,
        request_pause_seconds=args.request_pause_seconds,
        max_retries=args.max_retries,
        latest_only=not args.keep_all_matching_notes,
    )

    rows = collector.collect(venue_ids)
    write_jsonl(rows, args.jsonl)
    write_csv(rows, args.csv)
    txt_dir = Path(args.txt_dir) if args.txt_dir else default_review_txt_dir(args.jsonl)
    write_review_texts(rows, txt_dir)

    print(f"[done] wrote {len(rows)} rows to {args.jsonl}, {args.csv}, and {txt_dir}/")


if __name__ == "__main__":
    main()
