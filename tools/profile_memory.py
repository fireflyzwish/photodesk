#!/usr/bin/env python3
"""Профилирование памяти PhotoDesk (T1.11)."""

from __future__ import annotations

import argparse
import os
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication


def rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return rss / (1024 * 1024)
    return rss / 1024


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("PHOTODESK_HOME", str(Path(args.db).parent / "phome"))
    app = QApplication([])
    from pathlib import Path as P

    from app.main_window import MainWindow
    data_dir = P(os.environ["PHOTODESK_HOME"])
    data_dir.mkdir(parents=True, exist_ok=True)
    win = MainWindow(data_dir)
    win.show()
    app.processEvents()

    samples = []
    t0 = time.monotonic()
    while time.monotonic() - t0 < args.seconds:
        app.processEvents()
        time.sleep(0.5)
        samples.append((time.monotonic() - t0, rss_mb()))

    lines = ["# Memory profile", f"DB: {args.db}", f"Duration: {args.seconds}s", ""]
    lines.append("| t (s) | RSS (MB) |")
    lines.append("|---|---|")
    for t, r in samples:
        lines.append(f"| {t:.1f} | {r:.1f} |")
    lines.append(f"\nPeak RSS: {max(r for _, r in samples):.1f} MB")
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()