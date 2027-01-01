"""Runs inside Blender before a render: checks the file, sets GPU, frames and output. Called by render.py."""
import bpy, json, os, sys

folder = sys.argv[sys.argv.index("--") + 1]
with open(os.path.join(folder, "job.json"), encoding="utf-8") as f:
    job = json.load(f)
s = bpy.context.scene
r = s.render


def finish(**info):
    temp = os.path.join(folder, "info.json.tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(info, f)
    os.replace(temp, os.path.join(folder, "info.json"))


def refuse(why):
    finish(problem=why)
    sys.stdout.flush()
    os._exit(7)


def missing():
    """External files this scene needs and that aren't here."""
    images = [i for i in bpy.data.images if i.users and i.source in ("FILE", "SEQUENCE", "MOVIE", "TILED") and not i.packed_file and not i.packed_files]
    for d in [*images, *bpy.data.libraries, *bpy.data.volumes, *bpy.data.cache_files]:
        if not d.filepath or getattr(d, "packed_file", None):
            continue
        path = bpy.path.abspath(d.filepath, library=d.library).replace("\\", "/")
        if not os.path.exists(path.replace("<UDIM>", "1001")):
            yield path.rsplit("/", 1)[-1]


if not bpy.data.filepath:
    refuse("Blender can't open this file")
if bpy.data.version[:2] > bpy.app.version[:2]:
    refuse(f"Saved with Blender {bpy.data.version[0]}.{bpy.data.version[1]}, but the server has {bpy.app.version_string}")
gone = sorted(set(missing()))
if gone and not job["anyway"]:
    refuse(f"Not packed in the file: {', '.join(gone[:5])}{f' and {len(gone) - 5} more' if len(gone) > 5 else ''}")

if job["still"] is not None:
    s.frame_start = s.frame_end = s.frame_current if job["still"] == "current" else job["still"]
elif job["frames"]:
    s.frame_start, s.frame_end = job["frames"]

if r.engine == "CYCLES":
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.compute_device_type = "OPTIX"
    prefs.get_devices()
    for d in prefs.devices:
        d.use = d.type == "OPTIX"
    if not any(d.use for d in prefs.devices):
        refuse("Blender can't find the server's GPU")
    s.cycles.device = "GPU"
    s.cycles.denoising_use_gpu = True  # on the processor this took 30 times as long as the frame, at 95 degrees

# A video file can't be resumed, so those become pictures first.
video = r.is_movie_format
if video:
    r.image_settings.file_format = "PNG"
    r.image_settings.color_mode = "RGB"
r.use_file_extension = True
r.use_overwrite = False
# A placeholder left by a crash would count as a finished frame.
r.use_placeholder = False
r.filepath = os.path.join(folder, "frames", "####")
frames = range(s.frame_start, s.frame_end + 1, s.frame_step)
if not frames:
    refuse("The frame range is empty")
finish(problem=None, video=video, fps=f"{r.fps}/{r.fps_base:g}" if r.fps_base == 1 else f"{r.fps / r.fps_base:.6f}",
       frames=[os.path.basename(r.frame_path(frame=n)) for n in frames])
