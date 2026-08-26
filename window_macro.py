# -*- coding: utf-8 -*-
"""
指定ウインドウ内でのマウス操作を記録し、指定回数リプレイするツール。
対象: Windows 11 / PrincessConnectReDive などのゲームウインドウ想定。

必要ライブラリ:
    pip install pywin32 pynput

使い方:
    1. python window_macro.py を実行
    2. 「ウインドウタイトル(部分一致)」欄に対象ウインドウのタイトルの一部を入力
      (例: "プリンセスコネクト" や "PrincessConnect" など、タスクバーやタイトルバーに
       表示される文字列の一部でOK)
    3. 「記録開始」を押してから対象ウインドウ内でマウス操作を行う
    4. もう一度ボタンを押す(「記録停止」)と記録終了
    5. 実行回数を入力して「実行」を押すと、記録した操作をその回数だけ再現する

注意:
    - 記録はウインドウのクライアント領域に対する相対位置(0.0〜1.0)で保存するため、
      再生時にウインドウの位置が変わっていてもある程度追従します。
      (ウインドウのサイズが記録時と大きく異なる場合はズレます)
    - 実際にOSのマウスカーソルを動かして物理的にクリックする方式です
      (SendMessage等の裏送りではないため、ゲーム側にも確実に効きます)。
      そのため再生中はPC操作の手を止めてください。
    - 再生前に対象ウインドウを前面化しようとしますが、Windowsの仕様上
      SetForegroundWindowが必ず成功するとは限りません。うまくいかない場合は
      再生直前に手動で対象ウインドウをクリックしてアクティブにしてください。
"""

import ctypes
import json
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import win32api
import win32gui
import win32con
from pynput import mouse

MOVE_SAMPLE_INTERVAL = 0.03  # 移動イベントを間引く間隔(秒)
POLL_INTERVAL = 0.008        # クリック検出のポーリング間隔(秒)

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
BUTTON_VK_MAP = {
    VK_LBUTTON: "Button.left",
    VK_RBUTTON: "Button.right",
    VK_MBUTTON: "Button.middle",
}


def _set_dpi_awareness():
    """DPIスケーリングによる座標ズレを防ぐため、プロセスをPer-Monitor DPI Awareにする。
    これをしないと、pynputが返す実ピクセル座標と、win32gui(GetClientRect等)が
    返す仮想化された座標がズレて、ウインドウ範囲判定(クリック記録)が
    正しく動かないことがある。"""
    try:
        # Windows 10 1703以降: PER_MONITOR_AWARE_V2
        ctypes.windll.user32.SetProcessDpiAwarenessContext(-4)
        return
    except Exception:
        pass
    try:
        # Windows 8.1以降: PROCESS_PER_MONITOR_DPI_AWARE
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_set_dpi_awareness()


# ----------------------------------------------------------------------
# ウインドウ関連ユーティリティ
# ----------------------------------------------------------------------
def find_window_by_partial_title(partial_title: str):
    """タイトルに partial_title を含む可視ウインドウのハンドルを返す(最初の1つ)"""
    result = []

    def _cb(hwnd, extra):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if partial_title and partial_title in title:
                extra.append(hwnd)

    win32gui.EnumWindows(_cb, result)
    return result[0] if result else None


def get_client_rect_on_screen(hwnd):
    """クライアント領域のスクリーン座標 (left, top, right, bottom) を返す"""
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    left_top = win32gui.ClientToScreen(hwnd, (left, top))
    right_bottom = win32gui.ClientToScreen(hwnd, (right, bottom))
    return left_top[0], left_top[1], right_bottom[0], right_bottom[1]


def point_in_rect(x, y, rect):
    l, t, r, b = rect
    return l <= x <= r and t <= y <= b


def is_rect_valid(rect):
    """最小化状態などで取得される異常な座標(例: -32000付近)を弾く"""
    l, t, r, b = rect
    if r - l <= 0 or b - t <= 0:
        return False
    if l < -10000 or t < -10000:
        return False
    return True


def bring_window_to_front(hwnd):
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.3)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # 前面化に失敗しても続行(ユーザーに手動対応してもらう)
        pass


