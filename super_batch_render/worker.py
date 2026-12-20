# SPDX-License-Identifier: GPL-3.0-or-later
# Background render worker, run as:
#   blender -b snapshot.blend --python worker.py -- manifest.json status.json [part parts pause_file]
# With `part parts`, this worker is one of `parts` Blenders (one per GPU). They share the frames
# dynamically: each one claims the next free frame (an exclusive file in the manifest's "claims"
# folder), so a faster GPU simply renders more frames. Frames of a Blender that crashed are taken
# again by the others, and the launcher relaunches it.
# Standalone on purpose (bpy + stdlib only): the main process compiles every
# override into plain (root, rna_path, value) operations, this script only applies them.
# Architecture (manifest + status file + pause signal) adapted from RenderCue by Usama Bin Shahid.

import bpy
import json
import os
import re
import sys
import time
import traceback

ARGS = sys.argv[sys.argv.index("--") + 1:]
MANIFEST_PATH, STATUS_PATH = ARGS[:2]
PART, PARTS = (int(ARGS[2]), int(ARGS[3])) if len(ARGS) > 3 else (0, 1)
PAUSE_PATH = ARGS[4] if len(ARGS) > 4 else STATUS_PATH + ".pause"
RNA_PATH = re.compile(r'^(?:(.*)\.)?([A-Za-z_]\w*)(?:\[(\d+)\])?$')

with open(MANIFEST_PATH, encoding="utf-8") as f:
    MANIFEST = json.load(f)

state = {
    "current": -1,
    "message": "Starting",
    "finished": False,
    "jobs": [{"state": "PENDING", "done": 0, "total": j["total"], "error": "", "start": 0.0, "end": 0.0}
             for j in MANIFEST["jobs"]],
}
if os.path.exists(STATUS_PATH):  # relaunched after a crash (the launcher deletes it before a run): keep the progress
    with open(STATUS_PATH, encoding="utf-8") as f:
        state["jobs"] = json.load(f)["jobs"]


def write_status():
    tmp = STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATUS_PATH)


def log(msg):
    print(f"[Super Batch Render] {msg}", flush=True)


def set_path(scene, root, path, value, undo):
    """Set one RNA property and remember its old value in `undo`."""
    base = bpy.data if root == "data" else scene
    owner_path, attr, index = RNA_PATH.match(path).groups()
    owner = base.path_resolve(owner_path) if owner_path else base
    if isinstance(value, dict):  # ID reference by name
        value = getattr(bpy.data, value["id"])[value["name"]]
    if index is None:
        undo.append((owner, attr, None, getattr(owner, attr)))
        setattr(owner, attr, value)
    else:
        array = getattr(owner, attr)
        undo.append((owner, attr, int(index), array[int(index)]))
        array[int(index)] = value


def restore(undo):
    """Put back every value a job changed, so the next job starts from the file state."""
    for owner, attr, index, old in reversed(undo):
        try:
            if index is None:
                setattr(owner, attr, old)
            else:
                getattr(owner, attr)[index] = old
        except Exception:
            pass


def on_render_pre(*_args):
    if os.path.exists(PAUSE_PATH):
        state["message"] = "Paused"
        write_status()
        while os.path.exists(PAUSE_PATH):
            time.sleep(1)


def on_render_post(scene, *_args):
    job = state["jobs"][state["current"]]
    job["done"] += 1
    state["message"] = f"{MANIFEST['jobs'][state['current']]['name']} - frame {scene.frame_current}"
    write_status()


def frame_filepath(template, frame):
    # write_still does not expand '#', so do it the way Blender does for animations
    return re.sub(r"#+", lambda m: str(frame).zfill(len(m.group(0))), template)


MAX_TRIES = 3  # a frame that crashes Blender every time is given up after this many workers died on it


