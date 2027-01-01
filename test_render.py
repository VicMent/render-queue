"""Tests with a pretend Blender. Linux only: python3 -m unittest test_render -v"""
import io, json, os, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

import client, render

# Behaves like Blender where it matters: skips frames that exist, and can crash at a frame.
FAKE = r'''
import json, os, sys, time
from pathlib import Path
folder = Path(sys.argv[-1]); job = json.loads((folder / "job.json").read_text())
plan = json.loads((folder / job["file"]).read_text()[7:])
names = [f"{n:04}.png" for n in range(1, plan["frames"] + 1)]
if plan.get("problem"): (folder / "info.json").write_text(json.dumps({"problem": plan["problem"]})); time.sleep(0.2); sys.exit(7)
(folder / "info.json").write_text(json.dumps({"problem": None, "video": False, "fps": "24/1", "frames": names}))
for n in names:
    f = folder / "frames" / n
    if f.exists(): continue
    if n == plan.get("crash"): print("Error: out of memory", flush=True); sys.exit(1)
    time.sleep(plan.get("slow", 0)); f.write_text("new"); print(f"Saved: '{f}'", flush=True)
'''


class Queue(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        t = Path(self.temp.name)
        (t / "fake.py").write_text(FAKE)
        render.ROOT, render.BLENDER, render.PRIORITY_JOBS = t / "renders", [sys.executable, str(t / "fake.py")], t / "priority.json"
        render.MIN_FREE, render.SETTLED, render.QUIET, render.priority_active = 0, 0.3, 0, lambda: True
        render.prepare()

    def add(self, name="chair.blend", **plan):
        data = b"BLENDER" + json.dumps({"frames": 5} | plan).encode()
        return render.add(io.BytesIO(data), name, "test", size=len(data))

    def step(self):
        return render.step({}, tick=0.02)

    def frames(self, j):
        return Path(j["folder"]) / "frames"

    def test_renders_everything_in_order(self):
        a, b = self.add(), self.add()
        self.assertNotEqual(a["folder"], b["folder"])
        self.step()
        self.assertEqual([j["state"] for j in render.jobs()], ["done", "queued"])
        self.assertEqual(render.job(1)["done"], 5)

    def test_broken_frames_are_made_again_and_good_ones_kept(self):
        j = self.add()
        for n, text in ((1, "old"), (2, ""), (3, "old"), (4, "half")):
            f = self.frames(j) / f"{n:04}.png"
            f.write_text(text)
            os.utime(f, (n, n))
        self.step()
        self.assertEqual([(self.frames(j) / f"{n:04}.png").read_text() for n in range(1, 6)], ["old", "new", "old", "new", "new"])

    def test_crashing_at_the_same_frame_ends(self):
        self.add(crash="0003.png")
        for n in range(4):
            self.assertEqual(render.job(1)["state"], "queued", n)
            self.step()
        j = render.job(1)
        self.assertEqual((j["state"], j["done"], j["error"]), ("failed", 2, "Error: out of memory"))
        self.assertTrue(render.change(j["folder"], ("failed",), state="queued", tries=0, best=0))

    def test_a_problem_with_the_file_fails_at_once(self):
        self.add(problem="Not packed in the file: brick.png")
        self.step()
        self.assertEqual((render.job(1)["state"], render.job(1)["error"]), ("failed", "Not packed in the file: brick.png"))

    def later(self, wait, act):
        t = threading.Thread(target=lambda: (wait(), act()))
        t.start()
        self.addCleanup(t.join)

    def two_frames(self):
        until = time.time() + 10
        while render.job(1)["done"] < 2 and time.time() < until:
            time.sleep(0.01)

    def test_priority_work_goes_first_and_the_render_continues(self):
        self.add(slow=0.15, frames=20)
        self.later(self.two_frames, lambda: render.PRIORITY_JOBS.write_text('[{"status": "running"}]'))
        self.step()
        j = render.job(1)
        self.assertEqual(j["state"], "queued")
        self.assertTrue(2 <= j["done"] < 20)
        self.assertFalse(self.step())
        self.assertEqual((render.ROOT / ".state/worker").read_text(), "waiting for the priority service")
        render.PRIORITY_JOBS.write_text('[{"status": "running", "lane": "api"}, {"status": "done"}]')
        self.step()
        self.assertEqual(render.job(1)["state"], "done")

    def test_waits_for_a_quiet_moment_between_priority_jobs(self):
        self.add()
        render.PRIORITY_JOBS.write_text('[{"status": "done"}]')
        render.QUIET = 20
        self.assertFalse(self.step())
        self.assertIsNone(render.held())  # a render that is going on doesn't stop for it
        os.utime(render.PRIORITY_JOBS, (1, 1))
        self.step()
        self.assertEqual(render.job(1)["state"], "done")

    def test_blender_ends_when_the_worker_has_an_error(self):
        j = self.add(slow=0.1, frames=100)
        with unittest.mock.patch.object(render, "held", side_effect=[None, RuntimeError("oops")]):
            self.step()
        self.assertEqual((render.job(1)["state"], render.job(1)["error"]), ("failed", "oops"))
        count = len(list(self.frames(j).iterdir()))
        time.sleep(0.5)
        self.assertEqual(len(list(self.frames(j).iterdir())), count)

    def test_an_unreadable_job_list_means_wait(self):
        render.PRIORITY_JOBS.write_text("nonsense")
        self.assertIn("can't read", render.held())

    def test_works_without_a_priority_service(self):
        render.PRIORITY_JOBS = None
        self.add()
        self.step()
        self.assertEqual(render.job(1)["state"], "done")

    def test_cancel_and_deleting_the_folder_stop_it(self):
        j = self.add(slow=0.15, frames=50)
        self.later(self.two_frames, lambda: render.change(j["folder"], render.OPEN, state="cancelled"))
        began = time.time()
        self.step()
        self.assertEqual(render.job(1)["state"], "cancelled")
        self.assertLess(time.time() - began, 5)

    def test_drop_folder_waits_for_the_upload(self):
        drop, seen = render.ROOT / "in/logo.still.blend", {}
        drop.write_bytes(b"BLEND")
        render.take_drops(seen)
        drop.write_bytes(b"BLENDER{}")
        time.sleep(0.35)
        render.take_drops(seen)
        self.assertEqual(render.jobs(), [])
        time.sleep(0.35)
        render.take_drops(seen)
        self.assertEqual([(j["name"], j["still"]) for j in render.jobs()], [("logo", "current")])
        self.assertFalse(drop.exists())

    def test_bad_uploads_leave_nothing(self):
        for data, size in ((b"BLENDER", 9), (b"a picture", 9)):
            with self.assertRaises(render.Problem):
                render.add(io.BytesIO(data), "x", "test", size=size)
        wrong = render.ROOT / "in/wrong.blend"
        wrong.write_text("a picture")
        with self.assertRaises(render.Problem):
            render.add(wrong, "wrong", "test", move=True)
        self.assertTrue(wrong.exists(), "a refused file stays where it was")
        self.assertEqual(list((render.ROOT / "jobs").iterdir()), [])

    def test_odd_names(self):
        for name in ("-rf ~.blend", "it's \"a\" file.blend", "../../up.blend", "ünï.blend", "....blend"):
            j = self.add(name)
            self.assertEqual(Path(j["folder"]).parent, render.ROOT / "jobs", name)
            self.assertFalse(j["file"].startswith("-"))
        self.assertEqual(render.job(1)["name"], "-rf ~")


class Client(unittest.TestCase):
    def test_login_check_is_noticed(self):
        self.assertEqual(client.approval("# To authenticate, visit: https://login.tailscale.com/a/x1\n"), "https://login.tailscale.com/a/x1")
        self.assertIsNone(client.approval("Connection timed out"))
        p = [sys.executable, "-c", "import sys, time; print('visit: https://login.tailscale.com/a/x1', file=sys.stderr, flush=True); time.sleep(30)"]
        with self.assertRaises(SystemExit) as e:
            client.call(p)
        self.assertEqual(e.exception.code, 4)

    def test_odd_arguments_arrive_unchanged(self):
        import shlex
        name = "it's \"a\" $HOME; -x"
        self.assertEqual(shlex.split(client.remote("add", "--name", name))[-1], name)


if __name__ == "__main__":
    unittest.main()
