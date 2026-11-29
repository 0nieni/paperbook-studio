"""Assemble silent picture-book shots and resume work with the selected video service."""
from contextlib import ExitStack
import hashlib
import json
import math
import re
import time
import uuid

from PIL import Image

import cinema
import artwork as art
import providers as api

MODELS = {"heygen": api.HEYGEN, "minimax": api.VIDEO}
LABELS = {"heygen": "HeyGen", "minimax": "MiniMax H3"}
MODEL_LIMITS = {"heygen": (5, 30), "minimax": (4, 15)}
LEGACY_ASPECT_REJECTION = "H3 补全结果的原始画幅不是 16:9，可以重新生成本幕。"


def directory_record(root, service, key):
    prefix = "heygen" if service == "heygen" else "h3"
    return root / "cache" / (prefix + "-" + key + ".json")


def estimate_seconds(script, languages):
    lengths = []
    for lang in languages:
        lines = [line[lang] for line in script["lines"]]
        if lang == "zh":
            spoken = sum(len(re.sub(r"[^\w]", "", line)) for line in lines) / 3.5
        else:
            spoken = sum(len(line.split()) for line in lines) / 2.2
        lengths.append(spoken + .22 * len(lines))
    return math.ceil(max(lengths))


def pin_duration(scene, languages):
    if scene.get("planned_video_seconds"):
        return False
    if all(lang in scene.get("audio",{}) for lang in languages):
        seconds = math.ceil(max(track["duration"] for track in scene["audio"].values()))
    else:
        seconds = estimate_seconds(scene.get("script") or scene["cue_plan"],languages)
    scene["planned_video_seconds"] = seconds
    return True


def reference_mode(root, scene, service):
    if service != "minimax":
        return False
    if scene.get("task",{}).get("state") in {"pending","submitting"}:
        return scene["task"].get("mode") == "reference"
    if scene.get("video_fill"):
        return True
    with Image.open(root/"assets"/scene["frame"]) as picture:
        return picture.width * 9 != picture.height * 16 or art.has_canvas_padding(picture)


def frame_recipe(scene, service, reference=False):
    low, high = MODEL_LIMITS[service]
    measured = scene.get("planned_video_seconds") or max(track["duration"] for track in scene["audio"].values())
    seconds = min(high, max(low, math.ceil(measured)))
    prompt = scene["script"]["video_prompt"]
    if reference:
        action = re.sub(r"(?i)<Picture 1>|<Image 1>", "参考图1", prompt)
        action = "\n".join(line for line in action.splitlines() if not line.strip().startswith("For the target video, at 0.00"))
        identity = "参考图2仅提供角色外观。" if scene.get("video_character_ref") else ""
        prompt = ("参考图1提供本幕的插画构图、角色动作起点、道具与水彩画风。"
                  f"{identity}从第一帧起呈现完整的 16:9 插画。延展周边原有笔触、颜色和场景，覆盖制作时添加的纯色边带。"
                  "按原有姿态和比例补齐被画框截断的角色部位，保留原画有意留白及出版和授权标记。"
                  "整段保持角色、道具与构图一致，只表现当前一幕。"
                  f"\n本幕补全要求：{scene.get('video_fill') or '只补全画布边缘已有场景。'}"
                  f"\n本幕动作：{action}")
    prompt += f"\nSingle continuous shot, {seconds} seconds. Hold the final composition. Silent; no new lettering, captions or speech balloons."
    return seconds, prompt


def render_recipe(scene, service, reference=False):
    seconds, prompt = frame_recipe(scene, service, reference)
    revision = [scene["animation_revision"]] if scene.get("animation_revision") else []
    if reference:
        revision.extend(("reference-16:9", scene.get("video_character_ref")))
    if scene.get("reference_image"):
        revision.append({"reference_image":scene["reference_image"]})
    key = api.digest(MODELS[service], scene["frame"], prompt, seconds, *revision)
    return key, seconds, prompt


