#!/usr/bin/env python3
"""The render queue: sends .blend files through Blender one at a time, and survives crashes and reboots.

People and scripts use the same command, so they always see the same queue. `render.py worker` is the service that does
the rendering. Every job is a folder in jobs/ with its job.json.

Settings, as environment variables:
  RENDER_ROOT              where jobs and results are kept (default ~/renders)
  RENDER_BLENDER           the Blender to use (default ~/blender/blender)
  RENDER_PRIORITY_SERVICE  a systemd user service that shares the GPU and goes first
  RENDER_PRIORITY_JOBS     that service's list of jobs, a JSON list of {"status", "lane"}
"""
import argparse, contextlib, fcntl, json, os, re, shutil, subprocess, sys, tarfile, threading, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("RENDER_ROOT", Path.home() / "renders"))
BLENDER = [os.environ.get("RENDER_BLENDER", str(Path.home() / "blender/blender"))]
PRIORITY_SERVICE = os.environ.get("RENDER_PRIORITY_SERVICE")
PRIORITY_JOBS = Path(os.environ["RENDER_PRIORITY_JOBS"]) if os.environ.get("RENDER_PRIORITY_JOBS") else None
MIN_FREE = 20e9
TRIES = 3  # starts in a row without a new frame
SETTLED = 10  # seconds a dropped file must stay the same size
QUIET = 20  # seconds without news from the priority service before a render starts: its next job often comes right after the last
OPEN = ("queued", "rendering")


class Problem(Exception):
    """A failure worded for whoever asked."""


# --- Jobs on disk

