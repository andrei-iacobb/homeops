#!/usr/bin/env python3
"""Keep English 5.1 + stereo audio and one English subtitle, drop the rest, make 5.1 the default.

  mediaclean.py PATH...            show what would change (nothing is written)
  mediaclean.py --apply --since 72 /tv /movies    only files that arrived in the last 72 hours
  mediaclean.py --apply PATH...    do it (the original is replaced once the new file checks out)

Rules
  * Non-English audio is removed. Files without a confirmed English main track are left alone.
  * Untagged ("und") tracks are kept, since their language can't be proven.
  * 7.1 is removed when an English 5.1 exists, otherwise converted to Dolby Digital Plus 5.1.
  * Dolby 5.1 is the default, then other 5.1 (DTS/FLAC/AAC), then stereo.
  * DTS etc. 5.1 is kept. --dolby-only removes it, converting it if there is no Dolby 5.1.
  * English commentary / audio description is kept, but is never the default.
  * One English subtitle is kept: a full one over a forced-only one, then plain over SDH, then
    text over image. Subtitles in other languages are removed. If the file has no English
    subtitle, untagged ones are kept. --keep-subs leaves subtitles alone.
  * WebVTT inside MKV, which ffmpeg and Plex can't read, is rebuilt as SRT with the same timing.
  * Files whose audio is skipped (no English) keep every subtitle too.
  * Video, chapters and attachments are copied untouched.
Needs ffmpeg and ffprobe (override with $FFMPEG / $FFPROBE).
"""
import argparse, json, os, re, shutil, signal, socket, subprocess, sys, tempfile, time
from pathlib import Path

FFMPEG, FFPROBE = os.getenv("FFMPEG", "ffmpeg"), os.getenv("FFPROBE", "ffprobe")
EXTS = {".mkv", ".mp4", ".m4v"}
DOLBY = {"ac3", "eac3", "truehd"}
FORCED = re.compile(r"forced|foreign|signs|songs", re.I)
SDH = re.compile(r"\bsdh\b|\bcc\b|\bhi\b|hearing", re.I)
EXTRA = re.compile(r"comment|descri(ption|ptive|bed)|\bAD\b|isolated|score only", re.I)


def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-show_chapters",
                        "-of", "json", str(path)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("ffprobe: " + r.stderr.strip()[-200:])
    return json.loads(r.stdout)


def streams(info, kind):
    return [s for s in info["streams"] if s["codec_type"] == kind]


def lang(s):
    v = s.get("tags", {}).get("language", "und").lower()
    if v in ("eng", "en") or v.startswith("en-"):
        return "eng"
    return "und" if v in ("und", "", "unk", "mis", "zxx") else v


def is_extra(s):
    d = s.get("disposition", {})
    return bool(d.get("comment") or d.get("visual_impaired") or d.get("descriptions")
                or EXTRA.search(s.get("tags", {}).get("title", "")))


def describe(s):
    title = s.get("tags", {}).get("title", "")
    return f"{lang(s)} {s['codec_name']} {s.get('channels', 0)}ch" + (f" '{title}'" if title else "")


def unreadable(s):
    return s.get("codec_name", "unknown") in ("unknown", "none")


def rebuild_srt(src, s, out):
    """Write a text subtitle ffmpeg has no codec for as SRT, from its raw packets."""
    sel = str(s["index"])
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", sel, "-show_entries",
                        "packet=pts_time,duration_time,size", "-of", "json", str(src)],
                       capture_output=True, text=True, check=True)
    raw = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", str(src), "-map", f"0:{sel}", "-c", "copy",
                          "-copy_unknown", "-f", "data", "-"], capture_output=True, check=True).stdout
    packets = json.loads(r.stdout)["packets"]
    if not packets or sum(int(p["size"]) for p in packets) != len(raw):
        raise RuntimeError("unreadable subtitle could not be rebuilt")

    def stamp(t):
        ms = round(float(t) * 1000)
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    pos, cues = 0, []
    for p in packets:
        text = raw[pos:pos + int(p["size"])].decode("utf-8").strip("\0\r\n ")   # not text -> ValueError
        pos += int(p["size"])
        text = re.sub(r"\n\s*\n", "\n", re.sub(r"</?(c|v|lang|ruby|rt)\b[^>]*>", "", text))
        if text:
            start = float(p["pts_time"])
            cues.append(f"{len(cues) + 1}\n{stamp(start)} --> {stamp(start + float(p['duration_time']))}\n{text}\n")
    Path(out).write_text("\n".join(cues), encoding="utf-8")