def normalized_film(root, source, key, *, fill_wide=False):
    target = root / "assets" / ("film-" + key + ".mp4")
    if not target.is_file():
        with source.open("rb") as src:
            if src.read(12)[4:8] != b"ftyp":
                raise ValueError("请选择 HeyGen 导出的 MP4 视频。")
        probe = api.run_binary(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-select_streams", "v:0",
                                "-show_entries", "stream=duration", "-of", "json", str(source)],
                               capture_output=True, timeout=30)
        try:
            stream = json.loads(probe.stdout)["streams"][0] if not probe.returncode else {}
            seconds = float(stream.get("duration",0))
        except (ValueError, KeyError, IndexError):
            seconds = 0
        if not math.isfinite(seconds) or not 0 < seconds <= 32:
            raise ValueError("请导入一个可播放的单幕 MP4。最长生成时长为 30 秒，允许编码时的尾帧余量。")
        geometry = ("scale=1280:720:force_original_aspect_ratio=increase:force_divisible_by=2,crop=1280:720"
                    if fill_wide else
                    "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1280:720:(ow-iw)/2:(oh-ih)/2")
        temporary = target.with_name(target.stem + "." + uuid.uuid4().hex + ".mp4")
        try:
            run = api.run_binary(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-protocol_whitelist", "file",
                   "-f", "mov", "-i", str(source), "-map", "0:v:0", "-an", "-t", "32", "-vf",
                   geometry + ",setsar=1,fps=24",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temporary)], capture_output=True, timeout=180)
            if run.returncode or not temporary.is_file() or temporary.stat().st_size < 1000:
                raise ValueError("视频转码失败。请检查下载的 MP4 能否播放，再导入这一幕。")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return target


def extract_video_frame(root, target, key):
    name = f"video-frame-{key}.png"
    path = root/"assets"/name
    if not path.is_file():
        out = api.run_binary(["ffmpeg","-nostdin","-v","error","-i",str(target),"-frames:v","1",
                              "-f","image2pipe","-vcodec","png","pipe:1"],capture_output=True,check=True,timeout=30)
        if not out.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("未能从补全视频提取暂停画面。")
        api.atomic(path,out.stdout)
    return name


def character_reference(root, scene):
    ref = scene.get("video_character_ref")
    if not ref:
        return ()
    with Image.open(art.pagefile(root,ref["page"])) as image:
        pixels = tuple(round(value * size) for value,size in zip(ref["box"], image.size * 2))
        return (image.crop(pixels).convert("RGB"),)


