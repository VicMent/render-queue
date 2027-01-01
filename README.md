# Render queue

A crash-safe job queue that renders Blender files on a Linux server, one at a time. Send a `.blend` file from any computer, and get a video or pictures back.

Plain Python: one script, the standard library, and folders on disk. No database and no message broker.

```
$ python client.py add chair.blend --frames 1-250 --by me
   7  queued             -  chair  by me
$ python client.py list
Queue: rendering
   7  rendering     84/250  chair  by me  about 40 min left
   8  queued             -  logo  by me
$ python client.py fetch 7 results
```

## What makes it reliable

- **A render goes on after a crash or reboot.** Finished frames are kept. Empty frames and the newest one are made again, because those can be broken.
- **Changes are atomic.** Each job is a folder with a `job.json`, written to a temporary file, flushed and renamed. A file lock keeps the worker and the commands from overwriting each other.
- **A bad job can't block the queue.** Three starts in a row without a new frame make it fail, with Blender's last error.
- **Problems show up early.** Missing textures or a file from a newer Blender fail at once, instead of after hours.
- **Uploads are checked.** A file that was cut off is never queued.
- **Other work can go first.** The queue can watch another service on the same GPU, stop for it and continue afterwards.
- **Scripts inside `.blend` files are blocked.**

## How it fits together

```
client.py --ssh--> render.py <--> jobs/ <-- worker (systemd) --> Blender --> ffmpeg
                                    ^
drop folder ------------------------+
```

| File | What |
|---|---|
| `render.py` | The command and the worker |
| `job_setup.py` | Runs inside Blender: checks the file, sets the GPU, frames and output |
| `client.py` | Sends commands from another computer over SSH |
| `setup.sh` | Installs Blender and the service, without sudo |
| `deploy.sh` | Copies everything to the server, tests it there and restarts it |

## Install

The server needs Linux with systemd, Python 3.12 or newer, ffmpeg and an NVIDIA RTX card (Cycles renders with OptiX).

```
./deploy.sh user@server
export RENDER_SERVER=user@server
python client.py list
```

Settings are environment variables, described at the top of `render.py`. Put them in `~/.config/render-queue.env` on the server.

## Commands

| Command | Does |
|---|---|
| `add FILE [--still N \| --frames A-B] [--by NAME] [--anyway]` | Uploads and queues a file |
| `list`, `show ID` | The queue, or one job with the end of its log |
| `wait ID` | Returns when it ends. Exit code 0 only when it succeeded |
| `cancel ID`, `retry ID` | Stops a job, or goes on from the finished frames |
| `pause`, `resume` | Stops or continues the whole queue |
| `fetch ID FOLDER` | Copies the result here, and never replaces a file |

Add `--json` to any command except `fetch` for JSON.

## Tests

```
python3 -m unittest test_render -v
```

They run on Linux with a pretend Blender that can crash, hang and skip frames, so no GPU is needed. They also run on every push.
