"""Drive the ignored native Windows IME probe with isolated test data."""

import argparse
import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", nargs="?", type=Path, help="edot test executable; builds it if omitted")
    parser.add_argument("--expect-broken", action="store_true")
    args = parser.parse_args()
    if args.executable is None:
        build = subprocess.run(
            ["cargo", "test", "--locked", "--bin", "edot", "--no-run", "--message-format=json"],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, text=True, encoding="utf-8", check=True,
        )
        artifacts = [json.loads(line) for line in build.stdout.splitlines() if line.startswith("{")]
        args.executable = Path(next(
            item["executable"] for item in artifacts
            if item.get("executable") and item.get("profile", {}).get("test")
        ))
    directory = Path(tempfile.mkdtemp(prefix="edot-ime-probe-"))
    user = c.windll.user32
    user.SetProcessDPIAware()
    user.GetForegroundWindow.restype = w.HWND
    user.SetForegroundWindow.argtypes = [w.HWND]
    user.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    user.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    user.SendMessageW.restype = w.LPARAM
    user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    user.ShowWindow.argtypes = [w.HWND, c.c_int]
    user.BringWindowToTop.argtypes = [w.HWND]
    enum_callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    environment = os.environ.copy()
    environment["EDOT_IME_PROBE_DIR"] = str(directory)
    results = {}
    with (directory / "stdout.log").open("wb") as stdout, (directory / "stderr.log").open("wb") as stderr:
        process = subprocess.Popen(
            [str(args.executable.resolve()), "native_windows_ime_cursor", "--ignored", "--nocapture", "--test-threads=1"],
            env=environment, stdout=stdout, stderr=stderr, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            handles = []

            @enum_callback
            def collect(handle, _):
                pid = w.DWORD()
                user.GetWindowThreadProcessId(handle, c.byref(pid))
                if pid.value == process.pid and user.IsWindowVisible(handle):
                    handles.append(handle)
                return True

            for _ in range(100):
                handles.clear()
                user.EnumWindows(collect, 0)
                if handles:
                    break
                if process.poll() is not None:
                    raise RuntimeError((directory / "stderr.log").read_text(encoding="utf-8", errors="replace"))
                time.sleep(0.1)
            assert handles, f"Native window not found; see {directory}"
            handle = handles[0]
            for _ in range(8):
                foreground = user.GetForegroundWindow()
                other_thread = user.GetWindowThreadProcessId(foreground, None)
                current_thread = c.windll.kernel32.GetCurrentThreadId()
                attached = other_thread != current_thread and user.AttachThreadInput(current_thread, other_thread, True)
                try:
                    user.ShowWindow(handle, 9)
                    user.BringWindowToTop(handle)
                    user.SetForegroundWindow(handle)
                finally:
                    if attached:
                        user.AttachThreadInput(current_thread, other_thread, False)
                time.sleep(0.2)
                if user.GetForegroundWindow() == handle:
                    break
            time.sleep(0.3)

            def press(*keys):
                assert user.GetForegroundWindow() == handle, "Probe lost foreground; no input sent"
                for key in keys:
                    user.keybd_event(key, 0, 0, 0)
                time.sleep(0.04)
                for key in reversed(keys):
                    user.keybd_event(key, 0, 2, 0)
                time.sleep(0.15)

            def command(key):
                user.PostMessageW(handle, 0x100, key, 1)
                user.PostMessageW(handle, 0x101, key, 1 << 31)
                time.sleep(0.1)

            def state():
                path = directory / "state.json"
                path.unlink(missing_ok=True)
                # A real function key commits Korean preedit before reaching
                # the app. Post the probe command without passing through IME.
                command(0x75)
                for _ in range(40):
                    if path.exists():
                        try:
                            return json.loads(path.read_text(encoding="utf-8"))
                        except json.JSONDecodeError:
                            pass
                    time.sleep(0.05)
                raise RuntimeError(f"No state snapshot; see {directory}")

            def click_start():
                assert user.GetForegroundWindow() == handle
                time.sleep(user.GetDoubleClickTime() / 1000 + 0.1)
                scale = user.GetDpiForWindow(handle) / 96
                location = state()["start"]
                origin = w.POINT(int(location[0] * scale), int(location[1] * scale))
                user.ClientToScreen(handle, c.byref(origin))
                user.SetCursorPos(origin.x, origin.y)
                user.mouse_event(2, 0, 0, 0, 0)
                time.sleep(0.04)
                user.mouse_event(4, 0, 0, 0, 0)
                time.sleep(0.15)

            command(0x71)  # F2 seeds a stale preedit, with no OS composition.
            assert state()["composing"]
            user.SendMessageW(handle, 0x10E, 0, 0)  # WM_IME_ENDCOMPOSITION
            ended = state()
            results["end_composition"] = {"passed": not ended["composing"], "state": ended}

            command(0x71)
            command(0x73)  # F4 changes only the editor's selection.
            user.SendMessageW(handle, 0x10D, 0, 0)  # A fresh WM_IME_STARTCOMPOSITION
            user.PostMessageW(handle, 0x102, ord("X"), 0)
            restarted = state()
            results["new_composition"] = {
                "passed": restarted["text"] == "XFIRST\nLAST 가" and restarted["selection"] == [1, 1],
                "state": restarted,
            }

            for name in ["mouse", "arrows"]:
                command(0x71)
                assert state()["composing"]
                if name == "mouse":
                    click_start()
                else:
                    press(0x11, 0x24)  # Ctrl+Home
                user.PostMessageW(handle, 0x102, ord("X"), 0)  # WM_CHAR
                time.sleep(0.1)
                observed = state()
                results[name] = {
                    "passed": observed["text"] == "XFIRST\nLAST 가" and observed["selection"] == [1, 1] and not observed["composing"],
                    "state": observed,
                }
                if not args.expect_broken:
                    press(0x11, 0x5A)  # Undo X, retaining the committed preedit.
                    undone = state()
                    press(0x11, 0x5A)  # Undo the preedit as one transaction.
                    uncomposed = state()
                    results[name + "_undo"] = {
                        "passed": undone["text"] == "FIRST\nLAST 가" and uncomposed["text"] == "FIRST\nLAST ",
                        "states": [undone, uncomposed],
                    }

            if not args.expect_broken:
                user.GetKeyboardLayoutList.argtypes = [c.c_int, c.POINTER(c.c_void_p)]
                count = user.GetKeyboardLayoutList(0, None)
                layouts = (c.c_void_p * count)()
                user.GetKeyboardLayoutList(count, layouts)
                korean = next((layout for layout in layouts if layout & 0xFFFF == 0x0412), None)
                if korean is not None:
                    command(0x71)
                    user.SendMessageW(handle, 0x10E, 0, 0)
                    press(0x11, 0x23)  # Ctrl+End
                    user.SendMessageW(handle, 0x50, 0, korean)
                    imm = c.windll.imm32
                    imm.ImmGetDefaultIMEWnd.argtypes = [w.HWND]
                    imm.ImmGetDefaultIMEWnd.restype = w.HWND
                    ime = imm.ImmGetDefaultIMEWnd(handle)
                    assert ime, "IME window missing"
                    user.SendMessageW(ime, 0x283, 6, 1)  # Open the IME.
                    mode = user.SendMessageW(ime, 0x283, 1, 0)
                    user.SendMessageW(ime, 0x283, 2, mode | 1)  # Korean conversion.
                    press(0x52)
                    press(0x4B)  # Compose 가 using the real Microsoft IME.
                    before_click = state()
                    click_start()
                    after_click = state()
                    press(0x53)
                    press(0x4B)  # Compose 나 at the new cursor.
                    after_typing = state()
                    results["live_korean_composition"] = {
                        "passed": before_click["text"] == "FIRST\nLAST 가가"
                        and after_click["text"] == before_click["text"]
                        and after_click["selection"] == [0, 0]
                        and not after_click["composing"]
                        and after_typing["text"] == "나FIRST\nLAST 가가",
                        "states": [before_click, after_click, after_typing],
                    }
                    press(0x20)  # Commit before exiting.

            result = {"directory": str(directory), "results": results}
            (directory / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=True))
            command(0x77)  # F8 exits the probe.
            process.wait(timeout=5)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
    passed = all(case["passed"] for case in results.values())
    assert passed != args.expect_broken, f"Unexpected result; see {directory}"


if __name__ == "__main__":
    main()