@contextlib.contextmanager
def locked():
    with open(ROOT / ".state/lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def prepare():
    for d in ("in", "jobs", ".state", ".uploads"):
        (ROOT / d).mkdir(parents=True, exist_ok=True)


def save(path, data):
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def load(folder):
    """The job, or None when its folder is gone or not complete yet."""
    try:
        return json.loads((folder / "job.json").read_text(encoding="utf-8")) | {"folder": str(folder)}
    except (OSError, ValueError):
        return None


def jobs():
    found = [j for d in (ROOT / "jobs").iterdir() if (j := load(d))]
    return sorted(found, key=lambda j: j["id"])


def job(id):
    for j in jobs():
        if j["id"] == id:
            return j
    raise Problem(f"There is no render {id}")


def change(folder, states, **new):
    """Changes the job only while it is in one of these states. Returns whether it was."""
    with locked():
        j = load(Path(folder))
        if not j or j["state"] not in states:
            return False
        j.pop("folder")
        save(Path(folder) / "job.json", j | new)
        return True


def check(path, name):
    with open(path, "rb") as f:
        # Plain, or compressed with zstd or gzip.
        if not f.read(7).startswith((b"BLENDER", b"\x28\xb5\x2f\xfd", b"\x1f\x8b")):
            raise Problem(f"{name} isn't a Blender file")


def add(source, name, by, still=None, frames=None, anyway=False, move=False, size=None):
    """Queues a file. `source` is a path, or an open stream that must hold exactly `size` bytes."""
    prepare()
    if isinstance(source, (str, Path)):
        check(source, name)  # before anything is moved
    name = re.sub(r"\.blend$", "", name, flags=re.I)
    slug = re.sub(r"[^\w.-]+", "-", name).strip("-.")[:60] or "render"
    if shutil.disk_usage(ROOT).free < MIN_FREE + (size or 0):
        raise Problem(f"Less than {MIN_FREE / 1e9:.0f} GB would be free on the server. Delete old renders first.")
    with locked():
        used = [int(m[0]) for d in (ROOT / "jobs").iterdir() if (m := re.match(r"\d+", d.name))]
        id = max(used, default=0) + 1
        folder = ROOT / "jobs" / f"{id:04}-{slug}"
        (folder / "frames").mkdir(parents=True)
    blend = folder / f"{slug}.blend"
    try:
        if isinstance(source, (str, Path)):
            (shutil.move if move else shutil.copyfile)(source, blend)
        else:
            with open(blend, "wb") as f:
                shutil.copyfileobj(source, f, 1 << 20)
            if blend.stat().st_size != size:
                raise Problem("The upload was cut off. Nothing was queued.")
            check(blend, name)
    except BaseException:
        shutil.rmtree(folder)
        raise
    # Written last: until now nobody sees the job.
    save(folder / "job.json", {
        "id": id, "name": name, "file": blend.name, "by": by, "state": "queued", "still": still, "frames": frames, "anyway": anyway,
        "added": time.time(), "started": None, "ended": None, "done": 0, "total": None, "left": None, "tries": 0, "best": 0, "error": None, "result": None})
    return load(folder)


def state():
    """What the worker does now."""
    prepare()
    with open(ROOT / ".state/worker.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return "off"
        except BlockingIOError:
            pass
    try:
        return (ROOT / ".state/worker").read_text()
    except OSError:
        return "idle"


def overview():
    now = state()
    all = jobs()
    waiting = [j for j in all if j["state"] in OPEN]
    for j in all:
        result = Path(j["result"] or "")
        j["size"] = result.stat().st_size if j["result"] and result.is_file() else 0
    ended = sorted((j for j in all if j["state"] not in OPEN), key=lambda j: -(j["ended"] or 0))
    return {"state": now, "paused": (ROOT / ".state/paused").exists(), "jobs": waiting + ended}


def log_end(j, lines=60):
    try:
        with open(Path(j["folder"]) / "blender.log", "rb") as f:
            f.seek(max(0, f.seek(0, 2) - 20_000))
            return "\n".join(f.read().decode(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


# --- The worker

def say(text):
    path = ROOT / ".state/worker"
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
        print(text, flush=True)


def priority_active():
    return bool(PRIORITY_SERVICE) and subprocess.run(["systemctl", "--user", "is-active", "--quiet", PRIORITY_SERVICE]).returncode == 0


def held(quiet=0):
    """Why nothing may render now, or None. `quiet` is how long the list of priority jobs must have been unchanged."""
    if (ROOT / ".state/paused").exists():
        return "paused"
    if PRIORITY_JOBS is None:
        return None
    try:
        saved = json.loads(PRIORITY_JOBS.read_text(encoding="utf-8"))
        working = any(j.get("lane", "main") == "main" and j["status"] in OPEN + ("running",) for j in saved)
        busy = working or 0 <= time.time() - PRIORITY_JOBS.stat().st_mtime < quiet
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "waiting: can't read what the priority service is doing"
    return "waiting for the priority service" if busy and priority_active() else None


def take_drops(seen):
    """Queues files from the drop folder once they stopped growing. `seen` remembers name -> (size, since)."""
    for p in (ROOT / "in").iterdir():
        if p.name.startswith(".") or p.suffix.lower() != ".blend" or not p.is_file():
            continue
        size = p.stat().st_size
        if seen.get(p.name, (None,))[0] != size:
            seen[p.name] = (size, time.monotonic())
        elif time.monotonic() - seen[p.name][1] >= SETTLED:
            still = p.name.lower().endswith(".still.blend")
            del seen[p.name]
            try:
                add(p, re.sub(r"\.still\.blend$", "", p.name, flags=re.I), "drop folder", still="current" if still else None, move=True)
            except Problem as e:
                print(f"{p.name}: {e}", flush=True)
                if p.exists():
                    seen[p.name] = (size, time.monotonic() + 60)  # such as a full disk: try again later


def finished(folder, names):
    count = 0
    for n in names:
        with contextlib.suppress(OSError):
            count += (folder / "frames" / n).stat().st_size > 0
    return count


def clean(folder):
    """Blender skips every frame file that exists, also a broken one. Only empty ones and the last can be broken."""
    files = sorted((folder / "frames").iterdir(), key=lambda p: p.stat().st_mtime_ns)
    for p in files:
        if p == files[-1] or p.stat().st_size == 0:
            p.unlink()


def follow(out, log):
    """Copies Blender's output to the log, and puts every saved frame on the disk for good."""
    for line in out:
        if m := re.match(r"Saved: '(.+)'", line):
            with contextlib.suppress(OSError), open(m[1], "rb") as f:
                os.fsync(f.fileno())
        # Several lines per sample would bury what matters.
        if not line.startswith("Fra:"):
            log.write(line)
            log.flush()


def stop(p):
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def make_video(folder, info, target):
    """Feeds the pictures one by one, so gaps and odd numbers in their names don't matter."""
    temp = target.with_name(".making.mp4")
    with open(folder / "blender.log", "a") as log:
        p = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "image2pipe", "-framerate", info["fps"], "-c:v", "png", "-i", "-",
                              "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temp)],
                             stdin=subprocess.PIPE, stdout=log, stderr=log)
        with contextlib.suppress(BrokenPipeError), p.stdin:
            for n in info["frames"]:
                with open(folder / "frames" / n, "rb") as f:
                    shutil.copyfileobj(f, p.stdin)
    if p.wait():
        raise Problem("The frames are finished, but making the video failed. See the log.")
    os.replace(temp, target)


def render(j, tick=1.0):
    folder = Path(j["folder"])
    if not change(folder, OPEN, state="rendering", started=j["started"] or time.time()):
        return
    say("rendering")
    clean(folder)
    info_file = folder / "info.json"
    info_file.unlink(missing_ok=True)
    began = first = shown = None
    checked = time.monotonic()
    with open(folder / "blender.log", "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%d %b %H:%M:%S')}\n")
        log.flush()
        p = subprocess.Popen([*BLENDER, "-b", "--disable-autoexec", str(folder / j["file"]), "--python-exit-code", "3", "--python", str(HERE / "job_setup.py"),
                              "-a", "--", str(folder)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        reader = threading.Thread(target=follow, args=(p.stdout, log))
        reader.start()
        info, why = None, None
        try:
            while p.poll() is None:
                time.sleep(tick)
                if not info and info_file.exists():
                    info = json.loads(info_file.read_text())
                    began, first = time.monotonic(), finished(folder, info.get("frames", []))
                done = finished(folder, info.get("frames", [])) if info else None
                if done != shown:
                    shown = done
                    each = (time.monotonic() - began) / (done - first) if done > first else None
                    if not change(folder, ("rendering",), done=done, total=len(info.get("frames", [])) or None, left=each and each * (len(info["frames"]) - done)):
                        stop(p)
                elif (load(folder) or {}).get("state") != "rendering":  # cancelled, or its folder was deleted
                    stop(p)
                if time.monotonic() - checked >= 5 * tick and p.poll() is None:
                    checked = time.monotonic()
                    if why := held():
                        stop(p)
        finally:  # whatever goes wrong here, Blender may not keep running
            if p.poll() is None:
                stop(p)
            reader.join()
    if why:
        change(folder, ("rendering",), state="queued", left=None)
        return
    j = load(folder)
    if not j or j["state"] != "rendering":  # cancelled
        return
    info = json.loads(info_file.read_text()) if info_file.exists() else {}
    if info.get("problem"):
        change(folder, ("rendering",), state="failed", error=info["problem"], ended=time.time())
        return
    names = info.get("frames", [])
    done = finished(folder, names)
    if names and done == len(names):
        result = folder / "frames"
        if info["video"] and len(names) > 1:
            result = folder / f"{Path(j['file']).stem}.mp4"
            make_video(folder, info, result)
        elif len(names) == 1:
            result = result / names[0]
        change(folder, ("rendering",), state="done", done=done, total=len(names), left=None, error=None, ended=time.time(), result=str(result))
        return
    # The last frame is rendered again on every start, so only a higher count than ever before is progress.
    tries = 0 if done > j["best"] else j["tries"] + 1
    new = {"tries": tries, "best": max(done, j["best"]), "done": done, "left": None}
    if tries >= TRIES:
        errors = [l.strip() for l in log_end(j, 400).splitlines() if "error" in l.lower() or "out of memory" in l.lower()]
        new |= {"state": "failed", "error": errors[-1][:300] if errors else f"Blender stopped {TRIES} times without a new frame. See the log.", "ended": time.time()}
    else:
        new["state"] = "queued"
    change(folder, ("rendering",), **new)


def step(seen, tick=1.0):
    """One round of the worker. Returns whether there was something to do."""
    take_drops(seen)
    todo = [j for j in jobs() if j["state"] in OPEN]
    if not todo:
        say("paused" if (ROOT / ".state/paused").exists() else "idle")
        return False
    if why := held(QUIET):
        say(why)
        return False
    try:
        render(todo[0], tick)
    except Exception as e:  # one bad job must not stop the others
        print(f"{todo[0]['name']}: {e!r}", flush=True)
        change(todo[0]["folder"], ("rendering",), state="failed", error=str(e), left=None, ended=time.time())
    return True


def worker():
    prepare()
    with open(ROOT / ".state/worker.lock", "a") as f:
        # Asking for the state holds this for a moment, so a second worker is only certain after a while.
        for n in range(20):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.25)
        else:
            raise Problem("The render service is already running")
        seen = {}
        while True:
            if not step(seen):
                time.sleep(3)


# --- The command

def describe(j):
    share = f"{j['done']}/{j['total']}" if j["total"] else "-"
    left = f"about {max(1, round(j['left'] / 60))} min left" if j["left"] else ""
    return f"{j['id']:>4}  {j['state']:<10} {share:>9}  {j['name']}  by {j['by']}  {j['error'] or j['result'] or left}".rstrip()


def positive_range(text):
    m = re.fullmatch(r"(\d+)-(\d+)", text)
    if not m or int(m[1]) > int(m[2]):
        raise argparse.ArgumentTypeError("use FIRST-LAST, such as 1-120")
    return [int(m[1]), int(m[2])]


def add_options(p):
    what = p.add_mutually_exclusive_group()
    what.add_argument("--still", nargs="?", const="current", type=lambda t: t if t == "current" else int(t), metavar="N", help="only frame N, or the file's current frame")
    what.add_argument("--frames", type=positive_range, metavar="A-B", help="only these frames")
    p.add_argument("--by", default="someone", help="who asks")
    p.add_argument("--anyway", action="store_true", help="render even when textures are missing")


def arguments():
    p = argparse.ArgumentParser(description="The render queue on the server.")
    p.add_argument("--json", action="store_true", help="answer in JSON")
    sub = p.add_subparsers(dest="do", required=True)
    c = sub.add_parser("add", help="queue a .blend file")
    c.add_argument("file", help="path, or - to read it from standard input")
    add_options(c)
    c.add_argument("--name", help=argparse.SUPPRESS)
    c.add_argument("--size", type=int, help=argparse.SUPPRESS)
    c.add_argument("--move", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("list", help="the worker and all jobs")
    for name, text in (("show", "one job, with the end of its log"), ("wait", "return when it ends; exit code 0 only when it is done"), ("cancel", "stop it and keep its frames"),
                       ("retry", "go on with a failed or cancelled job"), ("send", argparse.SUPPRESS)):
        sub.add_parser(name, help=text).add_argument("id", type=int)
    sub.choices["retry"].add_argument("--anyway", action="store_true", help="render even when textures are missing")
    sub.add_parser("pause", help="stop the whole queue")
    sub.add_parser("resume", help="go on with the queue")
    sub.add_parser("worker", help="the service itself")
    for c in sub.choices.values():
        c.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return p


def main():
    a = arguments().parse_args()
    if a.do == "worker":
        return worker()
    prepare()
    answer, code = None, 0
    if a.do == "add":
        if a.file == "-":
            if a.name is None or a.size is None:
                raise Problem("Reading from standard input needs --name and --size")
            source = sys.stdin.buffer
        else:
            source = Path(a.file).expanduser()
            if not source.is_file():
                raise Problem(f"There is no file {a.file}")
        answer = add(source, a.name or source.name, a.by, a.still, a.frames, a.anyway, a.move, a.size)
    elif a.do == "list":
        answer = overview()
    elif a.do in ("pause", "resume"):
        paused = ROOT / ".state/paused"
        paused.touch() if a.do == "pause" else paused.unlink(missing_ok=True)
        answer = overview()
    elif a.do == "send":
        j = job(a.id)
        if j["state"] != "done":
            raise Problem(f"{j['name']} isn't done yet")
        result = Path(j["result"])
        name = Path(j["file"]).stem + ("" if result.is_dir() else result.suffix)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as t:
            t.add(result, name)
        return
    else:
        j = job(a.id)
        if a.do == "cancel" and not change(j["folder"], OPEN, state="cancelled", left=None, ended=time.time()):
            raise Problem(f"{j['name']} has already ended")
        if a.do == "retry" and not change(j["folder"], ("failed", "cancelled"), state="queued", tries=0, best=0, error=None, ended=None, anyway=a.anyway or j["anyway"]):
            raise Problem(f"Only a failed or cancelled render can be tried again, and {j['name']} is {j['state']}")
        while a.do == "wait" and (j := job(a.id))["state"] in OPEN:
            time.sleep(3)
        answer = job(a.id)
        if a.do == "show":
            answer["log"] = log_end(answer)
        if a.do == "wait":
            code = 0 if answer["state"] == "done" else 1
    if a.json:
        print(json.dumps(answer))
    elif "jobs" in answer:
        print("\n".join([f"Queue: {answer['state']}", *map(describe, answer["jobs"])]))
    else:
        print(describe(answer) + (f"\n\n{answer['log']}" if answer.get("log") else ""))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problem as e:
        sys.exit(str(e))
