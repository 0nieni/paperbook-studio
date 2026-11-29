"""Stream scene manuscripts into independent frame, voice and animation workers."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from queue import Queue
from threading import Event, Lock

from PIL import Image

import artwork as art
import cast_check
import editorial as ed
import motion
import original_story as story
import production as prod
import providers as api
from rsi import instructions


def prepare_frame(root, context, scene, compositions):
    enhanced = context.get("quality_version",1) >= 2
    if scene.get("needs_illustration"):
        def verify(picture):
            return cast_check.check(root,context,scene,[("实际生成插画", picture)])

        reference = cast_check.image(root,context,scene) if enhanced else None
        prompt = scene["art_prompt"]
        if enhanced:
            prompt += "\n" + cast_check.direction(context,scene)
        picture, data, _, issues = story.illustrate_scene(
            root,prompt,compositions,reference=reference,verify=verify if enhanced else None)
        n = scene["parts"][0]["page"]
        api.atomic(art.pagefile(root,n),data)
        frame,_,_ = art.compose(root,scene,[])
        encoded = art.image_bytes(frame)
        result = {"frame":prod.artifact(root,"frame",encoded,"png"),"original":prod.artifact(root,"original",encoded,"png"),
                  "clean_review":[]}
        if enhanced:
            result["visual"] = scene["visual"]
            prod.record_frame_check(context,result,issues)
        return result, picture.size
    prod.clean_with_cast(root,dict(context),scene)
    fields = ("frame","original","clean_review","clean_approved","rsi_used","frame_cast_review")
    return {k:scene[k] for k in fields if k in scene}, None


def prepare_script(root, context, beats, index, scene, designs):
    # Build a private working view only when a worker takes the task, even for long PDFs.
    scenes = list(beats)
    if designs:
        scenes = [{**beat,"visual":designs[beat["id"]]} if beat["id"] in designs else beat for beat in beats]
    scenes[index] = scene
    book = {**context,"scenes":scenes}
    if scene.get("needs_illustration"):
        return story.scene_prompt(root,book,index)
    ready = bool(scene.get("frame") and (root/"assets"/scene["frame"]).is_file())
    if ready:
        return {"script":ed.draft(root,book,index)}
    return ed.draft(root,book,index,before_frame=True)


def run(root, book, scenes, languages, notice, *, frames_only=False, with_activities=False):
    """The coordinator alone updates project.json. Workers handle detached scene snapshots."""
    prod.prepare_bible(root,book,notice)
    context = {k:book[k] for k in ("profile","pages","regions","creation","languages","voices","tts_model",
                                  "rsi_prompts","plot_nodes","quality_version","cast_reference","learning_goals") if k in book}
    enhanced = book.get("quality_version",1) >= 2
    service = book.get("video_provider","heygen")
    video_limit = 1 if service == "heygen" else 3
    events = Queue()
    running = set()
    video_queue = deque()
    video_locks = {}
    scheduled_video = set()
    errors = []
    quota = Event()
    compositions = story.Compositions()
    if book.get("pending_source_pdf"):
        for s in book["scenes"]:
            if not s.get("needs_illustration"):
                page = art.pagefile(root,s["parts"][0]["page"])
                if page.is_file():
                    with Image.open(page) as picture:
                        compositions.accept(story.composition(picture))

    with ExitStack() as stack:
        limits = {"plan":6,"frame":2,"voice":2,"spots":2,"video":video_limit}
        pools = {k:stack.enter_context(ThreadPoolExecutor(max_workers=n,thread_name_prefix=k)) for k,n in limits.items()}

        def submit(pool, stage, scene, fn, *args, lang=""):
            future = pools[pool].submit(fn,*args)
            running.add(future)
            future.add_done_callback(lambda f:events.put((stage,scene,lang,f)))

        def progress(text):
            events.put(("notice",None,None,text))

        def has_frame(scene):
            return scene.get("frame") and (root/"assets"/scene["frame"]).is_file()

        def has_video(scene):
            return scene.get("video") and (root/"assets"/scene["video"]).is_file()

        def needs_locations(scene):
            if scene.get("video_frame"):
                return scene.get("spots_frame") != scene["video_frame"]
            if has_frame(scene) and not has_video(scene) and motion.reference_mode(root,scene,service):
                return True
            return bool(scene.get("cue_plan"))

        def explain(scene,lang):
            if not scene.get("script") or needs_locations(scene):
                return
            track = scene.get("audio",{}).get(lang)
            if track and not prod.missing_spot_audio(scene,lang):
                return
            track = track or scene.get("narration",{}).get(lang)
            if not track:
                return
            submit("voice","explain",scene,prod.add_spot_audio,root,context,deepcopy(scene),lang,
                   deepcopy(track),progress,lang=lang)

        def render(scene,draft,lock):
            def checkpoint():
                fields = ("task","video","video_seconds","video_source","shot_plan","video_frame")
                events.put(("checkpoint",scene,None,{k:deepcopy(draft[k]) for k in fields if k in draft}))
            with lock:
                motion.animate_scene(root,draft,service,progress,checkpoint,quota)

        video_active = 0
        def next_video():
            nonlocal video_active
            while video_queue and video_active < video_limit:
                scene = video_queue.popleft()
                draft = deepcopy(scene)
                draft["script"] = draft.get("script") or draft["cue_plan"]
                try:
                    key = prod.animation_lock_key(draft,service)
                except (ValueError,KeyError,OSError) as error:
                    errors.append(f"「{scene['title']}」动画 · {error}")
                    continue
                submit("video","video",scene,render,scene,draft,video_locks.setdefault(key,Lock()))
                video_active += 1

        def queue_video(scene):
            if frames_only or scene["id"] in scheduled_video or not has_frame(scene):
                return
            if scene.get("video") and (root/"assets"/scene["video"]).is_file():
                return
            if enhanced and (not scene.get("script") or not all(prod.quality.inputs(book,scene))):
                return
            previous = scene.get("frame_cast_review")
            prod.review_frame(root,book,scene)
            if previous != scene.get("frame_cast_review"):
                prod.write(root,book)
            if scene.get("clean_review") and not scene.get("clean_approved"):
                raise ValueError("首帧仍有清图复核项，请核对后继续制作。")
            if prod.plan_animation(root,book,scene,service):
                prod.write(root,book)
            scheduled_video.add(scene["id"])
            video_queue.append(scene)
            next_video()

        def frame_ready(scene):
            if frames_only:
                return
            if (enhanced and scene.get("cue_plan")) or (needs_locations(scene) and
                    (has_video(scene) or not motion.reference_mode(root,scene,service))):
                submit("spots","spots",scene,ed.locate_spots,root,context,deepcopy(scene))
            queue_video(scene)

        def dispatch(scene):
            if not frames_only:
                for lang in languages:
                    if lang in scene.get("audio",{}):
                        explain(scene,lang)
                        continue
                    if lang not in scene.get("narration",{}):
                        submit("voice","narrate",scene,prod.narrate,root,context,deepcopy(scene),lang,progress,lang=lang)
                    else:
                        explain(scene,lang)
            if has_frame(scene):
                frame_ready(scene)
            else:
                notice(f"制作首帧 · {scene['title']}")
                submit("frame","frame",scene,prepare_frame,root,context,deepcopy(scene),compositions)

        def dispatch_ready(scene):
            try:
                dispatch(scene)
            except (ValueError,RuntimeError,OSError) as error:
                errors.append(f"「{scene['title']}」{error}")

        order = {s["id"]:i for i,s in enumerate(book["scenes"])}
        beats = tuple(ed.scene_brief(s) for s in book["scenes"])
        designs = {s["id"]:s["visual"] for s in book["scenes"] if s.get("visual")}
        replanned = set()
        def start_plan(scene):
            index = order[scene["id"]]
            submit("plan","plan",scene,prepare_script,root,context,beats,index,deepcopy(scene),
                   designs.copy() if scene.get("needs_illustration") else {})

        activities_started = bool(book.get("activities")) or not with_activities
        def start_activities():
            nonlocal activities_started
            if activities_started:
                return
            if all(s.get("script") or s.get("cue_plan") for s in book["scenes"]):
                activities_started = True
                notice("分镜稿已齐，开始编写并核验全书互动题")
                snapshot = [{**deepcopy(ed.scene_brief(s)),"plot_ids":list(s.get("plot_ids",[])),
                             "script":deepcopy(s.get("script") or s["cue_plan"])}
                            for s in book["scenes"]]
                submit("plan","activities",None,ed.make_activities,root,{**context,"scenes":snapshot})

        notice(f"已建立 {len(scenes)} 个分镜子任务，开始并行制作")
        for scene in scenes:
            if scene.get("script") or scene.get("cue_plan"):
                dispatch_ready(scene)
            else:
                start_plan(scene)
        start_activities()
        while running:
            stage, scene, lang, item = events.get()
            if stage == "notice":
                notice(item)
                continue
            if stage == "checkpoint":
                scene.update(item)
                prod.write(root,book)
                continue
            running.remove(item)
            if stage == "video":
                video_active -= 1
            try:
                result = item.result()
                if stage == "activities":
                    book["activities"] = result
                    prod.write(root,book)
                elif stage == "plan":
                    # Simultaneous writers may propose the same composition before either is saved.
                    if "visual" in result:
                        visual = result["visual"]
                        if any((other["environment"],other["shot"]) == (visual["environment"],visual["shot"])
                               for sid,other in designs.items() if sid != scene["id"]):
                            if scene["id"] in replanned:
                                raise ValueError("分镜设计仍与另一幕雷同，请调整本幕环境或机位后继续。")
                            replanned.add(scene["id"])
                            start_plan(scene)
                            continue
                        designs[scene["id"]] = visual
                    scene.update(result)
                    instructions.stamp(scene,book,"tts","image2video","interaction")
                    if scene.get("needs_illustration"):
                        instructions.stamp(scene,book,"story","text2image")
                    prod.write(root,book)
                    dispatch_ready(scene)
                    start_activities()
                elif stage == "frame":
                    fields, size = result
                    scene.update(fields)
                    if size:
                        scene.pop("needs_illustration",None)
                        page = book["pages"][scene["parts"][0]["page"]-1]
                        page.update(width=size[0],height=size[1])
                    prod.write(root,book)
                    frame_ready(scene)
                elif stage == "narrate":
                    scene.setdefault("narration",{})[lang] = result
                    prod.write(root,book)
                    if scene.get("script"):
                        explain(scene,lang)
                    if enhanced:
                        queue_video(scene)
                elif stage == "spots":
                    prod.record_spots(scene,result)
                    prod.write(root,book)
                    for language in languages:
                        explain(scene,language)
                    if enhanced:
                        queue_video(scene)
                elif stage == "explain":
                    scene.setdefault("audio",{})[lang] = result
                    scene.get("narration",{}).pop(lang,None)
                    prod.write(root,book)
                elif stage == "video":
                    if scene.get("video_frame") and needs_locations(scene):
                        submit("spots","spots",scene,ed.locate_spots,root,context,deepcopy(scene))
            except Exception as error:
                if stage == "activities":
                    errors.append(f"全书互动题 · {error}")
                    continue
                labels = {"plan":"编写提示词","frame":"制作首帧","narrate":"朗读","explain":"物品配音","spots":"热点定位","video":"动画"}
                errors.append(f"「{scene['title']}」{labels[stage]} · {error}")
            finally:
                if stage == "video":
                    next_video()
    if book.get("pending_source_pdf") and all(not s.get("needs_illustration") for s in book["scenes"]):
        story.finish_source(root,book)
        prod.write(root,book)
    return errors