# ----------------------------------------------------------------------
# 記録クラス
# ----------------------------------------------------------------------
class Recorder:
    """マウス操作の記録。
    pynputのフック(on_click)方式だと、一部のゲーム/エミュレータが独自の
    低レベルマウスフックでクリックを消費してしまい、他アプリのフックに
    ボタンイベントが伝播しないケースがある(move だけ届いて down/up が
    一切届かない、という症状になる)。
    そのため、ここではフックに頼らず GetCursorPos / GetAsyncKeyState を
    高頻度でポーリングして状態変化を検出する方式にしている。
    """

    def __init__(self, hwnd, log_func):
        self.hwnd = hwnd
        self.log = log_func
        self.events = []
        self._rect = None
        self._start_time = None
        self._last_move_time = 0.0
        self._thread = None
        self._stop_flag = False

    def start(self):
        # 最小化されている場合は復元してから範囲を取得する
        try:
            if win32gui.IsIconic(self.hwnd):
                win32gui.ShowWindow(self.hwnd, win32con.SW_RESTORE)
                time.sleep(0.3)
        except Exception:
            pass

        self._rect = get_client_rect_on_screen(self.hwnd)
        if not is_rect_valid(self._rect):
            self.log(f"エラー: ウインドウ範囲の取得に失敗しました (rect={self._rect})。"
                      "対象ウインドウが最小化されていないか、正しいウインドウか確認してください。")
            raise RuntimeError("invalid window rect")

        self.events = []
        self._start_time = time.time()
        self._last_move_time = 0.0
        self._stop_flag = False
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        self.log("記録を開始しました(ポーリング方式)。対象ウインドウ内で操作してください。")

    def stop(self):
        self._stop_flag = True
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
        self.log(f"記録を停止しました。イベント数: {len(self.events)}")

    def _to_relative(self, x, y):
        l, t, r, b = self._rect
        w = max(1, r - l)
        h = max(1, b - t)
        return (x - l) / w, (y - t) / h

    def _poll_loop(self):
        prev_states = {vk: False for vk in BUTTON_VK_MAP}
        while not self._stop_flag:
            try:
                x, y = win32api.GetCursorPos()
            except Exception:
                time.sleep(POLL_INTERVAL)
                continue
            now = time.time()
            inside = point_in_rect(x, y, self._rect)

            # --- ボタン状態のチェック(押下/離上の検出) ---
            for vk, name in BUTTON_VK_MAP.items():
                pressed = (win32api.GetAsyncKeyState(vk) & 0x8000) != 0
                if pressed != prev_states[vk]:
                    prev_states[vk] = pressed
                    if inside:
                        rx, ry = self._to_relative(x, y)
                        self.events.append({
                            "dt": now - self._start_time,
                            "type": "down" if pressed else "up",
                            "button": name,
                            "rx": rx,
                            "ry": ry,
                        })
                    else:
                        self.log(f"[範囲外クリック検出] ({x},{y}) 対象範囲={self._rect} "
                                  f"button={name} pressed={pressed}")

            # --- 移動記録(間引きあり) ---
            if inside and now - self._last_move_time >= MOVE_SAMPLE_INTERVAL:
                self._last_move_time = now
                rx, ry = self._to_relative(x, y)
                self.events.append({
                    "dt": now - self._start_time,
                    "type": "move",
                    "button": None,
                    "rx": rx,
                    "ry": ry,
                })

            time.sleep(POLL_INTERVAL)


# ----------------------------------------------------------------------
# 再生クラス
# ----------------------------------------------------------------------
BUTTON_MAP = {
    "Button.left": mouse.Button.left,
    "Button.right": mouse.Button.right,
    "Button.middle": mouse.Button.middle,
}


class Player:
    def __init__(self, hwnd, events, log_func):
        self.hwnd = hwnd
        self.events = events
        self.log = log_func
        self.controller = mouse.Controller()
        self._stop_flag = False

    def stop(self):
        self._stop_flag = True

    def play(self, repeat_count):
        if not self.events:
            self.log("記録されたイベントがありません。")
            return

        bring_window_to_front(self.hwnd)
        time.sleep(0.3)

        for i in range(repeat_count):
            if self._stop_flag:
                self.log("再生を中断しました。")
                return
            self.log(f"実行中... ({i + 1}/{repeat_count})")
            rect = get_client_rect_on_screen(self.hwnd)
            if not is_rect_valid(rect):
                self.log(f"エラー: ウインドウ範囲の取得に失敗しました (rect={rect})。再生を中止します。")
                return
            l, t, r, b = rect
            w = max(1, r - l)
            h = max(1, b - t)

            prev_dt = 0.0
            for ev in self.events:
                if self._stop_flag:
                    self.log("再生を中断しました。")
                    return
                wait = ev["dt"] - prev_dt
                if wait > 0:
                    time.sleep(min(wait, 3.0))  # 異常に長い待ちは3秒に丸める
                prev_dt = ev["dt"]

                x = int(l + ev["rx"] * w)
                y = int(t + ev["ry"] * h)
                self.controller.position = (x, y)

                if ev["type"] == "down":
                    btn = BUTTON_MAP.get(ev["button"], mouse.Button.left)
                    self.controller.press(btn)
                elif ev["type"] == "up":
                    btn = BUTTON_MAP.get(ev["button"], mouse.Button.left)
                    self.controller.release(btn)
                # move は position 更新のみでOK

        self.log("すべての実行が完了しました。")


