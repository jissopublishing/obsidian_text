#!/usr/bin/env python3
"""Stop hook: copy this Claude conversation into Obsidian daily notes.

- Each message goes into the daily note for its own date (YYYY-MM-DD.md,
  in the Daily folder of the vault, matching the Daily Notes setting).
- The conversation is kept inside one marked block per session, so the
  user's own writing in the daily note is never touched.
- The user's words and Claude's replies are kept in full (system notes and
  tool output are left out). Images the user sends are saved under
  Daily/attachments/YYYY-MM-DD/ and embedded in the note.
- A "今日の作業（自動）" list is kept at the top of each daily note, built
  from that day's git commits in the vault (log-only commits left out).
- Afterwards the change is committed and pushed if the vault is a git repo.

Works on Linux, macOS and Windows. Pass a vault path as the first argument
(or set OBSIDIAN_VAULT) to write to another vault.
"""
import json, os, re, sys, subprocess, datetime, base64, hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
VAULT = (sys.argv[1] if len(sys.argv) > 1 else None) or os.environ.get("OBSIDIAN_VAULT") or os.path.dirname(os.path.dirname(HERE))
DAILY_DIR = os.environ.get("OBSIDIAN_DAILY_DIR", "Daily")  # daily notes folder in the vault
DEBUG = os.path.join(VAULT, "Logs", "_hook_debug.log")


def dbg(msg):
    try:
        os.makedirs(os.path.dirname(DEBUG), exist_ok=True)
        with open(DEBUG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M} {msg}\n")
    except Exception:
        pass


def clean(t):
    t = re.sub(r"<system-reminder>.*?</system-reminder>", "", t, flags=re.S)
    t = re.sub(r"<(command-[a-z-]+|local-command-stdout)>.*?</\1>", "", t, flags=re.S)
    t = re.sub(r"\[Image: source: [^\]]*\]", "", t)
    return t.strip()


EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
SAVED = []  # image files written this run, for git


def save_image(b, day):
    src = b.get("source") or {}
    if src.get("type") != "base64" or not src.get("data"):
        return "[画像]"
    raw = base64.b64decode(src["data"])
    name = hashlib.sha1(raw).hexdigest()[:12] + "." + EXT.get(src.get("media_type"), "png")
    rel = f"{DAILY_DIR}/attachments/{day}/{name}"
    path = os.path.join(VAULT, *rel.split("/"))
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(raw)
        SAVED.append(path)
    return f"![[{rel}]]"


def texts(content, role, day):
    if isinstance(content, str):
        return [clean(content)]
    out = []
    for b in content or []:
        k = b.get("type")
        if k == "text":
            out.append(clean(b.get("text", "")))
        elif k == "image" and role == "user":
            try:
                out.append(save_image(b, day))
            except Exception as e:
                dbg(f"image save failed: {e!r}")
                out.append("[画像]")
    return [x for x in out if x]


def read_messages(tp):
    by_day = {}
    for raw in open(tp, encoding="utf-8"):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        role = e.get("type")
        if role not in ("user", "assistant") or e.get("isMeta") or e.get("isSidechain"):
            continue
        try:
            t = datetime.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).astimezone()
        except Exception:
            t = datetime.datetime.now().astimezone()
        parts = texts((e.get("message") or {}).get("content"), role, t.strftime("%Y-%m-%d"))
        if not parts:
            continue
        who = "斎藤" if role == "user" else "Claude"
        by_day.setdefault(t.strftime("%Y-%m-%d"), []).append(
            f"**{who}** ({t:%H:%M})\n\n" + "\n\n".join(parts) + "\n")
    return by_day


def write_block(path, sid, body):
    start, end = f"<!-- claude-log:{sid} start -->", f"<!-- claude-log:{sid} end -->"
    block = f"{start}\n## Claude 会話ログ（{sid[:8]}）\n\n{body}\n{end}"
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    if start in old and end in old:
        new = re.sub(re.escape(start) + r".*?" + re.escape(end), lambda m: block, old, flags=re.S)
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + block + "\n"
    if new != old:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)
        return True
    return False


def day_commits(day):
    if not os.path.isdir(os.path.join(VAULT, ".git")):
        return []
    d = datetime.date.fromisoformat(day)
    p = subprocess.run(["git", "-C", VAULT, "log", f"--since={d} 00:00", f"--until={d + datetime.timedelta(days=1)} 00:00",
                        "--reverse", "--format=%ad\t%s", "--date=format-local:%H:%M"],
                       capture_output=True, text=True, timeout=60, encoding="utf-8")
    out = []
    for line in p.stdout.splitlines():
        t, _, subj = line.partition("\t")
        if subj and not subj.startswith("Claude log to daily notes"):
            out.append(f"- {t} {subj}")
    return out


def write_work(path, day):
    items = day_commits(day)
    if not items:
        return False
    start, end = "<!-- claude-work:auto start -->", "<!-- claude-work:auto end -->"
    block = f"{start}\n## 今日の作業（自動）\n\n" + "\n".join(items) + f"\n{end}"
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    if start in old and end in old:
        new = re.sub(re.escape(start) + r".*?" + re.escape(end), lambda m: block, old, flags=re.S)
    else:
        new = block + "\n\n" + old.lstrip()
    if new != old:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)
        return True
    return False


def git_sync(paths, msg):
    if not os.path.isdir(os.path.join(VAULT, ".git")):
        return
    g = lambda *a: subprocess.run(["git", "-C", VAULT, *a], capture_output=True, text=True, timeout=60)
    g("add", *paths)
    if g("commit", "-q", "-m", msg).returncode == 0:
        g("pull", "-q", "--rebase", "--autostash")
        p = g("push", "-q")
        if p.returncode != 0:
            dbg(f"push failed: {p.stderr.strip()[:200]}")


def main():
    try:
        data = json.load(sys.stdin)
    except Exception as e:
        dbg(f"no stdin json: {e}")
        return
    tp, sid = data.get("transcript_path", ""), data.get("session_id", "nosession")
    if not tp or not os.path.exists(tp):
        dbg(f"transcript not found: {tp!r}")
        return
    changed = []
    for day, msgs in read_messages(tp).items():
        folder = os.path.join(VAULT, DAILY_DIR)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{day}.md")
        if write_block(path, sid, "\n".join(msgs)):
            changed.append(path)
        try:
            if write_work(path, day) and path not in changed:
                changed.append(path)
        except Exception as e:
            dbg(f"work list failed: {e!r}")
    changed += SAVED
    if changed:
        git_sync(changed, f"Claude log to daily notes ({sid[:8]})")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        dbg(f"error: {e!r}")
