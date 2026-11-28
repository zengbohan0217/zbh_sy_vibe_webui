"""终端 Codex 客户端（单会话图形化对话框，基于 curses）。

设计取舍：本程序只负责单个会话，带两个输入框（轨迹路径、指令）和一块运行日志，可以用鼠标或
键盘操作；如果你想同时开多个会话，请用 tmux / iTerm 分屏 / 多个终端标签，每个窗格里单独运行
一次 `python3 codex_cli.py`，互不干扰——不在本程序内部重新发明多窗口系统，避免跟 tmux 自己的
窗格切换、鼠标选区、复制模式快捷键打架。

复用 app.py 现有的配置加载（setting.json）、任务提交与执行逻辑（start_job/stop_job），不启动
HTTP 服务、不改动网页工作台的任何行为。

用法：
    python3 codex_cli.py [--settings PATH] [--workspace DIR] [--trajectory PATH]

启动后先打印工作目录/模型/轨迹路径等信息，按 Enter 进入对话框界面：
    - 顶部"轨迹路径"框、下方"指令"框，鼠标点一下即可聚焦并开始编辑，也可以用 Tab 切换、
      Enter 开始编辑、Esc 取消（放弃本次未确认的输入；切到另一个框不会丢失，会自动存成
      草稿，切回来能继续编辑）。
    - 编辑中再按一次 Enter 确认：轨迹路径框会校验路径并自动跳到指令框；指令框会直接提交
      一次真实 Codex 运行。指令过长时会在框内自动换行显示，无需手动换行。
    - 指令提交后，agent 回复、执行的命令、报错实时打印在中间的日志区；完整轨迹（与网页端
      delivery 导出的 trajectory.jsonl 同一格式）以追加 JSON Lines 写入轨迹文件。多轮指令
      之间通过 resume_id 延续同一个会话上下文。
    - x 停止当前运行中的任务；q 退出整个程序（会先请求停止任务）。

模型、接口地址、Token 预算等全部读取自 setting.json（与网页工作台共用同一份配置，修改需去网页
"连接与模型"里改），本脚本不写入也不覆盖 setting.json。

即使尚未配置模型或 API Key，界面也会正常显示；提交指令会在状态栏看到
"[提交失败] 请先保存 API Key 并选择模型"，不会导致程序崩溃。

启动时若检测不到 Codex 可执行文件（新机器常见），会自动下载安装官方 @openai/codex
（等效运行一次 python3 install_codex.py），完成后才进入对话框；下载失败只打印提示，
不会阻止进入界面，之后提交指令会在状态栏看到失败原因。

本程序依赖标准库 curses；Windows 原生 Python 不自带该模块，需要
`pip install windows-curses`，或在 WSL / Git Bash 中运行；macOS、Linux 终端（含 tmux/screen
内部）均可直接运行，无需额外依赖。
"""
import argparse
import curses
import sys
import time
import unicodedata
from pathlib import Path

import app
import install_codex
import remote_execution
import trajectory
from delivery import scrub

MIN_WIDTH = 38
MIN_HEIGHT = 17
INSTR_CONTENT_ROWS = 4  # 指令框可见行数，过长的单行指令会自动换行显示
HINT = "鼠标点击/Tab切框 Enter编辑/确认 Esc取消 ↑↓滚动日志 x停止任务 q退出"


def resolve_key():
    if app.SETTINGS.get("api_key_file"):
        return app.read_key_file(app.SETTINGS["api_key_file"])
    return app.API_KEY


def ensure_codex_installed(log=print):
    """检测不到 Codex 可执行文件时自动下载安装一次；仅影响本项目托管的 bin/codex，
    不碰用户系统其他路径；下载失败只打印提示，不阻止进入对话框界面（提交指令时
    会在状态栏看到失败原因）。"""
    remote_execution.refresh_codex()
    if app.CODEX.is_file():
        return
    log("未检测到 Codex 可执行文件，正在自动下载安装（首次使用，请耐心等待）…")
    try:
        install_codex.install(log)
    except SystemExit as error:
        log("[自动安装失败] " + str(error))
        log("可稍后手动运行 python3 install_codex.py，或把 codex 放到 PATH / ~/.local/bin/codex 下。")
        return
    remote_execution.refresh_codex()
    if app.CODEX.is_file():
        log("Codex 安装完成：" + str(app.CODEX))
    else:
        log("[自动安装异常] 安装流程结束但仍未找到可执行文件，请手动检查。")