def frames(s):
    t = s.get("tags", {})
    try:
        return int(t.get("NUMBER_OF_FRAMES") or t.get("NUMBER_OF_FRAMES-eng") or 0)
    except ValueError:
        return 0


def describe_sub(s):
    title = s.get("tags", {}).get("title", "")
    return f"{lang(s)} {'webvtt -> srt' if unreadable(s) else s['codec_name']}" + (f" '{title}'" if title else "")


def plan_subs(info):
    """Return the subtitle streams to keep, in file order."""
    subs = streams(info, "subtitle")
    eng = [s for s in subs if lang(s) == "eng"]
    if not eng:
        return [s for s in subs if lang(s) == "und"]

    def rank(s):
        d, title = s.get("disposition", {}), s.get("tags", {}).get("title", "")
        peers = max(frames(x) for x in eng if x.get("codec_name") == s.get("codec_name"))
        partial = bool(d.get("forced") or FORCED.search(title) or frames(s) < peers * 0.3)
        image = s.get("codec_name") in ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle")
        sdh = bool(d.get("hearing_impaired") or SDH.search(title))
        return bool(EXTRA.search(title) or d.get("comment")), partial, sdh, image, s["index"]
    return [min(eng, key=rank)]


def plan(info, dolby_only=False):
    """Return (tracks, reason). tracks = [(stream, convert)], default first; None = leave alone."""
    audio = streams(info, "audio")
    main = [s for s in audio if lang(s) == "eng" and not is_extra(s)]
    if not main:
        return None, "no confirmed English main track"
    if any(not s.get("channels") for s in audio):
        return None, "unreadable audio track"

    five = [s for s in main if s["channels"] in (5, 6)]
    seven = [s for s in main if s["channels"] > 6]
    small = [s for s in main if s["channels"] < 5]
    dolby = [s for s in five if s["codec_name"] in DOLBY]
    other = [s for s in five if s["codec_name"] not in DOLBY]

    if dolby_only:
        surround = [(s, False) for s in dolby] or [(s, True) for s in (seven + other)[:1]]
    else:
        surround = [(s, False) for s in dolby + other] or [(s, True) for s in seven[:1]]
    rest = [(s, False) for s in audio
            if s in small or lang(s) == "und" or (lang(s) == "eng" and is_extra(s))]
    tracks = surround + rest if surround else sorted(rest, key=lambda t: t[0] not in small)

    same = [s["index"] for s, _ in tracks] == [s["index"] for s in audio]
    flags = [bool(s["disposition"].get("default")) for s, _ in tracks]
    flags_ok = len(tracks) == 1 or flags == [True] + [False] * (len(tracks) - 1)
    if same and flags_ok and not any(c for _, c in tracks):
        return None, "already clean"
    return tracks, ""


def covers(info):
    return [s for s in streams(info, "video") if s.get("disposition", {}).get("attached_pic")]


