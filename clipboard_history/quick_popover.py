"""Transient keyboard-first clipboard picker. Run with pythonw -m clipboard_history.quick_popover."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ctypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tkinter as tk
from tkinter.font import Font
from PIL import ImageTk

from .paths import runtime_paths
from .personal_access import SharedPersonalAccess, permitted
from .quick_transfer import TOOLS, clip, copy_image, current_image, transfer
from .storage import ReadOnlyClipboardStore

CHINA = timezone(timedelta(hours=8))
INK, GRAY, GREEN = "#202124", "#65686e", "#00A650"
WIDTH, HEIGHT = 436, 596
ACTIONS = (("laptop", "\ue770", "发给笔记本"), ("phone", "\ue8ea", "发给手机"), ("fetch", "\ueb9f", "取手机新图"))


def preview_lines(text, measure, width=310):
    text = " ".join(text.split())
    lines = []
    for _ in range(2):
        if measure(text) <= width:
            return lines + [text]
        end, high = 0, len(text)
        suffix = "…" if lines else ""
        while end + 1 < high:
            mid = (end + high) // 2
            if measure(text[:mid] + suffix) <= width:
                end = mid
            else:
                high = mid
        if not lines:
            end = text.rfind("/", max(0, end-6), end) + 1 or end
            if text[:end].endswith(("（", "(")):
                end -= 1
        lines.append(text[:end] + suffix)
        text = text[end:].lstrip()
    return lines


def caption(row):
    if "source" in row:
        return row["source"]
    when = datetime.fromisoformat(row["observed_at_utc"].replace("Z", "+00:00")).astimezone(CHINA)
    mins = int((datetime.now(CHINA) - when).total_seconds() // 60)
    age = "刚刚" if mins < 1 else f"{mins} 分钟前" if mins < 60 else when.strftime("%m-%d %H:%M")
    kind = {"url": "链接", "file_paths": "文件路径"}.get(row["payload_type"], "文本")
    return f"{kind} · {age}"


def database_path(root):
    if not root and not os.environ.get("PERSONALOS_CLIPBOARD_DATA_ROOT"):
        machine = TOOLS.parent / "registries" / "password_center_machine.json"
        root = json.loads(machine.read_text("utf-8-sig"))["broker"]["runtime"]["clipboard_history_data_root"]
    return runtime_paths(root).database


class Popover(tk.Tk):
    def __init__(self, root=None):
        super().__init__()
        self.withdraw()
        self.title("TimeAudit 快捷剪贴板")
        self.overrideredirect(True)
        self.attributes("-topmost", True, "-transparentcolor", "#f0f1f2")
        work = ctypes.wintypes.RECT()
        clip.user32.SystemParametersInfoW(48, 0, ctypes.byref(work), 0)
        self.geometry(f"{WIDTH}x{HEIGHT}+{max(0, work.right-WIDTH-40)}+{max(0, work.bottom-HEIGHT-38)}")
        self.root, self.access = root, SharedPersonalAccess()
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.jobs, self.rows, self.lease = {}, [], None
        self.picture = self.photo = self.timer = None
        self.message = ""
        self.index = self.first = 0
        self.body = Font(self, family="Microsoft YaHei UI", size=-17)
        self.c = tk.Canvas(self, bg="#f0f1f2", highlightthickness=0)
        self.c.pack(fill="both", expand=True)
        self.query = tk.StringVar(self)
        self.entry = tk.Entry(self, textvariable=self.query, font=self.body, bg="white", fg=INK, state="disabled",
                              bd=0, highlightthickness=0, insertbackground=GREEN, selectbackground=GREEN)
        self.unlock = tk.Button(self, text="解锁个人资料", bg=GREEN, fg="white", bd=0, padx=19, pady=9,
                                font=("Microsoft YaHei UI", -16), command=self.verify)
        self.query.trace_add("write", self.search)
        self.c.bind("<Button-1>", self.click)
        self.bind("<Escape>", self.close)
        self.bind("<Return>", lambda e: self.act("copy"))
        self.bind("<Up>", lambda e: self.move(-1))
        self.bind("<Down>", lambda e: self.move(1))
        self.bind("<MouseWheel>", lambda e: self.move(-1 if e.delta > 0 else 1))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.auth = self.startup = self.pool.submit(self.access.initialize)
        self.draw()
        self.after(40, self.poll)

    def show(self):
        self.deiconify()
        self.focus_force()
        self.bind("<FocusOut>", lambda e: self.after_idle(self.dismiss))
        self.mainloop()

    def dismiss(self):
        if (not self.auth or self.auth is self.startup) and self.focus_displayof() is None:
            self.close()

    def close(self, event=None):
        self.lease = None
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()

    def verify(self):
        if not self.auth:
            self.auth = self.pool.submit(self.access.unlock)
            self.unlock.configure(state="disabled")

    def identity(self):
        status = self.access.status()
        if permitted(status):
            return status.get("lock_generation"), status["privacy_access"]["expires_at_unix"]

    def reset(self, lease):
        self.lease = self.picture = self.photo = None
        for future in self.jobs.values():
            future.cancel()
        self.jobs.clear()
        self.rows.clear()
        self.message = ""
        self.entry.configure(state="normal" if lease else "disabled")
        self.entry.place_forget()
        self.query.set("")
        self.lease = lease
        if lease:
            self.unlock.place_forget()
            self.entry.place(x=60, y=23, width=344, height=31)
            self.entry.focus_set()
            self.search()
            self.submit("image", current_image)
        self.draw()

    def submit(self, name, function, *args):
        lease = self.lease
        def check():
            if not lease or self.lease != lease or self.identity() != lease:
                raise PermissionError
        def run():
            check()
            return function(*args, check)
        if name in self.jobs:
            self.jobs[name].cancel()
        self.jobs[name] = self.pool.submit(run)

    def search(self, *_):
        if self.lease:
            self.rows = []
            self.index = self.first = 0
            self.submit("search", self.read, self.query.get().strip(), None)
            self.draw()

    def read(self, query, event_id, check):
        with closing(ReadOnlyClipboardStore(database_path(self.root))) as store:
            check()
            if event_id:
                return store.get_event(event_id)
            return store.search(query=query, prefix=True, include_restores=False, limit=200)

    def poll(self):
        if self.auth and self.auth.done():
            self.auth = None
            self.unlock.configure(state="normal")
        lease = self.identity()
        if lease != self.lease:
            self.reset(lease)
        for name, future in list(self.jobs.items()):
            if self.jobs.get(name) is not future or not future.done():
                continue
            del self.jobs[name]
            try:
                result = future.result()
                if self.identity() != lease:
                    self.reset(None)
                    break
                if name == "search":
                    self.rows = result
                elif name == "image" or isinstance(result, dict):
                    if name == "image" and (not result or self.picture):
                        continue
                    self.slot = 4 if name == "image" else 0
                    self.picture = result
                    self.photo = ImageTk.PhotoImage(result["thumbnail"], master=self)
                    if name == "action":
                        self.query.set("")
                        self.notice("已取回手机新图")
                    elif self.index >= self.slot and not self.query.get():
                        self.move(1)
                elif result == "copied":
                    return self.close()
                else:
                    self.notice(result)
            except Exception:
                if name != "image":
                    self.notice("历史暂不可用" if name == "search" else "操作失败，请重试")
            self.draw()
        self.after(90, self.poll)

    def items(self):
        if self.picture and not self.query.get() and "search" not in self.jobs:
            return [*self.rows[:self.slot], self.picture, *self.rows[self.slot:]]
        return self.rows

    def move(self, step):
        if self.items():
            self.index = max(0, min(len(self.items()) - 1, self.index + step))
            self.first = min(self.index, max(self.first, self.index - 4))
            self.draw()
        return "break"

    def click(self, event):
        if not self.lease:
            return
        self.entry.focus_set()
        if 15 <= event.x < 421 and 76 <= event.y < 520 and (event.y-76) % 90 < 84:
            index = self.first + (event.y-76) // 90
            if index < len(self.items()):
                self.index = index
                self.draw()
                if event.x >= 368:
                    self.act("copy")
        elif 535 <= event.y < 574:
            self.act(ACTIONS[min(2, event.x // 145)][0])

    def act(self, target):
        if "action" in self.jobs or not self.lease:
            return
        if self.identity() != self.lease:
            return self.reset(None)
        if target != "fetch" and not self.items():
            return
        row = None if target == "fetch" else self.items()[self.index]
        self.submit("action", self.perform, target, row)
        self.draw()

    def perform(self, target, row, check):
        if row and "event_id" in row:
            row = self.read(None, row["event_id"], check)
            check()
        if target != "copy":
            return transfer(target, row, check)
        if "image" in row:
            copy_image(row["image"], check)
        else:
            clip.restore_text(row["event_id"], row["text"])
        return "copied"

    def notice(self, message=""):
        if self.timer:
            self.after_cancel(self.timer)
        self.message = message
        self.timer = self.after(3200, self.notice) if message else None
        self.draw()

    def box(self, x, y, w, h, r, color, border):
        r = min(r * 2, w / 2, h / 2)
        self.c.create_polygon(x+r,y, x+w-r,y, x+w,y, x+w,y+r, x+w,y+h-r, x+w,y+h,
                              x+w-r,y+h, x+r,y+h, x,y+h, x,y+h-r, x,y+r, x,y,
                              smooth=True, fill=color, outline=border)

    def text(self, x, y, value, size=15, color=INK, icon=False, anchor="w"):
        face = "Segoe Fluent Icons" if icon else "Microsoft YaHei UI"
        self.c.create_text(x, y, text=value, fill=color, font=(face, -size), anchor=anchor)

    def draw(self):
        self.c.delete("all")
        self.box(1, 1, 434, 594, 21, "#f7f8fa", "#d8dce1")
        if not self.lease:
            self.unlock.configure(state="disabled" if self.auth else "normal")
            self.unlock.place(relx=.5, rely=.5, anchor="center")
            return
        self.box(15, 18, 406, 41, 11, "white", "#d8dce1")
        self.text(28, 39, "\ue721", 19, icon=True)
        if not self.query.get():
            self.entry.place_configure(width=1)
            self.text(62, 38, "搜索剪贴板…", 17, GRAY)
        else:
            self.entry.place_configure(width=344)
        rows = self.items()
        if not rows and "search" not in self.jobs:
            self.text(218, 294, "没有匹配的记录" if self.query.get() else "暂无记录", 16, GRAY, anchor="center")
        for i, row in enumerate(rows[self.first:self.first+5]):
            y = 76 + i * 90
            selected = self.first+i == self.index
            bg = "#eefaf4" if selected else "#ffffff"
            self.box(15, y, 406, 84, 11, bg, "#e9ebee")
            if selected:
                self.box(15, y+1, 6, 82, 3, GREEN, GREEN)
            picture = "image" in row
            if picture:
                self.c.create_image(96, y+42, image=self.photo)
            x = 160 if picture else 41
            lines = preview_lines(row["preview"], self.body.measure, 202 if picture else 310)
            for j, line in enumerate(lines):
                self.text(x, y+(22 if len(lines)>1 else 28)+j*22, line, 17)
            self.text(x, y+(67 if len(lines)>1 else 58), caption(row), 15, GRAY)
            self.text(382, y+39, "\ue8c8", 19, icon=True)
        self.c.create_line(2, 532, 434, 532, fill="#dfe3e7")
        for i, (_, symbol, label) in enumerate(ACTIONS):
            x = (23, 171, 301)[i]
            self.text(x, 556, symbol, 20, icon=True)
            self.text(x+29, 556, label)
        hint = "正在处理…" if "action" in self.jobs else self.message
        self.text(146, 580, hint or "将发送选中项", 13, GRAY if hint else "#93979d", anchor="center")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-root", type=Path)
    Popover(parser.parse_args().data_root).show()
