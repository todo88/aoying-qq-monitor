"""Run one polling cycle and save notification state to a dedicated branch."""

import argparse
import logging
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from itertools import islice
from pathlib import Path

from binance_alert import (
    BATCH_SIZE, DEFAULT_PORTFOLIO, DAY_MS, fetch_records, history_windows, now_ms,
    prepare_state, save_snapshot, send_pending, set_up_sender, snapshot, snapshot_start,
)


STATE_BRANCH = "monitor-state"
STATE_FILENAME = "monitor.sqlite3"
CHECKPOINT_MS = 60 * 60_000
RETENTION_MS = 14 * DAY_MS
CATCHUP_BUDGET_SECONDS = 85
HISTORY_EMAIL_LIMIT = 120


def git(directory, *args, **options):
    return subprocess.run(("git", "-C", str(directory), *args), check=True, **options)


def prepare_worktree(repository, worktree):
    branch_ref = f"refs/heads/{STATE_BRANCH}"
    probe = subprocess.run(
        ("git", "-C", str(repository), "ls-remote", "--exit-code", "origin", branch_ref),
        stdout=subprocess.DEVNULL,
    )
    if probe.returncode == 0:
        git(repository, "fetch", "--no-tags", "origin", branch_ref)
        git(repository, "worktree", "add", "--detach", str(worktree), "FETCH_HEAD")
    elif probe.returncode == 2:
        git(repository, "worktree", "add", "--detach", str(worktree), "HEAD")
        git(worktree, "switch", "--orphan", STATE_BRANCH)
    else:
        probe.check_returncode()


def persist_state(repository, worktree):
    git(worktree, "add", "--", STATE_FILENAME)
    diff = subprocess.run(("git", "-C", str(worktree), "diff", "--cached", "--quiet"))
    if diff.returncode == 0:
        return
    if diff.returncode != 1:
        diff.check_returncode()
    git(
        worktree, "-c", "user.name=github-actions[bot]",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", "Update Binance monitor state",
    )
    revision = git(worktree, "rev-parse", "HEAD", capture_output=True, text=True).stdout.strip()
    for attempt in range(3):
        try:
            # The checkout action scopes its Git credentials to the main checkout.
            git(repository, "push", "origin", f"{revision}:refs/heads/{STATE_BRANCH}")
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            time.sleep(3)


def run_cycle(db, pid, mode, send, persist):
    prepare_state(db)
    state = db.execute("SELECT latest_scan FROM monitor WHERE portfolio = ?", (pid,)).fetchone()
    if mode == "monitor" and state is None:
        raise SystemExit("尚未建立监控基准，请先手动运行 test 模式")

    end = now_ms()
    if mode == "test":
        records = snapshot(db, pid, end) if state is None else list(islice(fetch_records(pid, 1), 1))
        logging.info("币安组合 %s 读取成功，本轮取得 %d 条公开记录。", pid, len(records))
        print(send("币安带单云端提醒测试", "你已收到 GitHub Actions 云端测试邮件。后续提醒将由云端任务发出。"))
        if state is None:
            save_snapshot(db, pid, end, records)
            persist()
            logging.info("云端监控基准已保存，下次定时运行起检查新记录。")
        return

    def deliver(since=0, limit=BATCH_SIZE, prefix=""):
        before = db.total_changes
        send_pending(db, pid, lambda title, body: send(prefix + title, body), since=since, limit=limit)
        if db.total_changes != before:
            persist()

    scan_started = time.monotonic()
    checkpoint = state[0]
    recent_start = end - DAY_MS
    catching_up = checkpoint < recent_start
    if catching_up:
        # A short first pass can deliver recent trades while the older scan resumes from its own checkpoint.
        latest = list(islice(fetch_records(pid, 1, start=recent_start, end=end), BATCH_SIZE))
        before = db.total_changes
        save_snapshot(db, pid, checkpoint, latest)
        if db.total_changes > before + 1:
            persist()
        deliver(since=recent_start)

    start = snapshot_start(db, pid, end)
    segment_end = checkpoint
    for segment_end, records in history_windows(pid, start, end):
        before = db.total_changes
        save_snapshot(db, pid, segment_end, records)
        changed = db.total_changes > before + 1
        if changed or segment_end - checkpoint >= CHECKPOINT_MS:
            with db:
                db.execute(
                    "DELETE FROM operations WHERE portfolio = ? AND pending = 0 AND updated < ?",
                    (pid, end - RETENTION_MS),
                )
            # Publish pending records before any SMTP delivery.
            persist()
            checkpoint = max(checkpoint, segment_end)
        if segment_end < end and time.monotonic() - scan_started >= CATCHUP_BUDGET_SECONDS:
            break

    if catching_up:
        deliver(limit=HISTORY_EMAIL_LIMIT, prefix="【补查】")
    else:
        deliver()
    if segment_end < end:
        persist()
        raise SystemExit("历史积压已分段保存，下次运行会从已完成时段继续补查")
    logging.info("监控检查完成。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("test", "monitor"), required=True)
    parser.add_argument("--worktree", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if not all(os.environ.get(key, "").strip() for key in ("QQ_EMAIL", "QQ_SMTP_CODE")):
        parser.error("先在 GitHub Actions Secrets 中设置 QQ_EMAIL 和 QQ_SMTP_CODE")
    email_sender = set_up_sender(True, False)
    repository = Path(__file__).resolve().parent
    prepare_worktree(repository, args.worktree)
    with closing(sqlite3.connect(args.worktree / STATE_FILENAME, timeout=45)) as db:
        run_cycle(
            db, DEFAULT_PORTFOLIO, args.mode, email_sender,
            lambda: persist_state(repository, args.worktree),
        )


if __name__ == "__main__":
    main()