def command(src, dst, tracks, info, tmpdir, subs):
    mkv = Path(src).suffix.lower() == ".mkv"
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src)]
    broken = [s for s in subs if unreadable(s)]
    for i, s in enumerate(broken):
        rebuild_srt(src, s, Path(tmpdir) / f"sub{i}.srt")
        cmd += ["-i", str(Path(tmpdir) / f"sub{i}.srt")]
    # ffmpeg turns MKV cover art into a video track when copying, so re-attach it instead.
    pics = covers(info) if mkv else []
    for s in streams(info, "video"):
        if s not in pics:
            cmd += ["-map", f"0:{s['index']}"]
    for s, _ in tracks:
        cmd += ["-map", f"0:{s['index']}"]
    for s in subs:
        cmd += ["-map", f"{broken.index(s) + 1}:0" if s in broken else f"0:{s['index']}"]
    cmd += ["-map", "0:t?", "-map_metadata", "0", "-map_chapters", "0",
            "-c", "copy", "-strict", "unofficial", "-max_muxing_queue_size", "4096"]
    for i, (_, convert) in enumerate(tracks):
        cmd += [f"-disposition:a:{i}", "-default" if i else "+default"]
        if convert:
            cmd += [f"-c:a:{i}", "eac3", f"-b:a:{i}", "640k",
                    f"-filter:a:{i}", "aformat=channel_layouts=5.1(side)",
                    f"-metadata:s:a:{i}", "title=English DD+ 5.1"]
            for tag in ("BPS", "NUMBER_OF_BYTES", "NUMBER_OF_FRAMES"):
                cmd += [f"-metadata:s:a:{i}", f"{tag}=", f"-metadata:s:a:{i}", f"{tag}-eng="]
    for i, s in enumerate(subs):
        if s in broken:
            on = "+".join(k for k, v in s.get("disposition", {}).items() if v) or "0"
            cmd += [f"-metadata:s:s:{i}", "language=" + s.get("tags", {}).get("language", "und"),
                    f"-metadata:s:s:{i}", "title=" + s.get("tags", {}).get("title", ""), f"-disposition:s:{i}", on]
    first = len(streams(info, "attachment"))
    for i, s in enumerate(pics):
        png = s["codec_name"] == "png"
        pic = Path(tmpdir) / f"cover{i}.{'png' if png else 'jpg'}"
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", f"0:{s['index']}",
                        "-c", "copy", "-frames:v", "1", "-f", "image2", "-update", "1", str(pic)],
                       check=True, capture_output=True)
        tags = s.get("tags", {})
        cmd += ["-attach", str(pic),
                f"-metadata:s:t:{first + i}", "mimetype=" + ("image/png" if png else "image/jpeg"),
                f"-metadata:s:t:{first + i}", "filename=" + tags.get("filename", pic.name)]
    if mkv:
        cmd += ["-default_mode", "passthrough"]   # don't let ffmpeg invent subtitle defaults
    return cmd + [str(dst)]


def length(info, tracks, subs):
    """How long the new file should be: a removed track may have outlasted everything that is kept."""
    keep = streams(info, "video") + [s for s, _ in tracks] + subs
    keep = [s for s in keep if s not in covers(info)]
    tags = [s.get("tags", {}).get("DURATION") or s.get("tags", {}).get("DURATION-eng") for s in keep]
    if not all(tags):
        return float(info["format"]["duration"])
    return max(sum(float(x) * m for x, m in zip(t.split(":"), (3600, 60, 1))) for t in tags)


def verify(old, new, tracks, subs):
    def shape(found):
        # A subtitle's size is only reported when one appears early in the file, so it can't be compared.
        size = [(None, None) if s["codec_type"] == "subtitle" else (s.get("width"), s.get("height")) for s in found]
        return [("subrip" if s["codec_type"] == "subtitle" and unreadable(s) else s.get("codec_name"), wh, lang(s),
                 {k for k, v in s.get("disposition", {}).items() if v},
                 {d.get("side_data_type") for d in s.get("side_data_list", [])
                  if "DOVI" in d.get("side_data_type", "")}) for s, wh in zip(found, size)]
    for kind, want in (("video", streams(old, "video")), ("subtitle", subs),
                       ("attachment", streams(old, "attachment"))):
        if shape(want) != shape(streams(new, kind)):
            return f"{kind} streams differ"
    want = [("eac3", 6) if c else (s["codec_name"], s["channels"]) for s, c in tracks]
    got = streams(new, "audio")
    if [(s["codec_name"], s["channels"]) for s in got] != want:
        return "audio streams differ"
    if [bool(s["disposition"]["default"]) for s in got] != [True] + [False] * (len(got) - 1):
        return "default audio flag not set"
    if len(old.get("chapters", [])) != len(new.get("chapters", [])):
        return "chapters differ"
    if abs(length(old, tracks, subs) - float(new["format"]["duration"])) > 2:
        return "duration differs"
    return ""


