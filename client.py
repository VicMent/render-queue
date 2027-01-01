#!/usr/bin/env python3
"""The render queue, from another computer: sends each command to render.py on the server over ssh.

Set RENDER_SERVER first, such as user@server.

  python client.py add scene.blend --by me      upload and queue it (--still N, --frames A-B, --anyway)
  python client.py list | show ID | wait ID | cancel ID | retry ID | pause | resume
  python client.py fetch ID FOLDER                  copy the result here; nothing is ever replaced
Add --json for JSON. Exit code 4: the user must first confirm the Tailscale login at the printed address.
"""
import os, re, shlex, subprocess, sys, tarfile, tempfile, threading
from pathlib import Path

SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", os.environ.get("RENDER_SERVER", "")]


def approval(line):
    m = re.search(r"https://login\.tailscale\.com/\S+", line)
    return m and m[0]


def remote(*args):
    return "python3 render-queue/render.py " + shlex.join(args)


def call(command, stdin=subprocess.DEVNULL, read=None):
    """Runs it and returns its exit code. `read` gets its output; otherwise that is shown."""
    p = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE if read else None, stderr=subprocess.PIPE)
    url = []

    def errors():
        # Without this, ssh waits silently until someone confirms.
        for line in p.stderr:
            line = line.decode(errors="replace")
            if found := approval(line):
                url.append(found)
                p.kill()
            elif not line.startswith("#"):
                sys.stderr.write(line)

    t = threading.Thread(target=errors)
    t.start()
    try:
        if read:
            read(p.stdout)
    finally:
        code = p.wait()
        t.join()
        if url:
            print(f"Tailscale wants the user to confirm the login. Ask the user to open {url[0]} and then try again.", file=sys.stderr)
            sys.exit(4)
    return code


def fetch(id, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".render-", dir=folder) as temp:
        def unpack(stream):
            try:
                with tarfile.open(fileobj=stream, mode="r|") as t:
                    t.extractall(temp, filter="data")
            except tarfile.ReadError:
                pass  # the server said why

        code = call([*SSH, remote("send", id)], read=unpack)
        got = list(Path(temp).iterdir())
        if code or len(got) != 1:
            return code or 1
        target = folder / got[0].name
        if target.exists():
            sys.exit(f"{target} already exists. Choose another folder.")
        os.rename(got[0], target)
    print(target)
    return 0


def main(args):
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if not SSH[-1]:
        sys.exit("Set RENDER_SERVER to the server first, such as user@server")
    if args[0] == "fetch":
        if len(args) != 3:
            sys.exit("Use: fetch ID FOLDER")
        return fetch(*args[1:])
    if args[0] == "add" and "-h" not in args and "--help" not in args:
        # The file comes first; the server's command checks everything else.
        if len(args) < 2 or not Path(args[1]).is_file():
            sys.exit("Use: add FILE [--still N | --frames A-B] [--by NAME] [--anyway]. The file must exist.")
        file = Path(args[1])
        with open(file, "rb") as f:
            return call([*SSH, remote("add", "-", f"--name={file.name}", f"--size={file.stat().st_size}", *args[2:])], stdin=f)
    return call([*SSH, remote(*args)])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