def validate_trajectory_path(raw):
    """校验/规整轨迹保存路径。成功返回 (Path, None)，失败返回 (None, 错误信息)。"""
    raw = raw.strip()
    if not raw:
        return None, "路径不能为空"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        return None, "请输入绝对路径"
    if path.is_dir():
        return None, "该路径是目录，请指定具体文件名（如 trajectory.jsonl）"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return None, "无法创建所在目录：" + str(error)
    return path, None


def default_trajectory_path():
    """未指定 --trajectory 时，自动生成一个按时间命名的轨迹文件路径作为输入框的初始值。"""
    name = time.strftime("%Y%m%d-%H%M%S") + ".jsonl"
    return app.LOCAL / "cli-trajectories" / name


def build_job_data(prompt, workspace, resume_id=None):
    """组装提交给 app.start_job 的请求体；固定关闭自动续跑和网络访问。"""
    data = {"prompt": prompt, "workspace": workspace, "kind": "task",
             "allow_network": False, "max_auto_continues": 0}
    if resume_id:
        data["resume_id"] = resume_id
    return data


def format_event(event):
    """把一条任务事件转换成要打印的文本行列表。"""
    kind = event.get("type", "")
    lines = []
    if kind == "item.completed":
        item = event.get("item", {})
        item_kind = item.get("type")
        if item_kind == "agent_message":
            text = item.get("text", "")
            if text:
                lines.append(text)
        elif item_kind == "command_execution":
            lines.append("$ " + str(item.get("command", "")))
    elif kind == "log":
        text = event.get("text", "")
        if text:
            lines.append(text)
    elif kind in {"error", "turn.failed"}:
        detail = event.get("error", event.get("message", ""))
        message = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
        lines.append("[错误] " + message)
    elif kind == "provider.warning":
        lines.append("[重连] " + str(event.get("message", "")))
    return lines


def append_trajectory(path, job, key):
    safe = scrub(job, key)
    record = trajectory.build(safe, app.LOCAL / "images" / job["id"])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(trajectory.dumps(record))


def submit_turn(prompt, workspace, resume_id):
    """提交一次指令；成功返回 (job_id, None)，失败返回 (None, 错误信息)。"""
    data = build_job_data(prompt, workspace, resume_id)
    try:
        summary = app.start_job(data)
    except ValueError as error:
        return None, str(error)
    return summary["id"], None