def clean(path, tracks, info, subs):
    before = path.stat()
    if shutil.disk_usage(path.parent).free < before.st_size * 1.1:
        raise RuntimeError("not enough free space for a temporary copy")
    tmp = path.with_name(f".mediaclean-{socket.gethostname()}-{os.getpid()}{path.suffix}")
    try:
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(command(path, tmp, tracks, info, d, subs), capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("ffmpeg: " + r.stderr.strip()[-300:])
        problem = verify(info, probe(tmp), tracks, subs)
        if problem:
            raise RuntimeError("check failed, original kept: " + problem)
        now = path.stat()
        if (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise RuntimeError("file changed while working, original kept")
        for fix in (lambda: os.chmod(tmp, before.st_mode & 0o7777),
                    lambda: os.chown(tmp, before.st_uid, before.st_gid)):
            try:
                fix()
            except OSError:
                pass   # NFS/SMB may refuse
        size = tmp.stat().st_size
        os.replace(tmp, path)
        return before.st_size - size
    finally:
        tmp.unlink(missing_ok=True)


def recent(f, hours):
    """Changed within `hours`, but not in the last 5 minutes (it may still be being copied)."""
    st = f.stat()
    age = time.time() - max(st.st_ctime, st.st_mtime)
    return 300 <= age <= hours * 3600


def drop_leftovers(paths):
    """Remove our own temporary files that nothing has written to for 6 hours (a killed run can't tidy up)."""
    for p in map(Path, paths):
        for f in p.rglob(".mediaclean-*") if p.is_dir() else []:
            try:
                if f.is_file() and time.time() - f.stat().st_mtime > 6 * 3600:
                    f.unlink()
                    print(f"TIDY  {f}")
            except OSError as e:
                print(f"      could not remove {f}: {e}")


def find(paths):
    for p in map(Path, paths):
        if not p.exists():
            sys.exit(f"no such path: {p}")
        for f in [p] if p.is_file() else sorted(p.rglob("*")):
            if f.is_file() and f.suffix.lower() in EXTS and not f.name.startswith("."):
                yield f


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--apply", action="store_true", help="actually change files")
    ap.add_argument("--since", type=float, metavar="HOURS", help="only files added or changed in the last HOURS")
    ap.add_argument("--keep-subs", action="store_true", help="leave subtitles alone")
    ap.add_argument("--dolby-only", action="store_true", help="also remove/convert DTS and other non-Dolby 5.1")
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # so temporary files get removed
    if a.apply:
        drop_leftovers(a.paths)
    n = dict(changed=0, clean=0, skipped=0, failed=0)
    saved = 0
    for f in find(a.paths):
        try:
            if a.since and not recent(f, a.since):
                continue
            info = probe(f)
            tracks, why = plan(info, a.dolby_only)
            all_subs = streams(info, "subtitle")
            subs = all_subs if a.keep_subs else plan_subs(info)
            if why == "already clean" and (len(subs) < len(all_subs) or any(map(unreadable, subs))):
                tracks = [(s, False) for s in streams(info, "audio")]   # only subtitles change
            if tracks is None:
                n["clean" if why == "already clean" else "skipped"] += 1
                if why != "already clean":
                    print(f"SKIP  {f}\n      {why}")
                continue
            kept = {s["index"] for s, _ in tracks}
            print(f"{'CLEAN' if a.apply else 'WOULD'} {f}")
            for i, (s, c) in enumerate(tracks):
                print(f"      keep   {describe(s)}{' -> eac3 5.1' if c else ''}{' [default]' if not i else ''}")
            for s in streams(info, "audio"):
                if s["index"] not in kept:
                    print(f"      remove {describe(s)}")
            if len(subs) < len(all_subs) or any(map(unreadable, subs)):
                keep = ", ".join(describe_sub(s) for s in subs) or "none"
                print(f"      subs   {len(all_subs)} -> {len(subs)}: {keep}")
            if a.apply:
                saved += clean(f, tracks, info, subs)
            n["changed"] += 1
        except (RuntimeError, OSError, KeyError, ValueError, subprocess.SubprocessError) as e:
            n["failed"] += 1
            print(f"FAIL  {f}\n      {e}")
        sys.stdout.flush()
    print(f"\n{'changed' if a.apply else 'would change'} {n['changed']}, already clean {n['clean']}, "
          f"skipped {n['skipped']}, failed {n['failed']}" + (f", saved {saved/1e9:.1f} GB" if a.apply else ""))
    return 1 if n["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