def alive(pid):
    if os.name == "nt":  # os.kill(pid, 0) would terminate the process on Windows
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def claim(index, frame):
    """Claim file path if this worker takes the frame, else None. Per-GPU workers share frames through
    claim files holding the PID of the Blender rendering the frame, then "done". A frame whose Blender
    died is taken again through the next claim file (`<job>_<frame>.<try>`)."""
    if PARTS == 1:
        return ""
    base = os.path.join(MANIFEST["claims"], f"{index}_{frame}")
    for attempt in range(MAX_TRIES):
        path = f"{base}.{attempt}"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            with open(path, encoding="utf-8") as f:
                owner = f.read()
            # empty: the owner is between creating and writing it
            if owner == "done" or not owner or alive(int(owner)):
                return None
            continue
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        if attempt:
            log(f"Frame {frame}: re-rendered, the Blender that had it crashed")
        return path
    return None


def frame_done(path):
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write("done")


def run_job(index, job):
    scene = bpy.data.scenes.get(job["scene"])
    if scene is None:
        raise RuntimeError(f"Scene '{job['scene']}' not found")
    undo = []
    try:
        for root, path, value in job["ops"]:
            try:
                set_path(scene, root, path, value, undo)
            except Exception as e:
                log(f"WARNING override '{path}' = {value!r} skipped: {e}")
        os.makedirs(os.path.dirname(job["filepath"]), exist_ok=True)
        movie = getattr(scene.render, "is_movie_format", False)
        if job["mode"] == "ANIM" and (PARTS == 1 or movie):
            if PART:
                return  # one movie file cannot be shared: the first Blender renders it alone
            set_path(scene, "scene", "render.filepath", job["filepath"], undo)
            bpy.ops.render.render(animation=True, scene=scene.name)
        else:
            set_path(scene, "scene", "render.filepath", job["filepath"], undo)
            took = True
            while took:  # passes again until nothing is left: picks up frames of a Blender that crashed meanwhile
                took = False
                for frame in job["frames"]:
                    path = claim(index, frame)
                    if path is None:
                        continue
                    took = PARTS > 1
                    scene.render.filepath = job["filepath"]
                    # write_still ignores Overwrite off, an animation render does not: match it
                    if not scene.render.use_overwrite and os.path.exists(scene.render.frame_path(frame=frame)):
                        state["jobs"][index]["done"] += 1
                    else:
                        scene.frame_set(frame)
                        scene.render.filepath = frame_filepath(job["filepath"], frame)
                        bpy.ops.render.render(write_still=True, scene=scene.name)
                    frame_done(path)
    finally:
        restore(undo)


def use_own_gpu():
    """Per-GPU worker: enable the one GPU this process sees. The preferences on disk can be older than
    the session that started the render (devices ticked but not saved), which silently meant CPU rendering."""
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.compute_device_type = MANIFEST["compute"]
    for device in prefs.get_devices_for_type(MANIFEST["compute"]):
        device.use = device.type != 'CPU'
        log(f"Device {device.name}: {'on' if device.use else 'off'}")


def main():
    if PARTS > 1 and MANIFEST.get("compute"):
        use_own_gpu()
    bpy.app.handlers.render_pre.append(on_render_pre)
    bpy.app.handlers.render_post.append(on_render_post)
    for i, job in enumerate(MANIFEST["jobs"]):
        js = state["jobs"][i]
        if js["state"] in {"COMPLETED", "FAILED"}:
            continue  # done before this worker was relaunched
        state["current"] = i
        state["message"] = f"Starting {job['name']}"
        js["state"] = "RENDERING"
        js["start"] = js["start"] or time.time()
        write_status()
        log(f"Job {i + 1}/{len(MANIFEST['jobs'])}: {job['name']} -> {job['filepath']}")
        try:
            run_job(i, job)
            js["state"] = "COMPLETED"
        except Exception as e:
            js["state"] = "FAILED"
            js["error"] = str(e)
            log(traceback.format_exc())
        js["end"] = time.time()
        write_status()
    state["finished"] = True
    state["message"] = "All jobs done"
    write_status()


main()