class Session:
    """单会话状态：轨迹路径框 + 指令框 + 运行日志 + 当前任务。"""

    def __init__(self, workspace, trajectory_path, key):
        self.workspace = workspace
        self.trajectory_path = trajectory_path
        self.key = key
        self.focus = "trajectory"
        self.editing = False
        self.buffer = ""
        self.drafts = {"trajectory": "", "instruction": ""}
        self.log = []
        self.scroll = 0
        self.status = ""
        self.busy = False
        self.job_id = None
        self.resume_id = None
        self.printed = 0

    def toggle_focus(self):
        if self.editing:
            self.pause_edit()
        self.focus = "instruction" if self.focus == "trajectory" else "trajectory"

    def start_edit(self):
        self.editing = True
        if self.focus == "trajectory":
            self.buffer = self.drafts["trajectory"] or (
                str(self.trajectory_path) if self.trajectory_path else "")
        else:
            self.buffer = self.drafts["instruction"]

    def pause_edit(self):
        """切到另一个框时把当前还没确认的输入存成草稿，不丢弃；回到这个框会自动恢复。
        真正放弃输入要靠 Esc（见 cancel_edit）。"""
        self.drafts[self.focus] = self.buffer
        self.editing = False
        self.buffer = ""

    def cancel_edit(self):
        self.drafts[self.focus] = ""
        self.editing = False
        self.buffer = ""

    def confirm_edit(self):
        if self.focus == "trajectory":
            path, error = validate_trajectory_path(self.buffer)
            if error:
                self.status = error
                return
            self.trajectory_path = path
            self.drafts["trajectory"] = ""
            self.status = ""
            self.editing = False
            self.buffer = ""
            self.focus = "instruction"
            return
        prompt = self.buffer.strip()
        if not prompt:
            self.status = "指令不能为空"
            return
        if self.trajectory_path is None:
            self.status = "请先设置轨迹保存路径"
            return
        job_id, error = submit_turn(prompt, self.workspace, self.resume_id)
        if error:
            self.status = "[提交失败] " + error
            self.editing = False
            self.buffer = ""
            return
        self.job_id = job_id
        self.printed = 0
        self.busy = True
        self.status = "运行中…"
        self.log.append("> " + prompt)
        self.drafts["instruction"] = ""
        self.editing = False
        self.buffer = ""

    def poll(self):
        if not self.job_id:
            return
        with app.LOCK:
            job = app.JOBS.get(self.job_id)
            if job is None:
                self.log.append("[任务记录丢失]")
                self.busy = False
                self.job_id = None
                return
            events = list(job["events"])
            finished = bool(job.get("finished_at"))
            snapshot = dict(job) if finished else None
        for event in events[self.printed:]:
            self.log.extend(format_event(event))
        self.printed = len(events)
        if not finished:
            return
        if snapshot.get("thread_id"):
            self.resume_id = snapshot["thread_id"]
        try:
            append_trajectory(self.trajectory_path, snapshot, self.key)
        except OSError as error:
            self.log.append("[轨迹写入失败] " + str(error))
        self.log.append("[本轮结束：" + str(snapshot.get("status", "")) + "]")
        if snapshot.get("error"):
            self.log.append("[" + str(snapshot.get("error_code") or "error") + "] " + str(snapshot["error"]))
        self.busy = False
        self.job_id = None
        self.status = ""

    def stop(self):
        if self.job_id:
            with app.LOCK:
                job = app.JOBS.get(self.job_id)
            if job:
                app.stop_job(job, "cancelled")
            self.status = "已请求停止…"


def char_width(ch):
    """字符在终端里实际占的列数：中日韩等全角字符占 2 列，其余占 1 列。
    输入框里直接用 len() 数字符数来定位光标，在纯 ASCII 下没问题，但中文输入时
    每个字占 2 列，必须按这个口径换算，光标才能真正落在文字末尾。"""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text):
    return sum(char_width(ch) for ch in text)


def truncate_tail_by_width(text, width):
    """保留文本末尾在给定终端列宽内能放下的部分（单行横向滚动用），按显示列宽
    而不是字符数截断，避免从一个全角字符中间切开导致花屏。"""
    width = max(0, width)
    if text_width(text) <= width:
        return text
    kept = []
    total = 0
    for ch in reversed(text):
        w = char_width(ch)
        if total + w > width:
            break
        kept.append(ch)
        total += w
    return "".join(reversed(kept))


def wrap_line_by_width(text, width):
    """把一行文本按终端列宽自动换行（而不是按字符数），正确处理中文等全角字符；
    空字符串返回 [""] 以保留空行。"""
    width = max(1, width)
    if not text:
        return [""]
    rows = []
    current = []
    current_width = 0
    for ch in text:
        w = char_width(ch)
        if current_width + w > width and current:
            rows.append("".join(current))
            current = []
            current_width = 0
        current.append(ch)
        current_width += w
    rows.append("".join(current))
    return rows


def wrap_buffer(buffer, width):
    """把可能含有换行符的完整输入内容按终端列宽拆成多行，用于多行指令框显示。"""
    rows = []
    for logical_line in buffer.split("\n"):
        rows.extend(wrap_line_by_width(logical_line, width))
    return rows


def labeled_border(label, width):
    """画输入框的单线上边框，并把标签嵌进横线中间，如 ┌─ 轨迹路径 ────────┐ 。"""
    text = "─ " + label + " "
    if len(text) + 2 > width:
        text = text[: max(0, width - 2)]
    remaining = max(0, width - 2 - len(text))
    return "┌" + text + "─" * remaining + "┐"


def closing_border(width):
    return "└" + "─" * max(0, width - 2) + "┘"