# ----------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("ウインドウ操作 記録・再生ツール")
        root.geometry("520x480")

        self.hwnd = None
        self.recorder = None
        self.player = None
        self.player_thread = None
        self.events = []

        pad = {"padx": 8, "pady": 4}

        frame_top = ttk.Frame(root)
        frame_top.pack(fill="x", **pad)

        ttk.Label(frame_top, text="ウインドウタイトル(部分一致):").pack(side="left")
        self.title_var = tk.StringVar()
        ttk.Entry(frame_top, textvariable=self.title_var, width=30).pack(side="left", padx=4)
        ttk.Button(frame_top, text="ウインドウ検索", command=self.on_find_window).pack(side="left")

        self.window_status = ttk.Label(root, text="対象ウインドウ: 未検出", foreground="red")
        self.window_status.pack(fill="x", **pad)

        frame_rec = ttk.Frame(root)
        frame_rec.pack(fill="x", **pad)
        self.record_button = ttk.Button(frame_rec, text="記録開始", command=self.on_toggle_record)
        self.record_button.pack(side="left")

        frame_play = ttk.Frame(root)
        frame_play.pack(fill="x", **pad)
        ttk.Label(frame_play, text="実行回数:").pack(side="left")
        self.repeat_var = tk.StringVar(value="1")
        ttk.Entry(frame_play, textvariable=self.repeat_var, width=6).pack(side="left", padx=4)
        self.start_button = ttk.Button(frame_play, text="実行", command=self.on_start)
        self.start_button.pack(side="left", padx=4)
        self.stop_play_button = ttk.Button(frame_play, text="実行中断", command=self.on_stop_play, state="disabled")
        self.stop_play_button.pack(side="left")

        frame_file = ttk.Frame(root)
        frame_file.pack(fill="x", **pad)
        ttk.Button(frame_file, text="記録を保存", command=self.on_save).pack(side="left")
        ttk.Button(frame_file, text="記録を読込", command=self.on_load).pack(side="left", padx=4)

        ttk.Label(root, text="ログ:").pack(anchor="w", padx=8)
        self.log_text = tk.Text(root, height=16)
        self.log_text.pack(fill="both", expand=True, padx=8, pady=4)

        self.is_recording = False

    # --- ログ出力 ---
    def log(self, msg):
        def _append():
            self.log_text.insert("end", msg + "\n")
            self.log_text.see("end")
        self.root.after(0, _append)

    # --- ウインドウ検索 ---
    def on_find_window(self):
        title = self.title_var.get().strip()
        if not title:
            messagebox.showwarning("入力エラー", "ウインドウタイトルを入力してください。")
            return
        hwnd = find_window_by_partial_title(title)
        if hwnd is None:
            self.hwnd = None
            self.window_status.config(text="対象ウインドウ: 未検出", foreground="red")
            self.log(f"'{title}' を含むウインドウが見つかりませんでした。")
        else:
            self.hwnd = hwnd
            full_title = win32gui.GetWindowText(hwnd)
            self.window_status.config(text=f"対象ウインドウ: {full_title}", foreground="green")
            self.log(f"ウインドウを検出しました: {full_title}")

    # --- 記録 ---
    def on_toggle_record(self):
        if not self.is_recording:
            if self.hwnd is None:
                messagebox.showwarning("エラー", "先にウインドウを検索してください。")
                return
            self.recorder = Recorder(self.hwnd, self.log)
            try:
                self.recorder.start()
            except RuntimeError:
                messagebox.showerror("エラー", "対象ウインドウの範囲取得に失敗しました。\n"
                                      "ウインドウが最小化されていないか確認し、\n"
                                      "再度「ウインドウ検索」を押してから記録開始してください。")
                self.recorder = None
                return
            self.is_recording = True
            self.record_button.config(text="記録停止")
        else:
            self.recorder.stop()
            self.events = self.recorder.events
            self.is_recording = False
            self.record_button.config(text="記録開始")

    # --- 再生 ---
    def on_start(self):
        if self.hwnd is None:
            messagebox.showwarning("エラー", "先にウインドウを検索してください。")
            return
        if not self.events:
            messagebox.showwarning("エラー", "記録されたイベントがありません。")
            return
        try:
            repeat_count = int(self.repeat_var.get())
            if repeat_count <= 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("入力エラー", "実行回数は1以上の整数で入力してください。")
            return

        self.player = Player(self.hwnd, self.events, self.log)
        self.start_button.config(state="disabled")
        self.stop_play_button.config(state="normal")

        def _run():
            try:
                self.player.play(repeat_count)
            finally:
                self.root.after(0, lambda: self.start_button.config(state="normal"))
                self.root.after(0, lambda: self.stop_play_button.config(state="disabled"))

        self.player_thread = threading.Thread(target=_run, daemon=True)
        self.player_thread.start()

    def on_stop_play(self):
        if self.player:
            self.player.stop()

    # --- 保存・読込 ---
    def on_save(self):
        if not self.events:
            messagebox.showwarning("エラー", "保存する記録がありません。")
            return
        path = filedialog.asksaveasfilename(defaultextension=".json",
                                             filetypes=[("JSON", "*.json")])
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.events, f, ensure_ascii=False, indent=2)
        self.log(f"記録を保存しました: {path}")

    def on_load(self):
        path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if not path:
            return
        with open(path, "r", encoding="utf-8") as f:
            self.events = json.load(f)
        self.log(f"記録を読み込みました: {path} (イベント数: {len(self.events)})")


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