def attach_heygen(root, scene, source, task_id="", sent_prompt="", requested_seconds=None):
    if not scene.get("frame") or not scene.get("script"):
        raise ValueError("请先确认本幕首帧和动作提示词。")
    if task_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
        raise ValueError("HeyGen 视频编号格式无效。")
    with source.open("rb") as stream:
        content = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            content.update(chunk)
    key = api.digest(api.HEYGEN, scene["frame"], content.hexdigest())
    target = normalized_film(root, source, key)
    if scene.get("video") and scene["video"] != target.name:
        raise ValueError("本幕已有动画，请选择对应的待补场景。")
    meta = api.run_binary(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration", "-of", "csv=p=0", str(target)], capture_output=True, timeout=30)
    if meta.returncode:
        raise ValueError("未能读取片段时长。")
    actual = float(meta.stdout.strip())
    if not math.isfinite(actual) or actual<=0:
        raise ValueError("片段没有可播放时长。")
    details = {"provider":"heygen", "model":api.HEYGEN, "id":task_id, "input_frame":scene["frame"], "delivery":"import"}
    if sent_prompt:
        details["prompt"] = sent_prompt
    if requested_seconds:
        details["requested_seconds"] = requested_seconds
    scene.update(video=target.name, video_seconds=actual, video_source=details,
                 task={"provider":"heygen", "key":key, "id":task_id, "state":"succeeded"})
    for field in ("shot_plan","film_retry","film_retry_used","film_review"):
        scene.pop(field,None)


def local_camera(root, scene, key, seconds, reason):
    key = api.digest("original-camera-v1",key)
    target = root/"assets"/f"film-{key}.mp4"
    if not target.is_file():
        temporary = target.with_name(target.stem+"."+uuid.uuid4().hex+".mp4")
        frames = seconds*24
        geometry = ("scale=1280:720:force_original_aspect_ratio=decrease,"
                    "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,scale=2560:1440,"
                    f"zoompan=z='1+0.035*on/{frames-1}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2'"
                    f":d={frames}:s=1280x720:fps=24")
        try:
            api.run_binary(["ffmpeg","-nostdin","-v","error","-i",str(root/"assets"/scene["frame"]),
                            "-vf",geometry,"-frames:v",str(frames),"-an","-c:v","libx264","-pix_fmt","yuv420p",
                            "-movflags","+faststart",str(temporary)],capture_output=True,check=True,timeout=180)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    scene.update(video=target.name,video_seconds=seconds,video_frame=extract_video_frame(root,target,key),
                 video_source={"provider":"local","model":"原画轻微推镜","input_frame":scene["frame"],
                               "delivery":"local","reason":reason,"cloud_task_id":scene.get("task",{}).get("id","")})


def saved_task_id(root, journal):
    attempt = journal.get("attempt","")
    if re.fullmatch(r"[a-f0-9]{32}",attempt):
        try:
            return api.video_task_id(json.loads((root/"cache"/f"receipt-{attempt}.json").read_bytes()))
        except (FileNotFoundError,ValueError):
            pass
    return ""


def animate(root, scene, service, notify, save, quota=None):
    if scene.get("video") and (root / "assets" / scene["video"]).is_file():
        return
    old = scene.get("task", {})
    if old.get("state") in {"submitting", "pending"} and old.get("provider", "minimax") != service:
        raise ValueError("本幕在另一家平台有待处理任务。请先核对原任务或导入已完成的 MP4。")
    model, label = MODELS[service], LABELS[service]
    reference = reference_mode(root,scene,service)
    key, seconds, prompt = render_recipe(scene, service, reference)
    if old.get("state") in {"pending","submitting"} and old.get("key") and old["key"] != key:
        raise ValueError(f"{label} 已有本幕的待处理任务。请核对原任务和首帧后再提交。")
    path = directory_record(root, service, key)
    journal = json.loads(path.read_bytes()) if path.exists() else (old if old.get("key")==key else {})
    if (journal.get("state")=="submitting" and old.get("key")==key and old.get("id")
            and old.get("state") in {"pending","succeeded"} and
            (not journal.get("attempt") or journal.get("attempt")==old.get("attempt"))):
        journal = old
    if (reference and journal.get("state") == "failed" and journal.get("id")
            and journal.get("message") == LEGACY_ASPECT_REJECTION):
        journal["state"] = "pending"
    auth = None
    if service=="minimax":
        if journal.get("state") in {"submitting","pending","succeeded"}:
            auth = journal.get("auth","subscription")
        else:
            auth = "h3"
    attempt = journal.get("attempt","")
    submitted_at = journal.get("submitted_at")
    def checkpoint(state, **fields):
        record = {"provider":service, "key":key, "state":state, **fields}
        if attempt:
            record.update(attempt=attempt,submitted_at=submitted_at)
        if reference:
            record["mode"] = "reference"
        if auth:
            record["auth"] = auth
        if attempt and re.fullmatch(r"[a-f0-9]{32}",attempt):
            api.save_json(root/"cache"/f"attempt-{attempt}.json",{**record,"scene":scene.get("id"),"seconds":seconds})
        api.save_json(path, record)
        scene["task"] = record
        save()
    provider = api.minimax_provider(auth) if service=="minimax" else "HeyGen"
    def fallback(reason):
        notify(f"{scene['title']} · {'动画额度已用完' if reason=='quota' else '动画被模型拒绝'}，正在用原画制作轻微推镜")
        local_camera(root,scene,key,seconds,reason)
        save()
    def finish(target, task):
        if reference:
            scene["video_frame"] = extract_video_frame(root,target,key)
        scene.update(video=target.name, video_seconds=seconds, video_source={"provider":service, "model":model,
                     "id":task, "prompt":prompt, "requested_seconds":seconds, "input_frame":scene["frame"], "delivery":"api"})
        if scene.get("reference_image"):
            scene["video_source"]["reference_image"] = scene["reference_image"]
        if reference:
            scene["video_source"].update(mode="reference", ratio="16:9")
        checkpoint("succeeded", id=task)
    cached = root/"assets"/f"film-{key}.mp4"
    if journal.get("state")=="succeeded" and journal.get("id") and cached.is_file():
        finish(cached,journal["id"])
        return
    if journal.get("state") == "failed":
        reason = api.fallback_reason(provider,journal.get("code"),journal.get("message",""))
        if reason:
            scene["task"] = journal
            fallback(reason)
            return
    if journal.get("state") == "submitting":
        restored = dict(journal, key=key, provider=service)
        if old != restored:
            scene["task"] = restored
            save()
        recovered = saved_task_id(root,journal) or journal.get("id")
        if not recovered:
            raise ValueError(f"{label} 的提交回执中断。请在本幕核对平台记录并关联任务号，或确认未受理后重提。")
        journal = {**journal,"state":"pending","id":recovered}
    task = journal.get("id") if journal.get("state") != "failed" else None
    if not task:
        if quota is not None and quota.is_set():
            fallback("quota")
            return
        if service == "heygen" and not api.setting(*api.NAMES["HeyGen"]):
            raise ValueError("本机直连 HeyGen 需要用户变量 HEYGEN_API_KEY。已有 HeyGen 成片时可在本页选择场景并导入 MP4。")
        refs = character_reference(root,scene) if reference else ()
        attempt, submitted_at = uuid.uuid4().hex, int(time.time())
        receipt = root/"cache"/f"receipt-{attempt}.json"
        checkpoint("submitting", id="")
        try:
            with ExitStack() as images:
                picture = images.enter_context(Image.open(root / "assets" / scene["frame"]))
                references = {}
                if scene.get("reference_image"):
                    references["reference"] = images.enter_context(Image.open(root / "assets" / scene["reference_image"]))
                task = (api.start_heygen(picture, prompt, seconds, **references) if service == "heygen" else
                        api.start_video(picture, prompt, seconds, auth, references=refs if reference else None, receipt=receipt, **references))
        except Exception as error:
            if isinstance(error, api.ProviderRejected):
                reason = api.fallback_reason(provider,error.code,str(error))
                checkpoint("failed", id="", code=error.code, message=str(error)[:280])
                if reason:
                    if reason=="quota" and quota is not None:
                        quota.set()
                    fallback(reason)
                    return
                raise
            task = saved_task_id(root,scene["task"]) if service=="minimax" else ""
            if not task:
                if re.search(r"curl (6|7|35)\b|用户环境变量",str(error)):
                    checkpoint("failed", id="", message=str(error)[:280])
                    raise
                raise ValueError(f"{label} 提交回执中断，请在本幕核对平台任务号。{error}") from error
    checkpoint("pending", id=task)
    raw = root / "cache" / (key + ".mp4")
    deadline = time.monotonic() + 45*60
    while not raw.is_file() and time.monotonic() < deadline:
        result = api.query_heygen(task) if service=="heygen" else api.query_video(task,auth)
        status = result.get("status")
        notify(f"{scene['title']} · {label} {status} · {task}")
        if status in {"failed", "cancelled", "canceled"}:
            error = result.get("error") or {}
            reason = str(error.get("message", ""))[:180]
            checkpoint("failed", id=task, code=str(error.get("code", "")), message=reason)
            policy = api.fallback_reason(provider,error.get("code"),reason)
            if policy:
                if policy=="quota" and quota is not None:
                    quota.set()
                fallback(policy)
                return
            raise RuntimeError(f"{label} 任务未完成。{error.get('code','')} {reason}")
        if status == "succeeded":
            url = (result.get("content") or {}).get("url") or result.get("video_url")
            if not url:
                raise ValueError(f"{label} 已完成但暂未返回下载地址。再次运行将沿用同一任务号。")
            api.atomic(raw, api.fetch_media(url))
            break
        time.sleep(10)
    if not raw.is_file():
        raise RuntimeError(f"{label} 任务 {task} 仍在排队，点击同一生成按钮可继续查询。")
    target = normalized_film(root, raw, key, fill_wide=reference)
    finish(target, task)
    try:
        raw.unlink(missing_ok=True)
    except PermissionError:
        pass


def receipt(scene):
    """Find the interrupted submission that can be linked to a console task."""
    for shot in scene.get("shot_plan", []):
        task = shot.get("task", {})
        if task.get("state") == "submitting":
            return task
    return scene.get("task")


def animate_scene(root, scene, service, notify, save, quota=None):
    """Render persisted shots one at a time and publish a distinct silent scene MP4."""
    shots = scene.get("shot_plan")
    if not shots:
        return animate(root, scene, service, notify, save,quota)
    assets = root / "assets"
    if scene.get("video") and (assets / scene["video"]).is_file():
        return
    if any(shot["provider"] != service or shot["frame"] != scene["frame"] for shot in shots):
        raise ValueError("本幕已保存镜头计划。请沿用原动画服务和首帧，或重新生成本幕。")
    old = scene.get("task") or {}
    if old.get("state") in {"submitting", "pending"} and not any(
            (slot.get("task") or {}).get("key") == old.get("key") for slot in shots):
        raise ValueError("本幕另有待处理动画任务。请先恢复或核对原任务。")
    for index, shot in enumerate(shots, 1):
        if shot.get("video") and (assets / shot["video"]).is_file():
            continue
        if not shot.get("input_frame"):
            shot["input_frame"] = cinema.continuation_frame(root,shots[index-2]) if index > 1 else shot["frame"]
            save()
        elif index > 1 and not (assets/shot["input_frame"]).is_file():
            if cinema.continuation_frame(root,shots[index-2]) != shot["input_frame"]:
                raise ValueError("续作镜头缺少原衔接帧。请核对前一镜头。")
        draft = {"title": f"{scene['title']} · 镜头 {index}/{len(shots)}", "frame": shot["input_frame"],
                 "planned_video_seconds": shot["duration"], "script": {"video_prompt": shot["prompt"]}}
        if scene.get("animation_revision"):
            draft["animation_revision"] = scene["animation_revision"]
        if shot.get("reference_image"):
            draft["reference_image"] = shot["reference_image"]
        if shot.get("task"):
            draft["task"] = shot["task"]
        if index == 1:
            draft.update({k:scene[k] for k in ("video_fill","video_character_ref") if k in scene})
        draft["id"] = scene.get("id")

        def checkpoint():
            shot.update({field: draft[field] for field in ("task", "video", "video_seconds", "video_source","video_frame")
                         if field in draft})
            if shot.get("task"):
                scene["task"] = {**shot["task"], "shot_id": shot["id"]}
            save()

        animate(root, draft, service, notify, checkpoint,quota)
    target, seconds = cinema.compose(root, scene)
    source = {"provider": service, "model": MODELS[service], "id": shots[-1].get("task",{}).get("id",""), "delivery": "api",
              "input_frame": scene["frame"], "cinematic": True,
              "shots": [{**shot["video_source"], "shot_id": shot["id"], "file": shot["video"],
                         "plot_ids": shot["plot_ids"], "start": shot["timeline_start"], "end": shot["timeline_end"]}
                        for shot in shots]}
    local = [s["video_source"] for s in shots if s["video_source"]["provider"]=="local"]
    if local:
        all_local = len(local)==len(shots)
        source.update(provider="local" if all_local else "mixed",delivery="local" if all_local else "mixed",
                      model="原画轻微推镜" if all_local else MODELS[service]+" + 原画轻微推镜",reason=local[0]["reason"])
    if shots[0].get("video_frame"):
        scene["video_frame"] = extract_video_frame(root,target,target.stem)
    scene.update(video=target.name, video_seconds=seconds, video_source=source)
    save()
