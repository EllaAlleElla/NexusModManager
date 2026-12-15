"""Run the native chooser on the main thread of a short-lived process."""
import json
import sys


def choose(kind, title):
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise RuntimeError("缺少 Tkinter，请安装 Python 的 Tcl/Tk 组件或手动填写路径。") from exc

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.update_idletasks()
        if kind == "files":
            return json.dumps(list(filedialog.askopenfilenames(parent=root, title=title)))
        dialog = filedialog.askdirectory if kind == "folder" else filedialog.askopenfilename
        return dialog(parent=root, title=title) or ""
    finally:
        root.destroy()


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(choose(*sys.argv[1:]).encode("utf-8"))
    except Exception as exc:
        sys.stderr.buffer.write(f"无法打开选择窗口，{exc}".encode("utf-8"))
        sys.exit(1)