def box_line(text, width):
    """画一行框内容；超出宽度时保留末尾部分（通常是正在输入的光标附近）。按终端
    显示列宽截断/补空格，而不是字符数，这样中文等全角字符也能对齐。"""
    inner = max(0, width - 2)
    text = truncate_tail_by_width(text, inner)
    return "│" + text + " " * max(0, inner - text_width(text)) + "│"


def outer_top(title, width):
    """画外层的双线顶边，标题居中嵌入，如 ╔═ Codex 会话 ═══════╗ 。"""
    text = " " + title + " "
    if len(text) + 2 > width:
        text = text[: max(0, width - 2)]
    remaining = max(0, width - 2 - len(text))
    left = remaining // 2
    right = remaining - left
    return "╔" + "═" * left + text + "═" * right + "╗"


def outer_bottom(width):
    return "╚" + "═" * max(0, width - 2) + "╝"


def outer_side(width):
    return "║" + " " * max(0, width - 2) + "║"


def classify_key(key):
    """把 get_wch() 的返回值归类为 (名称, 原始字符)，屏蔽不同终端对特殊键的差异。"""
    if isinstance(key, str):
        code = ord(key) if len(key) == 1 else -1
        if code in (10, 13):
            return "enter", key
        if code == 27:
            return "escape", key
        if code in (127, 8):
            return "backspace", key
        if code == 9:
            return "tab", key
        if code == 4:
            return "submit", key
        return "char", key
    if key == getattr(curses, "KEY_MOUSE", -1000):
        return "mouse", None
    if key in (curses.KEY_ENTER,):
        return "enter", None
    if key in (curses.KEY_BACKSPACE,):
        return "backspace", None
    if key == curses.KEY_UP:
        return "up", None
    if key == curses.KEY_DOWN:
        return "down", None
    if key == curses.KEY_PPAGE:
        return "pgup", None
    if key == curses.KEY_NPAGE:
        return "pgdn", None
    return "other", key


def handle_mouse_click(session, hits, my, mx):
    """按最近一次 draw() 记录的可点击区域，把鼠标点击换算成"聚焦+开始编辑"。

    命中返回 True；没点到任何框返回 False，调用方不需要做任何事。
    """
    for box_name, y0, x0, h, w in hits:
        if y0 <= my < y0 + h and x0 <= mx < x0 + w:
            if session.editing and session.focus == box_name:
                return True
            if session.editing:
                session.pause_edit()
            session.focus = box_name
            session.start_edit()
            return True
    return False


def handle_key(session, key):
    """处理一次按键；返回 False 表示请求退出（已先停止任务），否则返回 True。"""
    name, char = classify_key(key)
    if name == "tab":
        session.toggle_focus()
        return True
    if session.editing:
        if name in ("enter", "submit"):
            session.confirm_edit()
        elif name == "escape":
            session.cancel_edit()
        elif name == "backspace":
            session.buffer = session.buffer[:-1]
        elif name == "char":
            session.buffer += char
        return True
    if name == "enter":
        session.start_edit()
    elif name == "up":
        session.scroll += 1
    elif name == "down":
        session.scroll = max(0, session.scroll - 1)
    elif name == "pgup":
        session.scroll += 5
    elif name == "pgdn":
        session.scroll = max(0, session.scroll - 5)
    elif name == "char":
        if char in ("x", "\x18"):
            session.stop()
        elif char in ("q", "Q", "\x11"):
            session.stop()
            return False
    return True


def safe_addnstr(stdscr, y, x, text, n, attr=0):
    try:
        stdscr.addnstr(y, x, text, max(0, n), attr)
    except curses.error:
        pass


def init_colors():
    """初始化配色；终端不支持颜色时静默退化为单色高亮，不影响功能。"""
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(4, curses.COLOR_WHITE, curses.COLOR_RED)
        return {
            "frame": curses.color_pair(1),
            "box": curses.color_pair(1),
            "box_focus": curses.color_pair(2) | curses.A_BOLD,
            "warn": curses.color_pair(4) | curses.A_BOLD,
        }
    except curses.error:
        return {
            "frame": 0,
            "box": 0,
            "box_focus": curses.A_REVERSE,
            "warn": curses.A_BOLD | curses.A_REVERSE,
        }


