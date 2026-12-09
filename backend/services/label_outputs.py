"""Cart label files for the floor sheet package (pack team request 2026-12-09).

services/floor_sheet_labels.py is Tyler's script, kept exactly as he sent it so a new version is a
drop-in replacement. This module runs it on floor sheet workbooks held in memory and returns the
three files it writes (Bartender CSV, labels workbook, check workbook)."""
import contextlib
import io
import os
import sys
import tempfile


def label_files(workbooks, prefix: str) -> dict:
    """workbooks = [(file name, bytes)] in the order to print; prefix e.g. 'WK50_W2_W3_W5'.
    -> {file name: bytes}; empty when the script finds nothing to label or fails."""
    from services import floor_sheet_labels as L
    out = {}
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "in"), os.path.join(d, "out")
        os.makedirs(src)
        paths = []
        for name, data in workbooks:
            p = os.path.join(src, os.path.basename(name))
            with open(p, "wb") as f:
                f.write(data)
            paths.append(p)
        argv = sys.argv
        sys.argv = ["floor_sheet_labels.py", *paths, "--out", dst, "--week", prefix]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                L.main()
        except SystemExit:
            return {}
        except Exception:                  # labels must never sink the floor sheets
            return {}
        finally:
            sys.argv = argv
        for fn in sorted(os.listdir(dst)):
            with open(os.path.join(dst, fn), "rb") as f:
                out[fn] = f.read()
    return out
