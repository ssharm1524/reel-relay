"""Transcribe stored reels that have no transcript: python -m server.retranscribe [--dry-run]"""
import argparse
import logging

from . import ingest, store


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.retranscribe")
    parser.add_argument("--dry-run", action="store_true", help="list the reels, change nothing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    store.init_db()
    reels = store.reels_missing_transcript()
    print(f"{len(reels)} reel(s) without a transcript")
    failed = 0
    for reel in reels:
        if args.dry_run:
            print(f"  {reel['id']}  {reel.get('title') or reel['url']}")
            continue
        ok, detail = ingest.retranscribe(reel["id"], reel["url"])
        failed += not ok
        print(f"  {reel['id']}  {'ok    ' if ok else 'FAILED'}  {detail}", flush=True)
    if not args.dry_run:
        print(f"done: {len(reels) - failed} transcribed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