def draw_session(stdscr, session, y, x, h, w, colors, hits):
    """画整个会话：外层双线框 + 轨迹路径/指令两个单线输入框 + 日志。

    把每个输入框的可点击区域记录进 hits；若当前聚焦框正在编辑，返回真实光标应停留的
    (行, 列)，没有编辑中则返回 None。
    """
    title = "Codex 会话" + (" [运行中]" if session.busy else "")
    if w < MIN_WIDTH or h < MIN_HEIGHT:
        safe_addnstr(stdscr, y, x, "(" + title + "：窗口太小，请调大终端)", w, colors["frame"])
        return None
    safe_addnstr(stdscr, y, x, outer_top(title, w), w, colors["frame"])
    for row in range(1, h - 1):
        safe_addnstr(stdscr, y + row, x, outer_side(w), w, colors["frame"])
    safe_addnstr(stdscr, y + h - 1, x, outer_bottom(w), w, colors["frame"])

    inner_x, inner_w = x + 2, max(1, w - 4)
    cursor = None

    traj_focus = session.focus == "trajectory"
    traj_attr = colors["box_focus"] if traj_focus else colors["box"]
    safe_addnstr(stdscr, y + 1, inner_x, labeled_border("轨迹路径", inner_w), inner_w, traj_attr)
    if traj_focus and session.editing:
        shown = session.buffer
    else:
        shown = str(session.trajectory_path) if session.trajectory_path else "(点击或 Enter 设置)"
    truncated = truncate_tail_by_width(shown, max(0, inner_w - 2))
    safe_addnstr(stdscr, y + 2, inner_x, box_line(shown, inner_w), inner_w, traj_attr)
    safe_addnstr(stdscr, y + 3, inner_x, closing_border(inner_w), inner_w, traj_attr)
    hits.append(("trajectory", y + 1, inner_x, 3, inner_w))
    if traj_focus and session.editing:
        cursor = (y + 2, inner_x + 1 + text_width(truncated))

    instr_focus = session.focus == "instruction"
    instr_attr = colors["box_focus"] if instr_focus else colors["box"]
    instr_top_y = y + h - INSTR_CONTENT_ROWS - 4
    safe_addnstr(stdscr, instr_top_y, inner_x, labeled_border("指令", inner_w), inner_w, instr_attr)
    if instr_focus and session.editing:
        rows = wrap_buffer(session.buffer, max(1, inner_w - 2))
    else:
        rows = ["(点击或 Enter 输入指令，过长会自动换行显示，Enter 提交)"]
    visible = rows[-INSTR_CONTENT_ROWS:]
    pad_rows = INSTR_CONTENT_ROWS - len(visible)
    for i in range(INSTR_CONTENT_ROWS):
        content = "" if i < pad_rows else visible[i - pad_rows]
        safe_addnstr(stdscr, instr_top_y + 1 + i, inner_x, box_line(content, inner_w), inner_w, instr_attr)
    border_y = instr_top_y + INSTR_CONTENT_ROWS + 1
    status_y = instr_top_y + INSTR_CONTENT_ROWS + 2
    safe_addnstr(stdscr, border_y, inner_x, closing_border(inner_w), inner_w, instr_attr)
    safe_addnstr(stdscr, status_y, inner_x, session.status, inner_w)
    hits.append(("instruction", instr_top_y, inner_x, INSTR_CONTENT_ROWS + 2, inner_w))
    if instr_focus and session.editing:
        cursor = (instr_top_y + INSTR_CONTENT_ROWS, inner_x + 1 + text_width(visible[-1]))

    log_top = y + 4
    log_rows = max(0, instr_top_y - 1 - log_top)
    lines = []
    for raw_line in session.log:
        lines.extend(wrap_line_by_width(raw_line, inner_w))
    total = len(lines)
    session.scroll = max(0, min(session.scroll, max(0, total - log_rows)))
    start = max(0, total - log_rows - session.scroll)
    for offset, line in enumerate(lines[start:start + log_rows]):
        safe_addnstr(stdscr, log_top + offset, inner_x, line, inner_w)
    return cursor


