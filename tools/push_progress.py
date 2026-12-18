"""Display live pre-push progress while commands write to the hook log."""
from contextlib import contextmanager
import os
import re
import subprocess
import sys
from threading import Event, Thread


def progress(message):
    # Only the local hook provides a terminal or stream for concise status updates.
    descriptor = os.environ.get("QCPAPI_PROGRESS_FD")
    if descriptor is not None:
        os.write(int(descriptor), message.encode())


def animate(log, start, descriptor, stopped):
    # Sample only the tail of this check's output, including carriage-return progress bars.
    frames = "/|\\-"
    frame = 0
    while not stopped.is_set():
        end = log.seek(0, os.SEEK_END)
        log.seek(max(start, end - 8192))
        output = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", log.read(end - log.tell()))
        lines = output.rstrip().splitlines()
        latest = lines[-1].decode(errors="replace") if lines else ""
        # Printable ASCII occupies one column, so long output cannot wrap the live line.
        latest = "".join(char if " " <= char <= "~" else " " for char in latest)
        width = os.get_terminal_size(descriptor).columns
        progress(f"\r\x1b[2K{frames[frame]} {latest[:max(0, width - 3)]}")
        frame = (frame + 1) % len(frames)
        stopped.wait(0.15)


@contextmanager
def live_check(label):
    # Keep redirected output readable and CI independent of a terminal.
    descriptor = int(os.environ.get("QCPAPI_PROGRESS_FD", "-1"))
    path = os.environ.get("QCPAPI_PROGRESS_LOG")
    title = f"Checking {label} ..."
    if not path or not os.isatty(descriptor) or os.environ.get("TERM") == "dumb":
        progress(title + " ")
        yield
        return

    # Finish drawing before the caller prints the result or starts another check.
    with open(path, "rb") as log:
        start = log.seek(0, os.SEEK_END)
        progress(title + "\n")
        stopped = Event()
        spinner = Thread(target=animate, args=(log, start, descriptor, stopped), daemon=True)
        spinner.start()
        try:
            yield
        finally:
            stopped.set()
            spinner.join()
            # Erase the spinner and return to the heading for the final status.
            columns = os.get_terminal_size(descriptor).columns or 80
            rows = (len(title) + columns - 1) // columns
            progress(f"\r\x1b[2K\x1b[{rows}F{title} ")


if __name__ == "__main__":
    # The wrapper owns the progress stream. Child commands receive only their stdout and stderr.
    child_env = os.environ.copy()
    child_env.pop("QCPAPI_PROGRESS_FD", None)
    child_env.pop("QCPAPI_PROGRESS_LOG", None)
    with live_check(sys.argv[1]):
        result = subprocess.run(sys.argv[2:], env=child_env)
    progress("Done\n" if result.returncode == 0 else "Failed\n")
    raise SystemExit(result.returncode)
