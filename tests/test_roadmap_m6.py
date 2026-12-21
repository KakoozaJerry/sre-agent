"""ROADMAP M6.1: finding F-07's boundary, kept in code.

``FileLogsBackend`` used to read any path its caller named, the
whole file at once, with a strict UTF-8 decode. These tests pin
what it does now: an optional folder pin checked when the backend
is built and again on every read, plain files only (no folder,
device or named pipe, and no hang on one), a bounded read of the
newest part of a large file, and bad bytes replaced, not fatal.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from sre_agent.security_review.findings import SECURITY_FINDINGS
from sre_agent.tools import (
    MAX_LOG_FILE_BYTES,
    MAX_LOG_FILE_LINES,
    FileLogsBackend,
    LogFileRefused,
    SearchLogsRequest,
    ToolLayer,
)

needs_posix = pytest.mark.skipif(
    sys.platform == "win32", reason="symbolic links and named pipes are POSIX here"
)


def _messages(backend: FileLogsBackend) -> list[str]:
    return [e.message for e in backend.search(SearchLogsRequest())]


# --- the folder pin -----------------------------------------------------------


def test_a_file_inside_the_allowed_folder_is_read(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "app.log").write_text("checkout timeout\n", encoding="utf-8")
    backend = FileLogsBackend("app.log", allowed_dir=logs)
    assert _messages(backend) == ["checkout timeout"]
    # An absolute path inside the folder works the same way.
    backend = FileLogsBackend(logs / "app.log", allowed_dir=logs)
    assert _messages(backend) == ["checkout timeout"]


def test_a_dotdot_path_out_of_the_folder_is_refused_when_built(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (tmp_path / "secret.txt").write_text("not a log\n", encoding="utf-8")
    with pytest.raises(LogFileRefused, match="outside the allowed folder"):
        FileLogsBackend("../secret.txt", allowed_dir=logs)
    with pytest.raises(LogFileRefused, match="outside the allowed folder"):
        FileLogsBackend("/etc/passwd", allowed_dir=logs)


def test_the_refusal_does_not_repeat_the_path(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    with pytest.raises(LogFileRefused) as caught:
        FileLogsBackend("../../planted-name", allowed_dir=logs)
    assert "planted-name" not in str(caught.value)


def test_the_allowed_folder_must_be_a_folder(tmp_path: Path) -> None:
    not_a_folder = tmp_path / "file.txt"
    not_a_folder.write_text("x", encoding="utf-8")
    with pytest.raises(LogFileRefused, match="not a folder"):
        FileLogsBackend("app.log", allowed_dir=not_a_folder)
    with pytest.raises(LogFileRefused, match="not a folder"):
        FileLogsBackend("app.log", allowed_dir=tmp_path / "missing")


@needs_posix
def test_a_link_out_of_the_folder_is_refused_when_built(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text("outside\n", encoding="utf-8")
    (logs / "app.log").symlink_to(outside)
    with pytest.raises(LogFileRefused, match="outside the allowed folder"):
        FileLogsBackend("app.log", allowed_dir=logs)


@needs_posix
def test_a_link_swapped_in_after_building_is_refused_on_read(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text("outside line\n", encoding="utf-8")
    backend = FileLogsBackend("app.log", allowed_dir=logs)  # no file yet: fine
    assert _messages(backend) == []
    (logs / "app.log").symlink_to(outside)
    with pytest.raises(LogFileRefused, match="outside the allowed folder"):
        backend.search(SearchLogsRequest())


@needs_posix
def test_a_link_that_stays_inside_the_folder_is_followed(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "app-2026-12-21.log").write_text("today\n", encoding="utf-8")
    (logs / "app.log").symlink_to(logs / "app-2026-12-21.log")
    assert _messages(FileLogsBackend("app.log", allowed_dir=logs)) == ["today"]


@needs_posix
def test_without_a_pin_a_linked_log_file_still_works(tmp_path: Path) -> None:
    real = tmp_path / "real.log"
    real.write_text("linked\n", encoding="utf-8")
    link = tmp_path / "current.log"
    link.symlink_to(real)
    assert _messages(FileLogsBackend(link)) == ["linked"]


# --- plain files only ---------------------------------------------------------


def test_a_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LogFileRefused, match="folder, not a file"):
        FileLogsBackend(tmp_path).search(SearchLogsRequest())


@needs_posix
@pytest.mark.skipif(not os.path.exists("/dev/zero"), reason="no /dev/zero here")
def test_a_device_is_refused_without_reading_it() -> None:
    # Before M6.1 this read /dev/zero until memory ran out.
    with pytest.raises(LogFileRefused, match="not a plain file"):
        FileLogsBackend("/dev/zero").search(SearchLogsRequest())


@needs_posix
def test_a_named_pipe_is_refused_without_blocking(tmp_path: Path) -> None:
    pipe = tmp_path / "logs.pipe"
    os.mkfifo(pipe)
    outcome: list[BaseException | None] = []

    def search() -> None:
        try:
            FileLogsBackend(pipe).search(SearchLogsRequest())
        except BaseException as exc:  # recorded for the assertion below
            outcome.append(exc)
        else:
            outcome.append(None)

    worker = threading.Thread(target=search, daemon=True)
    worker.start()
    worker.join(timeout=5)
    # Before M6.1 the open waited forever for a writer.
    assert not worker.is_alive(), "reading a named pipe blocked"
    assert isinstance(outcome[0], LogFileRefused)


def test_a_missing_file_is_still_empty_not_an_error(tmp_path: Path) -> None:
    layer = ToolLayer(logs=FileLogsBackend(tmp_path / "nope.log"))
    assert layer.search_logs(SearchLogsRequest(text="x")).total_found == 0


# --- a bounded read -----------------------------------------------------------


def test_only_the_newest_bytes_of_a_large_file_are_read(tmp_path: Path) -> None:
    path = tmp_path / "big.log"
    lines = [f"line {i:05d} " + "x" * 40 for i in range(2_000)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    backend = FileLogsBackend(path, max_bytes=4_096)
    got = _messages(backend)
    assert got, "the newest part of the file should still be read"
    assert got[-1] == lines[-1]
    assert len("\n".join(got).encode()) <= 4_096
    # The first kept line is whole: a line cut in half is dropped.
    assert got[0] in lines


def test_only_the_newest_lines_are_kept(tmp_path: Path) -> None:
    path = tmp_path / "many.log"
    count = MAX_LOG_FILE_LINES + 50
    path.write_text("".join(f"{i}\n" for i in range(count)), encoding="utf-8")
    got = _messages(FileLogsBackend(path))
    assert len(got) == MAX_LOG_FILE_LINES
    assert got[0] == str(count - MAX_LOG_FILE_LINES)
    assert got[-1] == str(count - 1)


def test_max_bytes_can_only_be_lowered(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        FileLogsBackend(tmp_path / "a.log", max_bytes=MAX_LOG_FILE_BYTES + 1)
    with pytest.raises(ValueError, match="max_bytes"):
        FileLogsBackend(tmp_path / "a.log", max_bytes=0)


def test_bytes_that_are_not_utf8_are_replaced_not_fatal(tmp_path: Path) -> None:
    path = tmp_path / "mixed.log"
    good = json.dumps({"service": "checkout", "message": "timeout"}).encode()
    path.write_bytes(b"\xff\xfe broken \xc3\n" + good + b"\n")
    entries = FileLogsBackend(path).search(SearchLogsRequest())
    assert [e.message for e in entries][1] == "timeout"
    assert "\ufffd" in entries[0].message


# --- the finding says what changed --------------------------------------------


def test_f07_status_records_the_improvement() -> None:
    f07 = next(f for f in SECURITY_FINDINGS if f.id == "F-07")
    assert "improved after v0.3.0" in f07.status
    assert "allowed_dir" in f07.summary
    assert "plain file" in f07.summary
    assert "never from telemetry" in f07.summary