def draw(stdscr, session, colors, warning=""):
    """画整个屏幕；返回 (hits, cursor) 供调用方做鼠标命中测试和定位真实光标。"""
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    if height < 3 or width < 10:
        stdscr.refresh()
        return [], None
    top_offset = 0
    if warning:
        safe_addnstr(stdscr, 0, 0, warning, width, colors["warn"])
        top_offset = 1
    hits = []
    cursor = draw_session(stdscr, session, top_offset, 0, height - 1 - top_offset, width, colors, hits)
    safe_addnstr(stdscr, height - 1, 0, HINT, width)
    stdscr.refresh()
    return hits, cursor


def run(stdscr, workspace, trajectory_path, warning=""):
    curses.curs_set(0)
    stdscr.timeout(120)
    try:
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        curses.mouseinterval(0)
    except curses.error:
        pass
    colors = init_colors()
    session = Session(workspace, trajectory_path, resolve_key())
    while True:
        session.poll()
        hits, cursor = draw(stdscr, session, colors, warning)
        if cursor:
            try:
                curses.curs_set(1)
                stdscr.move(*cursor)
            except curses.error:
                pass
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        try:
            key = stdscr.get_wch()
        except curses.error:
            continue
        except KeyboardInterrupt:
            key = "\x11"
        name, _ = classify_key(key)
        if name == "mouse":
            try:
                _, mx, my, _, _ = curses.getmouse()
            except curses.error:
                continue
            handle_mouse_click(session, hits, my, mx)
            continue
        if not handle_key(session, key):
            return


def main():
    parser = argparse.ArgumentParser(
        description="Codex 终端客户端（对话框界面，复用网页工作台的 setting.json 配置；"
                     "多个会话请在 tmux/多个终端标签里各开一份）")
    parser.add_argument("--settings", help="JSON 配置文件路径，默认项目根目录/setting.json，与网页工作台一致")
    parser.add_argument("--workspace", help="本次会话使用的项目绝对路径，默认当前终端所在目录")
    parser.add_argument("--trajectory", help="轨迹保存文件的绝对路径；省略则自动生成一个初始值，仍可在界面里改")
    arguments = parser.parse_args()
    if arguments.settings:
        app.SETTINGS_PATH = Path(arguments.settings).expanduser().resolve()
    app.initialize()
    ensure_codex_installed()

    missing = []
    if not app.SETTINGS.get("model"):
        missing.append("未选择模型")
    if not resolve_key():
        missing.append("未找到 API Key")
    warning = ""
    if missing:
        warning = ("⚠ 警告：" + "、".join(missing) + "，界面仍会正常显示，但提交指令会被拒绝；"
                   "请先在网页工作台\u201c连接与模型\u201d中配置，或用 --settings 指定一份已配置好的 setting.json")

    workspace_input = arguments.workspace or app.SETTINGS.get("workspace") or str(Path.cwd())
    try:
        workspace = str(app.workspace_path(workspace_input))
    except ValueError as error:
        raise SystemExit(str(error)) from None

    if arguments.trajectory:
        trajectory_path, error = validate_trajectory_path(arguments.trajectory)
        if error:
            raise SystemExit(error)
    else:
        trajectory_path = default_trajectory_path()
        trajectory_path.parent.mkdir(parents=True, exist_ok=True)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("请在真实终端里运行本脚本（不支持管道/重定向输入输出）。")

    print("工作目录：" + workspace)
    print("模型：" + (app.SETTINGS.get("model") or "(未设置)") + "　接口：" + app.SETTINGS["base_url"])
    print("（配置来自 " + str(app.SETTINGS_PATH) + "，本脚本不会修改该文件）")
    print("轨迹路径初始值：" + str(trajectory_path) + "（界面里可随时点击/编辑修改）")
    if warning:
        print(warning)
    print("即将进入对话框界面：鼠标点击或 Tab+Enter 操作，q 退出。按 Enter 继续……")
    try:
        input()
    except EOFError:
        pass

    curses.wrapper(run, workspace, trajectory_path, warning)
    print("已退出。")


if __name__ == "__main__":
    main()
